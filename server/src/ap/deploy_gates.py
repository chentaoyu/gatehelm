"""发布门禁：按实际发布范围判断风险、核对测试覆盖、排出流水线步骤。

风险只看“现网基线 → 要发布的提交”之间真正包含的内容，与由谁、从哪个入口触发无关：
topic_merge、ap release --deploy、取消后重发都经过 deploy.release_inspected()，在那里统一调用 risk_reasons()。
"""
import re
import subprocess
from datetime import datetime
from pathlib import Path

from sqlalchemy import select

from . import git as g
from . import pipeline as pl
from .config import Refused, file_matches, in_window
from .core import CLOSED, dispatches, trusted_config
from .db import Integration, Project, Release, Run, Step, Task, read

LIVE = "已上线"
DOCKER_NODE = {"docker-desktop": "desktop-control-plane"}  # 本机集群的节点容器，镜像要先导入
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"  # 不知道现网版本时，全部文件都算这次新带上去的
ADDED_KEYS = {"do", "test", "tests", "base", "role", "reuse"}  # 排计划时加进步骤的字段，不属于项目配置


# ---------- 提交范围 ----------

def ancestor(repo: Path, a: str, b: str) -> bool:
    """只有退出码 1 证明不是祖先。对象缺失或 Git 失败时不能据此结算或跳过发布。"""
    try:
        result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-C", str(repo), "merge-base", "--is-ancestor", a, b],
                                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused(f"核对提交 {a[:7]} 失败：{type(exc).__name__}") from exc
    if result.returncode not in (0, 1):
        raise Refused(f"无法核对提交 {a[:7]}：{result.stderr.strip()[-200:]}")
    return result.returncode == 0


def changed_since(project: str, since: str, sha: str, paths: list[str]) -> list[str]:
    return g.git(g.repo(project), "diff", "--no-renames", "--name-only", since, sha, "--", *[f":(glob){x}" for x in paths]).splitlines()


def commits(project: str, since: str | None, sha: str) -> set[str]:
    """sha 里有、since 里没有的提交。since 为空时返回全部历史。"""
    return set(g.git(g.repo(project), "rev-list", sha, *([f"^{since}"] if since else [])).splitlines())


def touched(project: str, since: str | None, sha: str, patterns: list[str]) -> list[str]:
    """命中这些路径的改动。两种通配规则有一种命中就算，宁可多拦：Git 认 a/**/b 的零层目录，file_matches 认裸 *.sql 的任意目录。"""
    if not patterns:
        return []
    since = since or EMPTY_TREE
    try:
        exact = set(changed_since(project, since, sha, patterns))
    except Refused:  # 以 / 开头等 Git 不接受的写法
        exact = set()
    return [f for f in changed_since(project, since, sha, ["**"]) if f in exact or any(file_matches(f, x) for x in patterns)]


# ---------- 镜像标签 ----------

def image_tag(r: Release) -> str:
    """构建镜像用的标签：<版本>-r<部署号>。带部署号，重试或同版本重发不会覆盖正在使用的镜像。"""
    version = getattr(r, "version", None) or r.commit[:12]
    return f"{re.sub(r'[^A-Za-z0-9._-]+', '-', version)}-r{r.n}"


def commit_of_ref(project: str, ref: str) -> str | None:
    """镜像标签指向的提交号：历史标签直接以提交号开头，版本号标签到部署记录里查。"""
    tag = ref.rsplit("/", 1)[-1].partition("@")[0].rpartition(":")[2]
    if m := re.match(r"[0-9a-f]{7,40}(?![0-9a-z])", tag):
        return m[0]
    with read() as s:
        if m := re.search(r"-r([0-9]{1,9})$", tag):
            r = s.get(Release, int(m[1]))
            # 标签要和那次部署的完全一致，别家镜像也常用 -rN 结尾（如 7.2.4-r9）
            if r and r.project == project and tag == image_tag(r):
                return r.commit
        return s.scalar(select(Release.commit).where(Release.project == project, Release.version == tag,
                                                     Release.status.not_in(("准备失败", "已取消"))).order_by(Release.n.desc()))


def commit_of(project: str, ref: str) -> str | None:
    """从镜像标签读出它对应的提交。认不出时返回 None。"""
    sha = commit_of_ref(project, ref)
    try:
        return g.git(g.repo(project), "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}") if sha else None
    except Refused:
        return None


# ---------- 现网 ----------

