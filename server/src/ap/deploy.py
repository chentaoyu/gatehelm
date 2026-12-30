"""部署流水线：准备（测试、构建、检查）→ 批准 → 部署 → 健康检查，失败时自动退回。

三种目标：docker（本机 Compose）、kubernetes（更新已有 Deployment 的镜像）、command（项目自己的命令）。
同一个提交只构建一次，测试环境通过后，同一份镜像部署到生产。
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import httpx
from dbos import DBOS
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import git as g
from . import pipeline as pl
from . import service_events
from . import verification_scope as vs
from .config import DATA, URL, Refused, digest, in_window, parse_config
from .core import Actor, command, get, number, require_active, require_manager, trusted_config
from .db import Artifact, Integration, Project, Release, Run, Step, log, now, read, tx
from .deploy_gates import (
    DOCKER_NODE,
    LIVE,
    ancestor,
    approval,
    backup_info,
    blocked,
    changed_since,
    check_time,
    commit_of,
    holders,
    image_tag,
    live,
    plan,
    preparation_checks,
    release_tasks,
    risk_reasons,
    service_names,
    staging,
    staging_gap,
    tested_run,
    waiting_gaps,
)

BUSY = ("准备中", "待批准", "部署中", "退回中")
PASS = ("KUBECONFIG", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG")


# ---------- 执行命令 ----------

def say(n: int, i: int, text: str) -> None:
    with (pl.run_dir(n) / "out" / f"step-{i}.log").open("a") as f:
        f.write(text.rstrip() + "\n")


def sh(n: int, i: int, cmd: list[str], cwd: Path | None = None, env: dict | None = None, timeout: int = 600) -> int:
    return pl.execute(n, i, cmd, cwd or pl.run_dir(n), passed() | (env or {}), timeout, append=True)


def passed() -> dict:
    return {k: os.environ[k] for k in PASS if k in os.environ}


def query(*cmd: str, env: dict | None = None) -> str:
    """只读查询，返回输出。"""
    try:
        p = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=60,
                           env=pl.safe_env() | passed() | (env or {}))
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Refused(f"无法执行 {cmd[0]}：{type(e).__name__}") from e
    if p.returncode:
        raise Refused(f"{' '.join(cmd[:4])} 失败：{pl.redact((p.stderr or p.stdout).strip())[-300:]}")
    return p.stdout.strip()


# ---------- 配置与现状 ----------

def env_of(r: Release) -> tuple[dict, dict]:
    cfg = parse_config(r.config)
    return cfg, cfg["environments"][r.env]


def settle_live(s, project: str, env: str) -> None:
    """部署或退回后重新判断：还有服务在用的是“已上线”，全部被更新过的是“已取代”。"""
    s.flush()
    using = {r.n for r in holders(s, project, env).values()}
    for r in s.scalars(select(Release).where(Release.project == project, Release.env == env, Release.status.in_((LIVE, "已取代")))):
        r.status = LIVE if r.n in using else "已取代"


def image_vars(images: dict) -> dict:
    return {f"AP_IMAGE_{k.upper().replace('-', '_')}": v["ref"] for k, v in images.items()}


def step_env(n: int) -> dict:
    """传给项目命令和冒烟测试的环境变量。"""
    with read() as s:
        r = s.get(Release, n)
        cfg, e = env_of(r)
        old = r.before or {}
        return passed() | image_vars(r.images) | {
            "AP_COMMIT": r.commit, "AP_VERSION": r.version or r.commit[:7], "AP_TOPICS": ",".join(r.topics or []), "AP_RELEASE": f"REL-{n}", "AP_ENV": r.env, "AP_PREVIOUS_COMMIT": old.get("commit") or "",
            **({"AP_BASE_URL": e["url"]} if e.get("url") else {})}


def containers(e: dict, cfg: dict, svc: str) -> list[tuple[str, str]]:
    """服务对应的 (deployment/名称, 容器名)。没写容器名时与 Deployment 同名。"""
    out = []
    for w in e["workloads"].get(svc, []):
        name, _, box = w.partition(":")
        out.append((name, box or name.split("/")[1]))
    return out


def kube(e: dict) -> list[str]:
    return ["kubectl", "--context", e["context"], "-n", e["namespace"]]


def compose(r: Release, e: dict, folder: Path) -> list[str]:
    return ["docker", "compose", "-p", e.get("project") or f"ap-{r.project}-{r.env}", "--project-directory", str(folder),
            "-f", str(folder / e.get("file", "compose.yaml")), *(["--env-file", os.path.expanduser(e["env_file"])] if e.get("env_file") else [])]


def env_images(r: Release) -> dict:
    """不算这次部署时，环境里各服务应该用的镜像。"""
    with read() as s:
        return {svc: x.images[svc] for svc, x in holders(s, r.project, r.env, r.n).items() if svc in x.images}


def deployed_dir(n: int) -> Path:
    return DATA / "deployed" / f"REL-{n}"


def wanted(e: dict, name: str, box: str) -> dict:
    """配置里给这个 Deployment 写明的功能开关。"""
    s = e.get("settings") or {}
    return s.get(f"{name}:{box}") or s.get(name) or {}


def workloads(e: dict, cfg: dict, services: list[str]) -> dict:
    """集群里正在使用的镜像，以及由平台管理的开关现在的值。没有设置过的开关记为 None。"""
    images, settings = {}, {}
    for svc in services:
        for name, box in containers(e, cfg, svc):
            spec = json.loads(query(*kube(e), "get", name, "-o", "json"))["spec"]["template"]["spec"]
            c = next((c for c in spec["containers"] if c["name"] == box), None)
            if not c:
                raise Refused(f"{name} 里没有容器 {box}", [f"现有容器：{'、'.join(c['name'] for c in spec['containers'])}"])
            env = {x["name"]: x for x in c.get("env") or []}
            if fixed := [k for k in wanted(e, name, box) if "valueFrom" in env.get(k, {})]:
                raise Refused(f"{name} 的 {'、'.join(fixed)} 来自 Secret 或 ConfigMap，不能在 settings 里改")
            images[f"{name}:{box}"] = c["image"]
            settings[f"{name}:{box}"] = {k: env[k].get("value", "") if k in env else None for k in wanted(e, name, box)}
    return {"workloads": images, "settings": settings}


def compare(project: str, cfg: dict, e: dict, known: list[str], sha: str, have: dict[str, Release], now_: dict | None = None) -> dict[str, dict]:
    """和现网比较每个服务：现在是哪个提交、改了哪些文件、开关是否一致。没写 paths 的服务、看不出版本的服务都算需要更新。"""
    k8s = e["use"] == "kubernetes"
    now_ = now_ or (workloads(e, cfg, known) if k8s else {})
    out = {}
    for svc in known:
        drift = {}
        if k8s:
            at = []
            for name, box in containers(e, cfg, svc):
                at.append(commit_of(project, now_["workloads"][f"{name}:{box}"]))
                old = now_["settings"][f"{name}:{box}"]
                drift |= {k: [old[k], v] for k, v in wanted(e, name, box).items() if old[k] != v}
        else:
            at = [have[svc].commit if svc in have else e.get("baseline")]
        paths = cfg["services"][svc].get("paths")
        files = sorted({f for x in set(at) if x for f in changed_since(project, x, sha, paths or ["**"])})
        out[svc] = {"at": at, "files": files, "drift": drift, "need": not paths or bool(drift) or None in at or bool(files)}
    return out


def current(r: Release, cfg: dict, e: dict, old: Release | None) -> dict:
    """读取现网状态，退回时恢复到这里。"""
    base = {"commit": old.commit if old else e.get("baseline"), "release": old.n if old else None}
    if e["use"] == "kubernetes":
        return base | workloads(e, cfg, r.services)
    if e["use"] == "docker":
        project = e.get("project") or f"ap-{r.project}-{r.env}"
        ids = query("docker", "ps", "-aq", "--no-trunc", "--filter", f"label=com.docker.compose.project={project}").split()
        running = {}
        for c in json.loads(query("docker", "inspect", *ids)) if ids else []:
            running[c["Config"]["Labels"].get("com.docker.compose.service", "")] = {"ref": c["Config"]["Image"], "id": c["Image"]}
        return base | {"containers": running, "images": env_images(r)}
    return base


# ---------- 步骤 ----------

def act(n: int, i: int, spec: dict, release: int, guard) -> int:
    """执行一个部署步骤，返回退出码。需要说明原因时抛出 Refused。"""
    with read() as s:
        r = s.get(Release, release)
        old = live(s, r.project, r.env)
        s.expunge_all()
    cfg, e = env_of(r)
    if spec["do"] == "build":
        return do_build(n, i, spec, r, cfg, e, old, guard)
    return STEPS[spec["do"]](n, i, spec, r, cfg, e, old)


def do_target(n, i, spec, r, cfg, e, old) -> int:
    """核对部署目标可用，并记录现网状态。"""
    before = current(r, cfg, e, old)
    if e["use"] == "docker":
        src = pl.run_dir(n) / "src"
        fake = {k: {"ref": f"{cfg['services'][k]['image']}:check"} for k in cfg["services"]}
        code = sh(n, i, [*compose(r, e, src), "config", "-q"], env=image_vars(fake))
        if code:
            return code
    if e["use"] == "kubernetes":
        for key, image in before["workloads"].items():
            say(n, i, f"{key} 现在运行 {image}")
    say(n, i, f"可以退回到：{told_before(e, before)}")
    with tx() as s:
        s.get(Release, r.n).before = before
    return 0


def do_build(n, i, spec, r, cfg, e, old, guard) -> int:
    from .precheck import build_image
    svc = spec["service"]
    x = cfg["services"][svc]
    ref = f"{x['image']}:{image_tag(r)}"
    if code := build_image(n, i, x, ref, guard(step_env(r.n)), passed(), spec):
        return code
    with tx() as s:
        row = s.get(Release, r.n)
        docker = vs.check_build_tool(spec)
        row.images = {**row.images, svc: {"ref": ref, "id": query(docker, "image", "inspect", ref, "--format", "{{.Id}}")}}
    return 0


def do_recheck(n, i, spec, r, cfg, e, old) -> int:
    """真正部署前的最后检查：时间段、镜像、现网是否和批准时一致。"""
    check_time(r, cfg, e)
    for svc, x in r.images.items():
        if query("docker", "image", "inspect", x["ref"], "--format", "{{.Id}}") != x["id"]:
            raise Refused(f"{svc} 的镜像和准备时不同，请重新准备")
    same = lambda x: {k: v for k, v in x.items() if k not in ("commit", "release")}  # noqa: E731  # 其他服务可能刚部署过，只看自己的
    if same(current(r, cfg, e, old)) != same(r.before):
        raise Refused("现网在准备之后又变了，没有部署，请重新准备")
    say(n, i, "镜像和现网都与准备时一致")
    if e["use"] == "docker":
        # 保留一份部署用的文件，Compose 会引用其中的相对路径
        folder = deployed_dir(r.n)
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True)
        tar = pl.run_dir(n) / "src.tar"
        g.git(g.repo(r.project), "archive", "-o", str(tar), r.commit)
        if code := sh(n, i, ["tar", "-xf", str(tar), "-C", str(folder)]):
            return code
        # 还没有由平台部署过的服务，给正在使用的镜像加标签，避免被清理后无法退回
        for svc, x in r.before["containers"].items():
            if svc not in r.before["images"] and svc in cfg["services"]:
                query("docker", "tag", x["id"], f"{cfg['services'][svc]['image']}:before-r{r.n}")
    return 0


def node_digest(node: str, ref: str) -> str | None:
    first = ref.split("/")[0]
    full = ref if "/" in ref and ("." in first or ":" in first or first == "localhost") else f"docker.io/{'' if '/' in ref else 'library/'}{ref}"
    m = re.search(r"sha256:[0-9a-f]{64}", query("docker", "exec", node, "ctr", "-n", "k8s.io", "images", "ls", f"name=={full}"))
    return m[0] if m else None


def do_load(n, i, spec, r, cfg, e, old) -> int:
    """把镜像导入集群节点。先停旧实例的 Deployment 遇到镜像缺失会直接中断服务，所以必须先确认。"""
    node = e.get("node") or DOCKER_NODE[e["context"]]
    for svc, x in r.images.items():
        digests = query("docker", "image", "inspect", x["ref"], "--format", "{{join .RepoDigests \" \"}}")
        if node_digest(node, x["ref"]) != x["id"]:
            if code := sh(n, i, ["sh", "-c", 'docker save "$1" | docker exec -i "$2" ctr -n k8s.io images import -', "_", x["ref"], node], timeout=900):
                return code
        got = node_digest(node, x["ref"])
        if not got or (digests and got != x["id"]):
            raise Refused(f"节点里的 {svc} 镜像和本机构建的不一致，没有部署")
        say(n, i, f"{svc}：节点已有 {x['ref']}，摘要 {got[:19]}")
    return 0


def do_kube(n, i, spec, r, cfg, e, old) -> int:
    check_time(r, cfg, e)
    for svc in r.services:
        for name, box in containers(e, cfg, svc):
            if code := update(n, i, e, name, box, r.images[svc]["ref"], wanted(e, name, box)):
                return code
    return 0


def update(n: int, i: int, e: dict, name: str, box: str, ref: str, settings: dict) -> int:
    """镜像和开关一次改完，只重启一次。只动写明的这几项，其他设置保持现网原样。"""
    wait = int(e.get("timeout_s", 300))
    env = [{"name": k, "$patch": "delete"} if v is None else {"name": k, "value": v} for k, v in settings.items()]
    patch = {"spec": {"template": {"spec": {"containers": [{"name": box, "image": ref} | ({"env": env} if env else {})]}}}}
    return (sh(n, i, [*kube(e), "patch", name, "--type=strategic", "-p", json.dumps(patch, ensure_ascii=False)], timeout=60)
            or sh(n, i, [*kube(e), "rollout", "status", name, f"--timeout={wait}s"], timeout=wait + 30))


def do_kube_undo(n, i, spec, r, cfg, e, old) -> int:
    code = 0
    with read() as s:  # 之后又单独更新过的服务不动
        have = holders(s, r.project, r.env)
        mine = {f"{a}:{b}" for svc in r.services if svc not in have or have[svc].deployed_at <= (r.deployed_at or now()) for a, b in containers(e, cfg, svc)}
    for key, image in r.before["workloads"].items():
        name, _, box = key.partition(":")
        if key not in mine:
            say(n, i, f"{name} 之后又更新过，保持现在的版本")
            continue
        code = update(n, i, e, name, box, image, (r.before.get("settings") or {}).get(key) or {}) or code  # 一个失败也继续恢复其他的
    return code


def do_compose(n, i, spec, r, cfg, e, old) -> int:
    check_time(r, cfg, e)
    if code := up(n, i, r, cfg, e, deployed_dir(r.n), {**kept_images(r, cfg), **r.images}):
        return code
    running = {c["id"] for c in current(r, cfg, e, old)["containers"].values()}
    for svc, x in r.images.items():
        if x["id"] not in running:
            raise Refused(f"没有容器在使用新的 {svc} 镜像，请检查 Compose 里是否写了 image: ${{AP_IMAGE_{svc.upper().replace('-', '_')}}}")
    return 0


def kept_images(r: Release, cfg: dict) -> dict:
    """这次没有更新的服务继续用原来的镜像。平台部署过的看记录，没部署过的用更新前加的标签。"""
    before = {svc: {"ref": f"{cfg['services'][svc]['image']}:before-r{r.n}"} for svc in r.before["containers"] if svc in cfg["services"] and svc not in r.before["images"]}
    return {**before, **env_images(r)}


def up(n: int, i: int, r: Release, cfg: dict, e: dict, folder: Path, images: dict) -> int:
    wait = int(e.get("timeout_s", 300))
    absent = [x for x in cfg["services"] if x not in images]  # 从没运行过的服务不启动，但 Compose 要求每个变量都有值
    only = [x for x in images if x in cfg["services"]] if absent else []
    return sh(n, i, [*compose(r, e, folder), "up", "-d", "--no-build", "--wait", "--wait-timeout", str(wait), *only],
              env=image_vars({**{x: {"ref": f"{cfg['services'][x]['image']}:none"} for x in absent}, **images}), timeout=wait + 60)


def do_compose_undo(n, i, spec, r, cfg, e, old) -> int:
    images = kept_images(r, cfg)
    if not r.services and r.before.get("release"):  # 仅改配置也要用上次的 Compose 文件恢复
        return up(n, i, r, cfg, e, deployed_dir(r.before["release"]), images)
    with read() as s:
        newest = max(holders(s, r.project, r.env, r.n).values(), key=lambda x: x.deployed_at, default=None)
        folder = deployed_dir(newest.n if newest and deployed_dir(newest.n).is_dir() else r.n)
    if not images:
        say(n, i, "部署前没有运行，停止新启动的容器，数据卷保留")
        return sh(n, i, [*compose(r, e, deployed_dir(r.n)), "down"], env=image_vars(r.images), timeout=300)
    fresh = [x for x in r.services if x not in images]
    if fresh and (code := sh(n, i, [*compose(r, e, deployed_dir(r.n)), "rm", "--stop", "--force", *fresh], env=image_vars({**images, **r.images}), timeout=300)):
        return code
    return up(n, i, r, cfg, e, folder, images)


def do_health(n, i, spec, r, cfg, e, old) -> int:
    """在等待时间内连续两次正常才算通过。"""
    h = e.get("health")
    if spec.get("back") and told_before(e, r.before) == "未运行":
        say(n, i, "部署前没有运行，已恢复为停止状态，不检查地址")
        return 0
    if not h:
        say(n, i, "没有配置健康检查")
        return 0
    end, good, last = time.monotonic() + int(h.get("wait_s", 60)), 0, None
    while True:
        if h.get("cmd"):
            error = None if sh(n, i, h["cmd"], pl.run_dir(n) / "src", step_env(r.n), 60) == 0 else "命令返回失败"
        else:
            error = probe(h)
        good = 0 if error else good + 1
        if error != last or good == 2:
            say(n, i, f"{datetime.now():%H:%M:%S} {error or '正常'}")
            last = error
        if good == 2:
            return 0
        if time.monotonic() > end:
            raise Refused(f"健康检查没有通过：{error or '不稳定'}")
        time.sleep(1)


def probe(h: dict) -> str | None:
    """返回异常说明，正常时返回 None。"""
    try:
        x = httpx.get(h["url"], timeout=5, trust_env=False, follow_redirects=True)
    except httpx.HTTPError as err:
        return f"无法访问（{type(err).__name__}）"
    if not x.is_success:
        return f"返回 {x.status_code}"
    return "页面里没有预期内容" if h.get("contains") and h["contains"] not in x.text else None


def do_window(n, i, spec, r, cfg, e, old) -> int:
    """迁移前命令可能用了很久，改数据库前再确认一次时间。"""
    check_time(r, cfg, e)
    say(n, i, "现在可以改数据库")
    return 0


STEPS = {"window": do_window, "target": do_target, "recheck": do_recheck, "load": do_load, "kube": do_kube, "kube-undo": do_kube_undo, "compose": do_compose,
         "compose-undo": do_compose_undo, "health": do_health}


# ---------- 流程 ----------

def add_run(s, r: Release, phase: str, by: str, *, main: str | None = None) -> tuple[int, list[str]]:
    cfg, e = env_of(r)
    whole = digest(r.config.encode())
    run = Run(project=r.project, release=r.n, phase=phase, commit=r.commit, tests_hash=g.tests_hash(r.project, cfg, r.commit) or "",
              config_hash=whole, trial=False, trigger=by, status="运行中", started_at=now(), failures=[])
    s.add(run)
    s.flush()
    profile, baselines = preparation_checks(s, r, cfg, e) if phase == "准备" else ([], {})
    steps = plan(cfg, e, r, phase, profile)
    if phase == "准备":
        previous = s.scalar(select(Run).join(Release, Release.n == Run.release).where(
            Run.project == r.project, Release.env == r.env, Run.phase == "准备", Run.n < run.n).order_by(Run.n.desc()).limit(1))
        previous_spec = s.get(Step, (previous.n, 0)).spec if previous else {}
        before = previous_spec.get("verification", {})
        live_release = live(s, r.project, r.env)
        base = live_release.commit if live_release else e.get("baseline")
        for spec in steps:
            if spec["do"] == "build":
                spec.update(baselines[spec["service"]], config=cfg["services"][spec["service"]], retry_once=True)
        vs.freeze(run, steps, cfg, base=base, phase="release_prepare", purpose="release_prepare",
                  risk="high" if r.migrations or e.get("production") else "medium", profile="default", reason="发布准备",
                  release=f"REL-{r.n}", production=bool(e.get("production")),
                  context={"version": r.version, "topics": r.topics},
                  history={"targetMain": main, "previousRun": f"RUN-{previous.n}" if previous else None,
                           "previousBase": before.get("base"), "initialBase": before.get("initialBase", base),
                           "previousServiceBaselines": before.get("serviceBaselines"), "serviceBaselines": baselines})
        vs.refuse_unknown(s, run, steps)
        steps[0].update(verify_base=base, verify_run=run.n, coverage_source=tested_run(s, run, steps))
    s.add_all(Step(run=run.n, i=i, name=x["name"], spec=x, state="pending", attempts=0) for i, x in enumerate(steps))
    r.updated_at = now()
    return run.n, [x["role"] for x in steps]


def _run_target(n: int) -> tuple[str, str] | None:
    with read() as s:
        run = s.get(Run, n)
        r = s.get(Release, run.release) if run and run.release else None
        return (r.project, r.env) if r else None


@DBOS.workflow()
def deliver(n: int, roles: list[str]) -> None:
    with pl.pipeline_engine.workflow_scope():
        ok, touched, undone = True, False, None
        target: tuple[str, str] | None = None
        for i, role in enumerate(roles):
            if role == "always":
                pl.run_step(n, i)
            elif role == "undo":
                if not ok and touched and undone is not False:
                    undone = pl.run_step(n, i)
                    if target is None:
                        target = _run_target(n)
                    if target:
                        service_events.notify_env(*target)
            elif ok:
                touched = touched or role == "touch"
                ok = pl.run_step(n, i)
                if role == "touch":
                    if target is None:
                        target = _run_target(n)
                    if target:
                        service_events.notify_env(*target)
        follow = conclude(n, ok, touched, undone)
        if follow:
            launch(follow[0], follow[1])


def launch(n: int, roles: list[str]) -> None:
    pl.pipeline_engine.enqueue_release(n, deliver, roles)


@DBOS.step()
def conclude(n: int, ok: bool, touched: bool, undone: bool | None) -> list | None:
    """登记结果。准备后仅在全部部署条件通过时自动继续。"""
    follow = None
    with tx() as s:
        run = s.get(Run, n)
        if run.status != "运行中":  # 上次已登记，只是没来得及记录完成
            return next(([x.n, [y.spec["role"] for y in s.scalars(select(Step).where(Step.run == x.n).order_by(Step.i))]]
                         for x in s.scalars(select(Run).where(Run.release == run.release, Run.n > n, Run.status == "运行中"))), None)
        r = s.get(Release, run.release)
        cfg, e = env_of(r)
        where = f"REL-{r.n} {e.get('name') or r.env}{f' {'、'.join(r.services)}' if r.services else ''}"
        ok = vs.workflow_result(s, run, ok)
        pl.settle(s, run, "通过" if ok else "已回退" if undone else "失败")
        last = run.failures[-1] if run.failures else None
        reason = f"：{last['name']}，{last['message'][:120]}" if last else ""
        if run.phase == "准备":
            go, hold = ok and r.auto, ""
            if go:
                s.flush()
                try:
                    require_active(s.get(Project, r.project))
                    proof = approval(s, r, cfg, e)
                    if proof:
                        r.note = f"{r.note} {proof}".strip()
                except Refused as x:
                    go, hold = False, "；".join(x.missing) or x.message
            r.status = "准备失败" if not ok else "部署中" if go else "待批准"
            text = f"{where} 准备失败{reason}" if not ok else f"{where} 准备完成，开始部署" if go else f"{where} 已准备好，等主会话核对{f'：{hold}' if hold else ''}"
            if go:
                follow = list(add_run(s, r, "部署", r.by))
        elif run.phase == "部署" and ok:
            r.status, r.deployed_at, text = LIVE, now(), f"{where} 部署完成，健康检查通过，版本 {r.commit[:7]}"
            settle_live(s, r.project, r.env)
            rows = list(s.scalars(select(Release).where(Release.project == r.project, Release.env == r.env, Release.deployed_at.is_not(None)).order_by(Release.n.desc())))
            for x in rows[8:]:
                if x.status != LIVE:
                    shutil.rmtree(deployed_dir(x.n), ignore_errors=True)
        elif run.phase == "部署":
            r.status = "已回退" if undone else "部署失败"
            db = any(x.spec.get("db") and x.state != "pending" for x in s.scalars(select(Step).where(Step.run == n)))
            text = (f"{where} 部署失败，已自动退回上一个版本{'，数据库改动保留' if db else ''}{reason}" if undone else f"{where} 部署失败，现网没有改动{reason}" if not touched
                    else f"{where} 部署失败，现网可能不完整，需要处理{reason}")
        else:
            r.status, text = ("已回退", f"{where} 已退回 {told_before(e, r.before)}") if ok else ("退回失败", f"{where} 退回失败，需要处理{reason}")
            settle_live(s, r.project, r.env)
        r.updated_at = now()
        log(s, r.project, text, category="系统", actor="流水线")
        project, env, need_health = r.project, r.env, run.phase in ("部署", "退回")
    pl.clean_run(n, project)
    service_events.notify_env(project, env, health=need_health)
    return follow


# ---------- 命令 ----------

def told_before(e: dict, b: dict | None) -> str:
    if not b:
        return "还没有检查"
    if b.get("workloads"):  # 各服务的版本可能不同，显示现网真实的镜像标签
        tags = sorted({x.rsplit("/", 1)[-1].partition("@")[0].rpartition(":")[2] for x in b["workloads"].values()})
        return "、".join(tags[:3]) + (f" 等 {len(tags)} 个版本" if len(tags) > 3 else "")
    if b.get("commit"):
        return b["commit"][:7]
    if e["use"] == "docker" and not b.get("containers"):
        return "未运行"
    return "部署前的版本"


_syncing = threading.Lock()
SYNC_WAIT_S = 60


def sync(project: str) -> None:
    """从原仓库取回最新提交。只读取原仓库，不写入。"""
    if not _syncing.acquire(timeout=SYNC_WAIT_S):
        raise Refused(f"另一个同步还没有结束，等了 {SYNC_WAIT_S} 秒", next="稍后重试")
    try:
        g.git(g.repo(project), "fetch", "--quiet", "--prune", "origin")
    finally:
        _syncing.release()


def inspect(project: str, env: str, commit: str | None, service: list[str], handled: str = "") -> dict:
    """部署前的全部判断，只读取，不改任何东西。预览和真正启动共用。"""
    with read() as s:
        p = get(s, Project, project, "项目")
        cfg, branch, text = trusted_config(p), p.branch, p.config
    e = (cfg.get("environments") or {}).get(env)
    if not e:
        raise Refused(f"没有配置环境 {env}", [f"已有环境：{'、'.join(cfg.get('environments') or {}) or '无'}"], f"编辑 projects/{project}/project.yaml")
    sync(project)
    main = f"origin/{branch}"
    sha = g.git(g.repo(project), "rev-parse", "--verify", f"{commit or main}^{{commit}}")
    known = service_names(cfg, e)
    if wrong := [x for x in service if x not in known]:
        raise Refused("不能部署", [f"{env} 没有服务 {x}" for x in wrong], f"可用的服务：{'、'.join(known) or '无'}")
    with read() as s:
        old, have = live(s, project, env), holders(s, project, env)
        s.expunge_all()
    since = old.commit if old else e.get("baseline")
    diff = compare(project, cfg, e, known, sha, have)
    services = [x for x in known if (x in service if service else diff[x]["need"])]
    missing, migrations, added = [], [], []
    if m := e.get("migrate"):
        # 数据库结构跟着负责迁移的服务走，只更新无关的服务时不需要迁移
        base = next((x for x in (diff.get(m.get("image")) or {"at": []})["at"] if x), None) or since
        if not base:
            missing.append("配置了 migrate，第一次部署须用 baseline 写明现网的提交，才能判断有没有数据库迁移")
        found = changed_since(project, base, sha, m["paths"]) if base else []
        uses = lambda x: not cfg["services"][x].get("paths") or set(found) & set(changed_since(project, base, sha, cfg["services"][x]["paths"]))  # noqa: E731
        if found and (not services or not m.get("image") or any(uses(x) for x in services)) and (services or not known):
            migrations = found
            if m.get("image") and m["image"] not in services:
                added = [m["image"]]
                services = [x for x in known if x in services or x in added]
    if e.get("production") and not ancestor(g.repo(project), sha, main):
        missing.append(f"提交 {sha[:7]} 还没有合入 {branch}")
    tests = g.tests_hash(project, cfg, sha)
    if not tests:
        missing.append("没有测试代码")
    if e["use"] == "command" and not old and not e.get("baseline"):
        missing.append("没有可回退版本，首次命令部署须在 project.yaml 用 baseline 写明现网提交")
    stuck = blocked(project, e["block_paths"], since, sha) if e.get("block_paths") else []
    if stuck and not (handled.strip() and since):
        missing += stuck
    with read() as s:
        for x in s.scalars(select(Release).where(Release.project == project, Release.env == env, Release.status.in_(BUSY))):
            if e["use"] != "kubernetes":
                missing.append(f"REL-{x.n} {x.status}，这个环境一次只能有一个部署")
            elif same := [y for y in x.services if y in services]:
                missing.append(f"REL-{x.n} {x.status}，已经包含 {'、'.join(same)}")
        windows = [*(e.get("avoid") or []), *((m or {}).get("avoid") or [] if migrations else []), *(w for x in services for w in cfg["services"][x].get("avoid") or [])]
    return {"cfg": cfg, "e": e, "text": text, "main": main, "sha": sha, "known": known, "services": services, "added": added, "diff": diff, "migrations": migrations, "old": old,
            "tests": tests, "missing": missing, "handled": handled.strip() if stuck and since else "", "tested": None, "windows": sorted(set(windows))}


@command
def release(actor: Actor, project: str, env: str, commit: str | None = None, service: list[str] = [], note: str = "", handled: str = "", auto: bool = False, topic: str | None = None, hold: list[str] = [], version: str | None = None, bump: str | None = None) -> dict:
    """准备一次部署，准备好后按策略核对部署条件。"""
    with read() as s:
        require_active(get(s, Project, project, "项目"))
    require_manager(actor)
    return release_inspected(actor, project, env, inspect(project, env, commit, service, handled), note, auto, topic, hold, version, bump)


class ReleaseBlocked(Refused):
    """发布被业务规则拦住，区别于同步、Git、数据库等运行错误。"""


def release_inspected(actor: Actor, project: str, env: str, x: dict, note: str, auto: bool, topic: str | None, hold: list[str],
                      version: str | None = None, bump: str | None = None, *, before_release: Callable[[Session], Integration] | None = None) -> dict:
    """沿用同一次检查。自动发布在创建记录的事务内再次确认主题设置，并关联对应的集成。"""
    from .topics import resolve_release_meta
    cfg, e, sha, services, migrations, missing = (x[k] for k in ("cfg", "e", "sha", "services", "migrations", "missing"))
    if x["handled"]:
        note = f"人工处理：{x['handled']}{f'。{note}' if note else ''}"
    with tx(bounded=before_release is not None) as s:
        require_active(s.get(Project, project))
        integration = before_release(s) if before_release else None
        if x["known"] and not services:
            raise ReleaseBlocked("现网已经是最新的，没有需要部署的服务", next="要重新部署时用 --service 写明")
        # 检查之后可能刚有别的部署启动，写入前再确认一次
        busy = [r for r in s.scalars(select(Release).where(Release.project == project, Release.env == env, Release.status.in_(BUSY)))
                if e["use"] != "kubernetes" or set(r.services) & set(services)]
        if busy and not missing:
            missing.append(f"REL-{busy[0].n} {busy[0].status}，刚刚启动")
        images = {}
        if e.get("after"):
            if source := staging(s, project, e, sha, services):
                images = {k: source.images[k] for k in services}
            else:
                missing.append(staging_gap(project, e))
        included, risky = release_tasks(s, project, x)
        tasks = [y.id for y in included]
        if e.get("production"):
            missing += [f"包含未完成的任务 {y.id} {y.title}" for y in included if y.status not in ("done", "archived")]
        if missing:
            log(s, project, f"没有开始部署到 {env}：{'；'.join(missing)[:300]}", category="管理", actor="门禁")
            result = None
        else:
            version, rel_topics = resolve_release_meta(s, project, tasks, sha, topic, version=version, bump=bump)
            gate = [*risk_reasons(project, x, risky), *hold]
            auto = not gate and (auto or not e.get("production"))
            if gate:
                note = f"{note}{'。' if note else ''}主会话核对：{'、'.join(gate)}"
            r = Release(project=project, env=env, commit=sha, version=version, topics=rel_topics, services=services, tasks=tasks, images=images,
                        config=x["text"], status="准备中", note=note[:300], migrations=migrations, approver="agent", auto=auto, by=actor.label, updated_at=now())
            s.add(r); s.flush()  # noqa: E702
            if integration:
                integration.release = r.n
            # 现网基线可能在检查之后变了，写入时按最新的重新选档并核对能否复用
            if trusted_config(s.get(Project, project)) != cfg:
                raise Refused("检查之后项目配置变化，请重新准备发布")
            n, roles = add_run(s, r, "准备", actor.label, main=g.git(g.repo(project), "rev-parse", "--verify", x["main"]))
            s.flush()
            tested = s.get(Step, (n, 0)).spec.get("coverage_source")
            log(s, project, f"开始准备 REL-{r.n}（{version}）：{'、'.join(services) + ' ' if services else ''}{sha[:7]} → {e.get('name') or env}{f'，测试复用 {tested}' if tested else ''}{'，准备好后自动核对部署条件' if auto else ''}", source=actor.source, actor=actor.label)
            left = [y for y in x["known"] if x["diff"][y]["need"] and y not in services]
            result = {"release": f"REL-{r.n}", "version": version, "topics": rel_topics, "commit": sha[:7], "run": f"RUN-{n}", "services": services, "tasks": tasks, "tests_reused": tested,
                      **({"added_for_migration": x["added"]} if x["added"] else {}), **({"not_included": left} if left else {}), **({"migrations": migrations, **backup_info(r, e)} if migrations else {}),
                      **({"approver": "自动核对" if auto else "主会话"} if e.get("production") or gate else {}),
                      **({"gate": gate} if gate else {}), "next": f"ap rel REL-{r.n} --wait"}
    if not result:
        raise ReleaseBlocked("不能部署", missing)
    launch(n, roles)
    service_events.notify_env(project, env)
    return result


@command
def release_preview(actor: Actor, project: str, env: str, service: list[str] = []) -> dict:
    """部署前先看清楚：从哪个版本到哪个版本、包含哪些提交、要不要跑测试、有没有拦住的条件。"""
    x = inspect(project, env, None, service)
    cfg, e, sha = x["cfg"], x["e"], x["sha"]
    rows = []
    for svc in x["services"]:
        d, paths = x["diff"][svc], cfg["services"][svc].get("paths") or ["**"]
        at = next((y for y in d["at"] if y), None)
        found = g.git(g.repo(project), "log", "--format=%h %s", f"{at}..{sha}", "--", *[f":(glob){y}" for y in paths]).splitlines() if at else []
        rows.append({"name": svc, "from": at[:7] if at else "", "commits": found[:20], "total": len(found), "files": len(d["files"]),
                     "settings": [f"{k}：{a if a is not None else '未设置'} → {b}" for k, (a, b) in d["drift"].items()]})
    with read() as s:
        names = [v["name"] for v in cfg["verify"]]  # 复用时只要零点几秒，不能当作测试用时
        last = s.scalar(select(Step.seconds).join(Run, Run.n == Step.run).where(Run.project == project, Step.name.in_(names), Step.state == "pass", Step.seconds > 5).order_by(Step.run.desc()))
    hit = in_window(x["windows"], f"{datetime.now():%H:%M}")
    missing = [*x["missing"], *([f"现在是不允许部署的时间段（{hit}）"] if hit else [])]
    if x["known"] and not rows:
        missing.append("现网已经是最新的")
    return {"commit": sha, "short": sha[:7], "services": rows, "added": x["added"], "migrations": x["migrations"], "windows": x["windows"], "missing": missing,
            "tests_reused": x["tested"], "tests_seconds": round(last) if last else None, "auto_rollback": e.get("on_failure", "rollback") == "rollback"}


@command
def deploy(actor: Actor, release: str, migration_rollback: str | None = None, backup_discussed: bool = False) -> dict:
    """批准部署。"""
    with tx() as s:
        r = get(s, Release, number(release, "REL"), "部署")
        require_active(s.get(Project, r.project))
        cfg, e = env_of(r)
        require_manager(actor)
        if r.status != "待批准":
            raise Refused(f"{release} 是“{r.status}”，不能批准")
        proof = approval(s, r, cfg, e, migration_rollback, backup_discussed)
        backup = backup_info(r, e)
        r.note = f"{r.note} {proof}".strip()
        r.status = "部署中"
        n, roles = add_run(s, r, "部署", actor.label)
        project, env = r.project, r.env
        log(s, project, f"批准部署 {release}：{r.commit[:7]} → {e.get('name') or env} {proof}", source=actor.source, actor=actor.label)
    launch(n, roles)
    service_events.notify_env(project, env)
    return {"release": release, "run": f"RUN-{n}", "evidence": proof, **backup}


@command
def rollback(actor: Actor, release: str, reason: str) -> dict:
    """退回到这次部署之前的版本。按部署时的配置执行。"""
    with tx() as s:
        r = get(s, Release, number(release, "REL"), "部署")
        _, e = env_of(r)
        require_manager(actor)
        if not (r.status in ("部署失败", "退回失败") and r.before) and r.status != LIVE:
            raise Refused("只能退回正在使用的版本")
        for x in s.scalars(select(Release).where(Release.project == r.project, Release.env == r.env, Release.status.in_(("部署中", "退回中")))):
            if e["use"] != "kubernetes" or set(x.services) & set(r.services):
                raise Refused(f"REL-{x.n} 还没结束")
        if not reason.strip():
            raise Refused("请写明退回原因")
        r.status = "退回中"
        n, roles = add_run(s, r, "退回", actor.label)
        project, env = r.project, r.env
        log(s, project, f"退回 {release}：{reason.strip()[:300]}", source=actor.source, actor=actor.label)
    launch(n, roles)
    service_events.notify_env(project, env)
    return {"release": release, "run": f"RUN-{n}"}


@command
def release_cancel(actor: Actor, release: str) -> dict:
    with tx() as s:
        r = get(s, Release, number(release, "REL"), "部署")
        if r.status != "待批准":
            raise Refused(f"{release} 是“{r.status}”，不能取消")
        require_manager(actor)
        r.status, r.updated_at = "已取消", now()
        project, env = r.project, r.env
        log(s, project, f"取消 {release}", source=actor.source, actor=actor.label)
        result = {"release": release, "status": r.status}
    service_events.notify_env(project, env)
    return result


@command
def release_status(actor: Actor, release: str) -> dict:
    with read() as s:
        r = get(s, Release, number(release, "REL"), "部署")
        cfg, e = env_of(r)
        run = s.scalar(select(Run).where(Run.release == r.n).order_by(Run.n.desc()))
        steps = list(s.scalars(select(Step).where(Step.run == run.n).order_by(Step.i)))
        got = pl.receipt(run, steps, list(s.scalars(select(Artifact).where(Artifact.run == run.n))))
        return {"release": release, "version": r.version or r.commit[:7], "topics": r.topics or None, "env": r.env, "status": r.status, "commit": r.commit[:7], "rollback_to": told_before(e, r.before), "run": got["run"], "phase": run.phase,
                "step": got.get("step"), "tests": got.get("tests"), "failures": got.get("failures"), "excerpt": got.get("excerpt"), "url": f"{URL}/#/releases",
                "migrations": r.migrations or None, "note": r.note, **backup_info(r, e), **waiting_gaps(s, r, cfg, e)}


# ---------- 看板 ----------

def views(s, parsed: dict[str, dict | None], health: dict) -> tuple[list, list]:
    """看板的环境和部署列表。"""
    envs = []
    for pid, cfg in parsed.items():
        for name, e in ((cfg or {}).get("environments") or {}).items():
            r = live(s, pid, name)
            envs.append({"id": f"{pid}/{name}", "project": pid, "name": e.get("name") or name, "production": bool(e.get("production")), "approve": "agent", "url": e.get("url") or "",
                         "target": {"docker": "本机 Docker", "kubernetes": f"K8s · {e.get('namespace')}", "command": "自定义命令"}[e["use"]],
                         "version": (r.version or r.commit[:7]) if r else "", "commit": r.commit[:7] if r else "", "deployedAt": r.deployed_at if r else 0,
                         "health": health.get((pid, name), "未检查")})
    out = []
    for r in s.scalars(select(Release).order_by(Release.n.desc()).limit(50)):
        _, e = env_of(r)
        runs = list(s.scalars(select(Run).where(Run.release == r.n).order_by(Run.n)))
        checks = []
        for x in s.scalars(select(Step).where(Step.run == runs[0].n).order_by(Step.i)) if runs else []:
            if x.spec["do"] in ("collect", "checkout", "toolkit"):
                continue
            state = {"pass": "pass", "fail": "fail"}.get(x.state, "pending")
            checks.append({"name": x.name, "state": state, **({"evidence": f"RUN-{runs[0].n}"} if state == "pass" else {})})
        out.append({"id": f"REL-{r.n}", "project": r.project, "env": f"{r.project}/{r.env}", "version": r.version or r.commit[:7], "topics": r.topics or [], "commit": r.commit[:7], "tasks": r.tasks, "status": r.status,
                    "checks": checks, "rollbackTo": {"version": told_before(e, r.before), "commit": ""} if r.before else None, "updatedAt": r.updated_at,
                    "services": r.services, "images": {k: v["ref"] for k, v in r.images.items() if k in r.services}, "note": r.note, "runs": [f"RUN-{x.n}" for x in runs],
                    "approver": "agent" if r.status == "待批准" else r.approver, "migrations": r.migrations, "auto": r.auto, "by": r.by,
                    "before": [x["name"] for x in e.get("before") or []], "autoRollback": e.get("on_failure", "rollback") == "rollback",
                    "avoid": sorted({*(e.get("avoid") or []), *(w for k in r.services for w in env_of(r)[0]["services"][k].get("avoid") or [])}), "missing": []})
    return envs, out