def live(s, project: str, env: str) -> Release | None:
    """这个环境最近一次成功的部署。"""
    return s.scalar(select(Release).where(Release.project == project, Release.env == env, Release.status == LIVE).order_by(Release.deployed_at.desc()))


def parts(r: Release) -> list[str]:
    """部署更新了哪些服务。没有服务的环境整体算一个。"""
    return r.services or ["*"]


def holders(s, project: str, env: str, skip: int = 0) -> dict[str, Release]:
    """每个服务现在的版本来自哪次部署。各服务分开部署，所以同时可以有多个部署在线上。"""
    out: dict[str, Release] = {}
    for r in s.scalars(select(Release).where(Release.project == project, Release.env == env, Release.status.in_((LIVE, "已取代")), Release.n != skip)
                       .order_by(Release.deployed_at.desc(), Release.n.desc())):
        for svc in parts(r):
            out.setdefault(svc, r)
    return out


def service_names(cfg: dict, e: dict) -> list[str]:
    return list(e["workloads"]) if e["use"] == "kubernetes" else e.get("services", list(cfg.get("services") or {}))


# ---------- 风险闸门 ----------

def bases(x: dict) -> set[str | None]:
    """这次发布跨过的全部现网基线：环境最近一次部署，以及每个目标服务自己的版本。None 表示看不出现网版本。"""
    out = {a for svc in x["services"] for a in x["diff"][svc]["at"]}
    since = x["old"].commit if x["old"] else x["e"].get("baseline")
    return out | {since} if since or not out else out


def release_tasks(s, project: str, x: dict) -> tuple[list[Task], list[Task]]:
    """返回 (登记到部署记录的任务, 用来判断风险的任务)。

    后者只算基线之后的；前者在第一次部署时还包括基线之前交付的，看板靠它显示哪些任务已在线上。
    """
    inside, on_main = commits(project, None, x["sha"]), commits(project, None, x["main"])
    shipped = commits(project, None, x["old"].commit) if x["old"] else set()
    fresh = set().union(*(commits(project, b, x["sha"]) for b in bases(x)))
    recorded, risky = [], []
    for t in s.scalars(select(Task).where(Task.project == project)):
        c = (t.delivery or {}).get("commit")
        if not c or not t.delivery.get("files") or c not in inside:
            continue
        if c in on_main and not t.delivery.get("merged"):
            t.delivery = {**t.delivery, "merged": True}
        if c in fresh:
            risky.append(t)
        if c in fresh or c not in shipped:
            recorded.append(t)
    return recorded, risky


def risk_reasons(project: str, x: dict, tasks: list[Task]) -> list[str]:
    """需要主会话核对的原因，空列表表示没有。只看发布内容，不看操作者和触发方式。"""
    out = []
    if high := [t.id for t in tasks if t.risk == "high"]:
        out.append(f"包含高风险任务 {_some(high)}")
    if files := sorted({f for b in bases(x) for f in touched(project, b, x["sha"], x["cfg"].get("risk_high") or [])}):
        out.append(f"{'看不出现网版本，不能排除' if None in bases(x) else ''}改动高风险路径 {_some(files)}")
    if x["migrations"]:
        out.append(f"包含 {len(x['migrations'])} 个数据库迁移")
    if x["handled"]:
        out.append("包含人工处理变更")
    return out


def _some(items: list[str]) -> str:
    return "、".join(items[:3]) + (f" 等 {len(items)} 个" if len(items) > 3 else "")


def blocked(project: str, paths: list[str], since: str | None, sha: str) -> list[str]:
    """这些文件有改动时不自动部署，例如数据库迁移：换回旧镜像不能恢复数据结构。"""
    if not since:
        return ["配置了 block_paths，第一次部署须用 baseline 写明现网的提交"]
    files = changed_since(project, since, sha, paths)
    return [f"改动了不能自动部署的文件：{_some(files)}。已经处理好时，用 --handled 写明怎么处理的"] if files else []


def check_time(r: Release, cfg: dict, e: dict) -> None:
    windows = [*(e.get("avoid") or []), *((e["migrate"].get("avoid") or []) if r.migrations else []), *(w for svc in r.services for w in cfg["services"][svc].get("avoid") or [])]
    if hit := in_window(windows, f"{datetime.now():%H:%M}"):
        raise Refused(f"现在是不允许部署的时间段（{hit}）", [f"命中避让时段 {hit}，请在该时段过后再批准"])


def staging(s, project, e, sha, services, images=None):
    """准备时选同一批构建，批准时复核它们仍有成功记录。命令部署没有镜像时按提交核对。"""
    rows = select(Release).where(Release.project == project, Release.env == e["after"], Release.commit == sha,
                                 Release.status.in_((LIVE, "已取代"))).order_by(Release.n.desc())
    for source in s.scalars(rows):
        if all(source.images.get(k, {}).get("id") and source.images[k].get("ref") for k in services):
            if images is None or all(source.images[k] == images.get(k) for k in services):
                return source
    return None


def staging_gap(project, e):
    return f"同一构建还没有在 {e['after']} 环境部署成功，请先运行 ap release {project} {e['after']} 并验证相同提交和服务"


def migration_reviews(s, r):
    """审查以交付的提交和审查派工为准。文件必须确实由该任务改过，之后内容也不能被替换。"""
    def diff(a, b, paths):
        return set(g.git(g.repo(r.project), "diff", "--no-renames", "--name-only", a, b, "--", *paths).splitlines())

    evidence = {}
    tasks = select(Task).where(Task.project == r.project, Task.id.in_(r.tasks), Task.status.in_(CLOSED))
    for t in s.scalars(tasks):
        review, sha = t.test_review or {}, (t.delivery or {}).get("commit")
        match = re.search(r" · D-(\d+)$", review.get("by", ""))
        if not (t.base and sha and match and review.get("commit") == sha and not t.exempt):
            continue
        ds = dispatches(s, t.id)
        builders = {d.family.casefold() for d in ds if d.kind != "审查" and d.outcome != "未启动"}
        qa = next((d for d in ds if d.n == int(match[1]) and d.kind == "审查" and d.state == "finished" and d.outcome == "已核收"), None)
        if not qa or not qa.tests_hash or qa.tests_hash != review.get("hash"):
            continue
        if not qa.family or not builders or "" in builders or qa.family.casefold() in builders:
            continue
        paths = [f":(literal){f}" for f in r.migrations if f not in evidence]
        if not paths:
            break
        if (files := diff(t.base, sha, paths)) and ancestor(g.repo(r.project), sha, r.commit):
            evidence.update(dict.fromkeys(files - diff(sha, r.commit, paths), f"{t.id} D-{qa.n}"))
    return evidence


def backup_info(r, e):
    if not r.migrations:
        return {}
    return {"backup": "平台没有备份，请另行核实项目配置的迁移前命令" if e["migrate"].get("before") else "没有备份"}


def rollback_target(r, e):
    """只接受准备阶段取得的实际快照。首次空 Compose 项目可退回停止状态。"""
    b = r.before or {}
    if e["use"] == "kubernetes":
        keys = [w if ":" in w else f"{w}:{w.split('/')[1]}" for k in r.services for w in e["workloads"][k]]
        return bool(keys) and all(b.get("workloads", {}).get(key) for key in keys)
    if e["use"] == "docker":
        if "containers" not in b or "images" not in b:
            return False
        if b.get("release") and r.services and not b["images"]:
            return False
        return all(x.get("id") and x.get("ref") for x in [*b["containers"].values(), *b["images"].values()])
    return bool(b.get("commit") and e.get("rollback"))


MIGRATION = {"yes": "可退回", "no": "不可退回，不删除或改写数据", "destructive": "不可退回且删除或改写数据，已询问备份"}


def approval(s, r, cfg, e, migration_rollback=None, backup_discussed=False):
    """自动和手动批准共用。只在核对通过时返回可记入发布记录的证据。"""
    if trusted_config(s.get(Project, r.project)) != cfg:
        raise Refused("准备之后项目配置改过，请重新准备", ["配置改过，请取消本次发布并重新准备"])
    check_time(r, cfg, e)
    missing, evidence = [], []
    if e.get("after"):
        if source := staging(s, r.project, e, r.commit, r.services, r.images):
            evidence.append(f"预发布 REL-{source.n}")
        else:
            missing.append(staging_gap(r.project, e))
    if e.get("production") or r.migrations:
        tests = g.tests_hash(r.project, cfg, r.commit)
        base = (r.before or {}).get("commit")
        # 其他服务可能在准备期间上线。按本次选档时的基线和运行复核，旧记录沿用目标快照。
        checkout = s.scalar(select(Step.spec).join(Run).where(Run.release == r.n, Run.phase == "准备", Step.i == 0)) or {}
        if tests and (run := tested_run(s, r.project, r.commit, tests, pl._default_steps(cfg),
                                        checkout.get("verify_base", base), run_n=checkout.get("verify_run"))):
            evidence.append(f"全量测试 {run}")
        else:
            missing.append("正式测试未覆盖全量默认档位的全部步骤，请取消后重新准备发布并跑完全量测试")
        if not e.get("health"):
            missing.append(f"缺少健康检查，在 project.yaml 的 environments.{r.env}.health 设置 url 或 cmd")
        if not rollback_target(r, e):
            missing.append("没有可回退版本，请核对现网快照、baseline 和退回配置后重新准备")
        before = r.before or {}
        if not before.get("release"):
            initial = "现网镜像" if before.get("workloads") or before.get("containers") else "未运行"
            evidence.append(f"首次部署 baseline {base or initial}")
        # “主线已包含”是重复登记，不应盖掉同一提交已经完成的集成验证。
        item = s.scalar(select(Integration).where(Integration.project == r.project, Integration.commit == r.commit,
                                                 Integration.status == "已合入",
                                                 Integration.run.is_not(None) | Integration.error.startswith("未验证")).order_by(Integration.n.desc()))
        verified = s.get(Run, item.run) if item and item.run else None
        if (verified and verified.project == r.project and verified.commit == r.commit and not verified.trial
                and verified.status == "通过" and not (item.error or "").startswith("未验证")):
            evidence.append(f"集成 INT-{item.n} RUN-{item.run}")
        else:
            missing.append(f"提交 {r.commit[:7]} 未通过集成验证，请发布经 ap topic integrate 验证并合入的提交")
    if r.migrations:
        proofs = migration_reviews(s, r)
        if absent := sorted(set(r.migrations) - proofs.keys()):
            missing.append(f"迁移文件缺少已关闭任务的异构审查：{'、'.join(absent)}，请由另一家模型审查对应交付并关闭任务")
        if migration_rollback not in MIGRATION:
            missing.append("请用 --migration-rollback yes/no/destructive 写明迁移能否退回，无法退回且删除或改写数据选 destructive")
        elif migration_rollback == "destructive" and not backup_discussed:
            missing.append("迁移不能退回且会删除或改写数据，先在会话里问用户是否备份，得到答复后加 --backup-discussed")
        else:
            evidence += [MIGRATION[migration_rollback], backup_info(r, e)["backup"], *sorted(set(proofs.values()))]
    if missing:
        raise Refused("不能部署", missing, "按 missing 补齐后再批准")
    return "，".join(evidence)


def waiting_gaps(s, r, cfg, e):
    if r.status != "待批准":
        return {}
    flag = " --migration-rollback …" if r.migrations else ""
    result = {"next": f"ap deploy REL-{r.n}{flag} --wait"}
    try:
        approval(s, r, cfg, e)
    except Refused as exc:
        result["missing"] = exc.missing or [exc.message]
    return result


# ---------- 测试覆盖 ----------

def _definition(spec: dict, base: str | None = None) -> dict:
    """步骤里决定检查内容的部分。卫生检查只看基线之后的改动，基线不同就不是同一项检查。base 补给还没写明基线的步骤。"""
    out = {k: v for k, v in spec.items() if k not in ADDED_KEYS}
    return out | {"base": spec.get("base") or base} if spec.get("use") == "hygiene" else out


def tested_run(s, project: str, sha: str, tests: str, need: list[dict], base: str | None = None,
               *, passed_only: bool = False, run_n: int | None = None) -> str | None:
    """同一提交、同一份测试代码，且已通过的步骤覆盖 need 的全部步骤时，返回那次运行。

    逐个比较步骤的完整定义，不只比名字：精简档位的结果不能当成全量，改过命令的步骤也要重跑。
    卫生检查还要求基线完全一致，base 是本次的基线；不知道基线时，只认同样没有基线的全量检查。
    发布准备允许复用后续构建失败的测试结果。集成只复用整次通过的运行，批准时可指定准备选定的运行。
    """
    want = [_definition(x, base) for x in need]
    q = select(Run).where(Run.project == project, Run.commit == sha, Run.tests_hash == tests, Run.trial.is_(False), Run.status != "运行中")
    if passed_only:
        q = q.where(Run.status == "通过")
    if run_n is not None:
        q = q.where(Run.n == run_n)
    for x in s.scalars(q.order_by(Run.n.desc())) if want else []:
        if x.phase not in (None, "准备", "集成") or (x.phase != "准备" and x.status != "通过"):
            continue
        steps = [y for y in s.scalars(select(Step).where(Step.run == x.n)) if y.spec["do"] == "run"]
        done = [_definition(y.spec) for y in steps]
        if steps and all(y.state == "pass" for y in steps) and all(w in done for w in want):
            return f"RUN-{x.n}"
    return None


def passed_before(r: Run) -> str | None:
    """排队期间，同一提交的测试可能已经在前一次运行里通过。只认能覆盖本次全部测试步骤的运行。"""
    with read() as s:
        need = [x.spec for x in s.scalars(select(Step).where(Step.run == r.n)) if x.spec.get("reuse")]
        return tested_run(s, r.project, r.commit, r.tests_hash, need)


def verify_needed(s, project: str, env: str, cfg: dict, sha: str, migrations: bool) -> tuple[str | None, list[dict]]:
    """发布准备要跑的测试步骤，以及选档用的现网基线。"""
    old = live(s, project, env)
    base = old.commit if old else cfg["environments"][env].get("baseline")
    if migrations or cfg["environments"][env].get("production"):
        return base, pl._default_steps(cfg)
    changed = set(g.git(g.repo(project), "diff", "--no-renames", "--name-only", base, sha).splitlines()) if base and base != sha else set()
    if not changed or touched(project, base, sha, cfg.get("risk_high") or []):
        return base, pl._default_steps(cfg)
    return base, pl.guard_runtime(cfg, project, base, sha, pl.select_profile(cfg, "medium", changed)[1])


# ---------- 计划 ----------

def step(name: str, do: str, role: str, **more) -> dict:
    """role：step 正常步骤；touch 会改变现网；undo 只在改变现网后失败时执行；always 总会执行。"""
    return {"name": name, "do": do, "role": role, **more}


def commands(items: list[dict], role: str, prefix: str = "") -> list[dict]:
    return [step(prefix + x["name"], "run", role, **{k: v for k, v in x.items() if k != "name"}, test=bool(x.get("use"))) for x in items]


def migrate_steps(e: dict, r: Release) -> list[dict]:
    """仅运行显式配置的迁移前命令，确认时间后迁移，再更新服务。"""
    if not r.migrations:
        return []
    m = e["migrate"]
    return [*commands(m.get("before") or [], "step", "数据库："), step("确认时间段", "window", "step"), *[x | {"db": True} for x in commands(m["run"], "touch", "数据库：")]]


def plan(cfg: dict, e: dict, r: Release, phase: str, verify: list[dict], base: str | None = None) -> list[dict]:
    """verify 是准备阶段要跑的测试步骤，已有结果可复用时为空。"""
    first = step("取出指定提交", "checkout", "step", tests=cfg["tests"])
    last = step("保存结果", "collect", "always")
    undo = {"kubernetes": [step("退回上一个版本", "kube-undo", "undo")], "docker": [step("退回上一个版本", "compose-undo", "undo")],
            "command": commands(e.get("rollback") or [], "undo", "退回：")}[e["use"]]
    if phase == "准备":
        checks = [{k: v for k, v in x.items() if k != "tests"} | {"role": "step", "reuse": True} for x in pl.plan(cfg, verify, base=base)[1:-1]] if verify else []
        build = [step(f"构建 {svc}", "build", "step", service=svc) for svc in r.services if svc not in r.images]
        return [first, *checks, step("检查部署目标", "target", "step"), *build, last]
    if phase == "退回":
        return [first, *[x | {"role": "touch"} for x in undo], step("健康检查", "health", "touch", back=True), last]
    smoke = e.get("smoke") or []
    uses = sorted({x["use"] for x in smoke if x.get("use")})
    load = [step("把镜像导入集群", "load", "step")] if e["use"] == "kubernetes" and (e.get("node") or e["context"] in DOCKER_NODE) else []
    main = {"kubernetes": [step("更新镜像并等待就绪", "kube", "touch")], "docker": [step("启动新版本", "compose", "touch")],
            "command": commands(e.get("deploy") or [], "touch")}[e["use"]]
    back = [*undo, step("退回后健康检查", "health", "undo", back=True)] if e.get("on_failure", "rollback") == "rollback" else []
    return [first, *([step("准备测试框架", "toolkit", "step", uses=uses)] if uses else []), step("部署前复核", "recheck", "step"),
            *commands(e.get("before") or [], "step"), *load, *migrate_steps(e, r), *main, step("健康检查", "health", "touch"), *commands(smoke, "touch"), *back, last]
