"""发布门禁与集成状态机回归：每个用例对应 0b8752a..fa61829 审计里的一条缺陷，名称带缺陷编号。"""
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml
from conftest import git

from ap import deploy_gates as dg
from ap import pipeline as pl
from ap.config import parse_config

ROOT = Path(__file__).resolve().parents[2]
CLASH = [{"name": "互斥", "cmd": ["sh", "-c", "! { test -f a.txt && test -f b.txt; }"]}]  # 单独都通过，合在一起必然失败
SLOW = [{"name": "慢", "cmd": ["sh", "-c", "test -f a.txt && test -f b.txt && sleep 30; true"]}]  # 只有集成时才慢
TIERED = {"verify": [{"name": "快", "cmd": ["true"]}, {"name": "全量门禁", "cmd": ["sh", "-c", "! grep -q BROKEN calc.py"]}],
          "verify_profiles": {"docs_only": {"match": ["docs/**"], "steps": ["快"]}, "full": {"match": ["**"], "steps": ["快", "全量门禁"]}}}


def setup(p, repo, *, approve="agent", prod=None, extra=None, **cfg):
    """部署就是把版本号写进 live-<环境> 文件，返回读取函数。"""
    p.ap("import", repo)
    p.tests("demo-app", "unit/test_x.py", "def test_ok():\n    pass\n")
    base = git(repo, "rev-parse", "HEAD")

    def env(name, **more):
        f = p.home / f"live-{name}"
        return {"use": "command", "baseline": base, "health": {"cmd": ["sh", "-c", f"test -s {f}"]},
                "deploy": [{"name": "写入", "cmd": ["sh", "-c", f"echo $AP_VERSION > {f}"]}],
                "rollback": [{"name": "恢复", "cmd": ["sh", "-c", f"echo old > {f}"]}]} | more
    envs = {k: env(k, **v) for k, v in (extra or {}).items()} | {"prod": env("prod", production=True, approve=approve, **(prod or {}))}
    p.config("demo-app", **({"verify": [{"name": "单测", "cmd": ["true"]}], "environments": envs} | cfg))
    p.ap("trust", "demo-app", "--quote", "可以")
    return lambda name="prod": (p.home / f"live-{name}").exists()


def topic(p, name="主题", *a):
    return p.ap("topic", "add", "demo-app", name, "--goal", "g", *a)["topic"]


def add(p, tid, scope, risk="low"):
    return p.ap("add", "demo-app", f"改 {scope}", "--topic", tid, "--goal", "g", "--non-goals", "n", "--scope", scope, "--accept", "ok", "--risk", risk)["task"]


def finish(p, t, files, risk="low"):
    if risk == "high":
        assert p.web("dispatch", task=t, tool="Codex", model="gpt-6.3-astra", family="codex").status_code == 200
        wt = p.home / "data/worktrees" / t
    else:
        wt = Path(p.ap("dispatch", t, "--agent", "codex", "--manual")["path"])
    for name, body in files.items():
        (wt / name).parent.mkdir(parents=True, exist_ok=True)
        (wt / name).write_text(body)
    git(wt, "add", "-f", ".")
    git(wt, "commit", "-qm", f"impl {t}")
    p.ap("submit", t, "--summary", "s", "--tokens", 1)
    if risk == "high":
        p.review(t, "--verdict", "pass", agent="claude")
    else:
        p.ap("review", t, "--verdict", "pass", "--exempt", "回归")
    p.ap("accept", t, "1", "--run", p.ap("test", t, "--wait")["run"])
    r = p.web("close", task=t, risk_left="无")
    assert r.status_code == 200, r.text
    return r.json().get("integration")


def one(p, tid, scope="b.txt", risk="low"):
    """加一个任务并做完。"""
    t = add(p, tid, scope, risk)
    finish(p, t, {scope: f"{scope}\n"}, risk)
    return t


def pair(p, tid):
    """两个并行任务，集成时必须真正合并。返回关闭第二个任务时触发的集成结果。"""
    a, b = add(p, tid, "a.txt"), add(p, tid, "b.txt")
    finish(p, a, {"a.txt": "1\n"})
    return finish(p, b, {"b.txt": "1\n"})


def integ(p, tid):
    return p.ap("topic", "show", tid).get("integration") or {}


def reach(p, tid, status="待合入"):
    p.until(lambda: integ(p, tid).get("status") == status, 25)


def settled(p, r):
    """部署停下来时的状态。"""
    return p.until(lambda: (x := p.ap("rel", r["release"])["status"]) in ("待批准", "已上线", "准备失败", "部署失败", "已回退") and x, 30)


def agent(p, name, session="", **args):
    head = {"Authorization": f"Bearer {(p.home / 'data/token').read_text()}", **({"X-AP-Session": session} if session else {})}
    return httpx.post(f"{p.url}/api/do/{name}", json=args, headers=head, trust_env=False)


def db(p, q, *a):
    with sqlite3.connect(p.home / "data/platform.sqlite", timeout=10) as c:
        return c.execute(q, a).fetchall()


def gated(p, r):
    """停在人工闸门：文案、登记的批准人和实际行为一致。"""
    assert r["approver"] == "用户" and "人工审批闸门" in r.get("policy", "人工审批闸门")
    assert settled(p, r) == "待批准"
    assert db(p, "select approver, auto from release where n=?", int(r["release"][4:])) == [("user", 0)]
    return True


# ---------- P0 ----------

def test_p0_1_p1_2_unapproved_high_risk_stays_gated_across_topics_and_rerelease(p, repo):
    live = setup(p, repo)
    a = topic(p, "高风险")
    high = one(p, a, "calc.py", "high")
    reach(p, a)
    first = p.ap("topic", "merge", a)
    assert gated(p, first) and high in first["policy"]
    # P1-2：主会话不能取消等用户批准的部署，用户可以
    assert agent(p, "release_cancel", release=first["release"]).status_code == 409
    assert p.web("release_cancel", release=first["release"]).status_code == 200
    # 取消后由主会话重发，仍然停下
    again = p.ap("release", "demo-app", "prod", "--deploy")
    assert gated(p, again) and high in again["gate"][0]
    assert p.web("release_cancel", release=again["release"]).status_code == 200
    # 用户在网页上一键部署，也要再确认一次
    assert gated(p, p.web("release", project="demo-app", env="prod", auto=True).json())
    p.web("release_cancel", release="REL-3")
    # 另一个低风险主题合入时，会把没批准的高风险代码一起带上
    b = topic(p, "低风险")
    low = one(p, b)
    reach(p, b)
    merged = p.ap("topic", "merge", b)
    assert gated(p, merged) and not live()
    assert set(json.loads(db(p, "select tasks from release order by n desc limit 1")[0][0])) == {high, low}
    # 用户批准上线后，后面的低风险改动恢复自动部署
    assert p.web("deploy", release=merged["release"]).status_code == 200
    p.until(lambda: p.ap("rel", merged["release"])["status"] == "已上线", 20)
    c = topic(p, "后续低风险")
    one(p, c, "c.txt")
    reach(p, c)
    last = p.ap("topic", "merge", c)
    assert "自动部署" in last["policy"] and settled(p, last) == "已上线"


def test_p0_1_direct_commit_on_risk_high_path_is_gated(p, repo):
    live = setup(p, repo, risk_high=["deploy/**"])
    (repo / "deploy/run.sh").write_text("echo danger\n")
    git(repo, "commit", "-qam", "直接提交")
    tid = topic(p)
    one(p, tid)
    reach(p, tid)
    merged = p.ap("topic", "merge", tid)
    assert gated(p, merged) and "deploy/run.sh" in merged["policy"] and not live()


@pytest.fixture
def lone(repo, monkeypatch):
    """不启动服务，直接对临时仓库调用门禁函数。"""
    monkeypatch.setattr(dg.g, "repo", lambda project: repo)

    def commit(name, body="x\n"):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(body)
        git(repo, "add", ".")
        git(repo, "commit", "-qm", name)
        return git(repo, "rev-parse", "HEAD")
    return commit


def scope(sha, at, old, **cfg):
    return {"services": list(at), "diff": {k: {"at": v} for k, v in at.items()}, "old": SimpleNamespace(commit=old) if old else None, "e": {}, "sha": sha,
            "cfg": cfg, "migrations": [], "handled": ""}


def test_p0_1_each_service_is_judged_from_its_own_baseline(lone, repo):
    base = git(repo, "rev-parse", "HEAD")
    risky = lone("deploy/a/b.yaml")
    head = lone("web/x.js")
    reasons = lambda **k: dg.risk_reasons("demo-app", scope(head, risk_high=["deploy/**/*.yaml"], **k), [])  # noqa: E731
    # web 刚部署到 risky，api 还停在 base：只发 web 不含高风险改动，发 api 就含
    assert reasons(at={"web": [risky]}, old=risky) == []
    assert "deploy/a/b.yaml" in reasons(at={"api": [base]}, old=risky)[0]
    assert "deploy/a/b.yaml" in reasons(at={"web": [risky], "api": [base]}, old=risky)[0]
    assert "看不出现网版本" in reasons(at={"api": [None]}, old=risky)[0]  # 按全部文件都是新的算
    assert dg.bases(scope(head, {}, None)) == {None}


def test_p0_2_unknown_target_env_never_falls_back_to_production(p, repo):
    live = setup(p, repo, extra={"staging": {}})
    refused = p.ap("topic", "add", "demo-app", "写错", "--goal", "g", "--target-env", "stagin", code=2)
    assert "stagin" in refused["error"] and "staging" in refused["missing"][0] and "prod" in refused["missing"][0]
    tid = topic(p, "环境", "--target-env", "staging")
    assert "prdo" in p.ap("topic", "edit", tid, "--target-env", "prdo", code=2)["error"]
    one(p, tid)
    reach(p, tid)
    # 立项之后环境改名：合入前就拒绝，主线不动
    path = p.home / "projects/demo-app/project.yaml"
    cfg = yaml.safe_load(path.read_text())
    cfg["environments"]["pre"] = cfg["environments"].pop("staging")
    p.config("demo-app", environments=cfg["environments"])
    p.ap("trust", "demo-app", "--quote", "可以")
    head = git(repo, "rev-parse", "HEAD")
    assert "staging" in p.ap("topic", "merge", tid, code=2)["error"]
    assert git(repo, "rev-parse", "HEAD") == head and not live() and db(p, "select count(*) from release") == [(0,)]
    p.ap("topic", "edit", tid, "--target-env", "pre")
    assert settled(p, p.ap("topic", "merge", tid)) == "已上线"
    assert db(p, "select env from release") == [("pre",)] and not live()


# ---------- P1：测试覆盖 ----------

def test_p1_1_reduced_integration_run_is_not_reused_for_full_release(p, repo):
    live = setup(p, repo, **TIERED)
    (repo / "calc.py").write_text("BROKEN\n")
    git(repo, "commit", "-qam", "没部署过的坏提交")
    tid = topic(p, "文档")
    a, b = add(p, tid, "docs/a.md"), add(p, tid, "docs/b.md")
    finish(p, a, {"docs/a.md": "1\n"})
    finish(p, b, {"docs/b.md": "1\n"})
    reach(p, tid)
    merged = p.ap("topic", "merge", tid)
    assert settled(p, merged) == "准备失败" and not live()
    rows = db(p, "select r.phase, r.config_hash, group_concat(s.name) from run r join step s on s.run=r.n where r.phase is not null group by r.n order by r.n")
    assert [x[0] for x in rows] == ["集成", "准备"] and "全量门禁" not in rows[0][2] and "全量门禁" in rows[1][2]
    assert rows[0][1] != rows[1][1]  # 精简档位和全量的配置摘要不同


@pytest.mark.parametrize("after", [{}, {"after": "staging"}])
def test_p1_1_reduced_staging_run_is_not_reused_for_production(p, repo, after):
    old = git(repo, "rev-parse", "HEAD")
    (repo / "calc.py").write_text("BROKEN\n")
    git(repo, "commit", "-qam", "坏提交")
    mid = git(repo, "rev-parse", "HEAD")
    live = setup(p, repo, prod={"baseline": old, **after}, extra={"staging": {"baseline": mid}}, **TIERED)
    (repo / "docs").mkdir()
    (repo / "docs/a.md").write_text("x\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "docs")
    assert settled(p, p.ap("release", "demo-app", "staging")) == "已上线"
    r = p.ap("release", "demo-app", "prod", "--deploy")
    assert not r.get("tests_reused") and settled(p, r) == "准备失败" and not live()


def test_p1_1_coverage_compares_whole_step_definitions():
    """名字相同但命令改过不算覆盖；超集可以复用；有一步失败的运行不能复用。"""
    fast, full = {"name": "快", "cmd": ["true"]}, {"name": "全量", "cmd": ["make", "full"]}
    ran = lambda *xs, bad=False: [SimpleNamespace(spec=x | {"do": "run", "test": False, "role": "step", "reuse": True}, state="fail" if bad else "pass") for x in xs]  # noqa: E731

    class Fake:
        def __init__(self, steps):
            self.got = [[SimpleNamespace(n=7, phase="准备")], steps]

        def scalars(self, q):
            return self.got.pop(0)
    run = lambda steps, need, base=None: dg.tested_run(Fake(steps), "x", "c", "h", need, base)  # noqa: E731
    assert run(ran(fast, full), [fast]) == run(ran(fast, full), [full, fast]) == "RUN-7"
    assert run(ran(fast), [fast, full]) is None
    assert run(ran(fast, full), [full | {"cmd": ["make", "less"]}]) is None
    assert run(ran(fast, full, bad=True), [fast]) is None and run([], [fast]) is None and run(ran(fast), []) is None
    # 卫生检查：基线一致才算同一项检查，不知道基线时不能认成任何有基线的结果
    lint = {"name": "卫生", "use": "hygiene"}
    at = {x["base"]: x for x in (pl.plan({}, [lint], base=b)[1] for b in ("old", "mid"))}
    assert run(ran(at["old"], fast), [lint, fast], "old") == run(ran(at["old"]), [at["old"]]) == run(ran(lint), [lint]) == "RUN-7"
    assert run(ran(at["mid"]), [lint], "old") is None and run(ran(at["mid"]), [at["old"]], "mid") is None
    assert run(ran(at["mid"]), [lint]) is None and run(ran(lint), [lint], "old") is None
    assert run(ran(fast), [fast], "old") == "RUN-7"  # 普通步骤不受基线影响


LINTED = {"verify": [{"name": "卫生检查", "use": "hygiene"}, {"name": "全量门禁", "cmd": ["true"]}],
          "verify_profiles": {"docs_only": {"match": ["docs/**"], "steps": ["卫生检查"]}, "full": {"match": ["**"], "steps": ["卫生检查", "全量门禁"]}}}


def put(repo, **files):
    """直接向主线提交，返回提交号。文件名里的 __ 表示目录。"""
    for name, body in files.items():
        f = repo / name.replace("__", "/").replace("_py", ".py").replace("_md", ".md")
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(body)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "、".join(files))
    return git(repo, "rev-parse", "HEAD")


def lint_failed(p, r):
    """准备阶段真的按现网基线跑了卫生检查，并且没有通过。"""
    assert not r.get("tests_reused") and settled(p, r) == "准备失败"
    return p.ap("rel", r["release"])["failures"][0]["name"]


@pytest.mark.parametrize("bad, after, check", [
    ({"docs__a_md": "[坏](missing.md)\n"}, {"docs__ok_md": "ok\n"}, "markdown_links"),  # 1A：docs_only 档位
    ({"big_py": "x = 1\n" * 910}, {"app_py": "x = 1\n"}, "line_ratchet"),  # 1B：full 档位
])
def test_p1_1_staging_hygiene_pass_is_not_reused_for_older_production_baseline(p, repo, bad, after, check):
    old = put(repo, big_py="x = 1\n" * 810, docs__a_md="a\n")
    mid = put(repo, **bad)
    live = setup(p, repo, prod={"baseline": old}, extra={"staging": {"baseline": mid}}, **LINTED)
    put(repo, **after)
    assert settled(p, p.ap("release", "demo-app", "staging")) == "已上线"
    assert check in lint_failed(p, p.ap("release", "demo-app", "prod", "--deploy")) and not live()


@pytest.mark.parametrize("same", [False, True])
def test_p1_1_task_hygiene_pass_is_reused_only_for_the_same_baseline(p, repo, same):
    """1C-bis：没有 staging，主线上有直接提交，再合入一个正常任务。现网就在任务基线上时应当复用，更旧时必须重跑。"""
    old = put(repo, big_py="x = 1\n" * 810)
    mid = put(repo, big_py="x = 1\n" * 910)
    live = setup(p, repo, prod={"baseline": mid if same else old}, **LINTED)
    tid = topic(p)
    one(p, tid, "app.py")
    reach(p, tid)
    assert db(p, "select count(*) from run where phase='集成'") == [(0,)]  # 任务和集成的基线相同，直接复用任务的结果
    merged = p.ap("topic", "merge", tid)
    names = [x[0] for x in db(p, "select s.name from step s join run r on r.n=s.run where r.phase='准备' order by s.i")]
    if same:
        assert settled(p, merged) == "已上线" and live() and "卫生检查" not in names
    else:
        assert "line_ratchet" in lint_failed(p, merged) and not live() and "卫生检查" in names


def test_p1_3_approve_user_needs_second_confirmation_after_web_merge(p, repo):
    live = setup(p, repo, approve="user")
    tid = topic(p)
    one(p, tid)
    reach(p, tid)
    merged = p.web("topic_merge", topic=tid).json()
    assert merged["status"] == "已合入" and "用户批准" in merged["policy"]
    assert gated(p, merged) and not live()
    assert (repo / "b.txt").exists()
    assert p.web("deploy", release=merged["release"]).status_code == 200
    p.until(lambda: p.ap("rel", merged["release"])["status"] == "已上线", 20)


def test_p1_4_files_packed_into_images_never_get_docs_only(lone, repo):
    cfg = parse_config((ROOT / "projects/example-k8s/project.yaml").read_text())
    pick = lambda base, sha, c=cfg: [x["name"] for x in pl.release_verify_steps(c, "demo-app", base, sha, False)]  # noqa: E731
    full = [x["name"] for x in pl._default_steps(cfg)]
    last = git(repo, "rev-parse", "HEAD")
    for name in ("research/entity/data/a.json", "prompts/x.md", "skills/y/SKILL.md", "skills/y/README.md"):
        sha = lone(name)
        assert pick(last, sha) == full, name
        last = sha
    sha = lone("docs/guide.md")
    assert pick(last, sha) == ["卫生检查"]
    # 通用防线：配置写宽了也拦得住；没写 paths 的服务视为包含全部文件
    wide = cfg | {"verify_profiles": cfg["verify_profiles"] | {"docs_only": {"match": ["**"], "steps": ["卫生检查"]}}}
    assert pick(sha, prompt := lone("prompts/z.md"), wide) == full
    assert pick(prompt, last := lone("docs/more.md"), wide) == ["卫生检查"]
    assert pick(last, lone("docs/third.md"), wide | {"services": {"api": {"image": "x"}}}) == full


# ---------- P1：集成与合入 ----------

def test_p1_5_skip_verify_is_user_only_and_leaves_a_trace(p, repo):
    setup(p, repo, verify=CLASH)
    tid = topic(p, "跳过", "--no-auto-deploy")
    pair(p, tid)
    p.ap("topic", "integrate", tid)
    reach(p, tid, "验证失败")
    assert "只有用户" in p.ap("topic", "integrate", tid, "--skip-verify", code=2)["error"]
    assert integ(p, tid)["status"] == "验证失败"
    mark = "未验证（用户跳过集成验证）"
    r = p.web("topic_integrate", topic=tid, skip_verify=True).json()
    assert r["status"] == "待合入" and r["warning"] == mark and integ(p, tid)["error"] == mark
    assert p.ap("topic", "merge", tid)["warning"] == mark
    assert integ(p, tid)["status"] == "已合入" and integ(p, tid)["error"] == mark  # 合入后仍看得到
    assert len([e for e in p.state()["events"] if mark in e["text"]]) == 2


def test_p1_6_merge_refuses_when_tasks_changed_after_integration(p, repo):
    setup(p, repo)
    tid, other = topic(p, "甲"), topic(p, "乙")
    pair(p, tid)
    reach(p, tid)
    head = git(repo, "rev-parse", "HEAD")
    # 新增未完成的任务
    extra = add(p, tid, "c.txt")
    assert any(extra in x for x in p.ap("topic", "merge", tid, code=2)["missing"])
    p.ap("edit", extra, "--topic", other)
    # 移走已经集成的任务
    first = integ(p, tid)["tasks"][0]
    p.ap("edit", first, "--topic", other)
    assert any(first in x for x in p.ap("topic", "merge", tid, code=2)["missing"])
    p.ap("edit", first, "--topic", tid)
    # 任务重新提交过：变新、变旧都要重新集成，而且不能一直返回旧的集成
    row = json.loads(db(p, "select delivery from task where id=?", first)[0][0])
    wt = p.home / "data/worktrees" / first
    (wt / "a.txt").write_text("2\n")
    git(wt, "commit", "-qam", "再改")
    with sqlite3.connect(p.home / "data/platform.sqlite", timeout=10) as c:
        c.execute("update task set delivery=? where id=?", (json.dumps(row | {"commit": git(wt, "rev-parse", "HEAD")}), first))
    assert any(first in x for x in p.ap("topic", "merge", tid, code=2)["missing"])
    assert git(repo, "rev-parse", "HEAD") == head
    old = integ(p, tid)["id"]
    again = p.ap("topic", "integrate", tid)
    assert again["integration"] != old and "existing" not in again
    reach(p, tid)
    assert p.ap("topic", "integrate", tid)["existing"]  # 没有变化时仍然幂等
    with sqlite3.connect(p.home / "data/platform.sqlite", timeout=10) as c:
        c.execute("update task set delivery=? where id=?", (json.dumps(row), first))
    assert "已不是任何任务的交付" in "".join(p.ap("topic", "merge", tid, code=2)["missing"])
    p.ap("topic", "integrate", tid)
    reach(p, tid)
    assert p.ap("topic", "merge", tid)["status"] == "已合入" and (repo / "a.txt").read_text() == "1\n"


def test_p1_7_p2_10_cancelled_run_settles_integration_and_respects_lease(p, repo):
    setup(p, repo, verify=SLOW)
    tid = topic(p, "取消", "--no-auto-deploy")
    pair(p, tid)
    run = p.ap("topic", "integrate", tid)["run"]
    # P2-10：不持有租约的主会话不能取消
    assert agent(p, "claim_lease", "S1", project="demo-app").status_code == 200
    got = agent(p, "run_cancel", "S2", run=run)
    assert got.status_code == 409 and "租约" in got.json()["error"] and integ(p, tid)["status"] == "验证中"
    assert agent(p, "run_cancel", "S1", run=run).status_code == 200
    assert integ(p, tid)["status"] == "验证失败" and "集成验证已取消" in integ(p, tid)["error"]
    again = agent(p, "topic_integrate", "S1", topic=tid).json()
    assert again["status"] == "验证中" and "existing" not in again
    assert p.web("run_cancel", run=again["run"]).status_code == 200


def test_p1_7_merge_crash_or_leftover_never_sticks(p, repo):
    setup(p, repo)
    tid = topic(p, "卡死", "--no-auto-deploy")
    pair(p, tid)
    folder = p.home / "data/integrations"
    folder.mkdir()
    folder.chmod(0o500)
    try:
        failed = p.ap("topic", "integrate", tid)
    finally:
        folder.chmod(0o700)
    assert failed["status"] == "合入失败" and failed["error"] and integ(p, tid)["status"] == "合入失败"
    # 失败后可以直接重来，不留工作目录
    assert p.ap("topic", "integrate", tid)["status"] == "验证中"
    reach(p, tid)
    assert not list(folder.iterdir()) and "INT-" not in git(p.home / "repos/demo-app", "worktree", "list")

    def leave_merging():
        with sqlite3.connect(p.home / "data/platform.sqlite", timeout=10) as c:
            c.execute("update integration set status='合并中', `commit`=null, run=null where n=(select max(n) from integration)")
    # 上次中断留下的“合并中”：重新集成时收尾
    leave_merging()
    again = p.ap("topic", "integrate", tid)
    assert "existing" not in again and [x[0] for x in db(p, "select status from integration order by n")][:2] == ["合入失败", "合入失败"]
    reach(p, tid)
    # 服务重启时也收尾，看板上才会出现“重新集成”
    leave_merging()
    p.kill()
    p.ap("up")
    assert integ(p, tid)["status"] == "合入失败" and "中断" in integ(p, tid)["error"]


def test_p1_8_merge_never_overwrites_ignored_local_files(p, repo):
    setup(p, repo)
    (repo / ".git/info/exclude").write_text("local.env\ncache/\n")
    (repo / "local.env").write_text("本机密钥\n")
    (repo / "cache").mkdir()
    (repo / "cache/x").write_text("本机缓存\n")
    head = git(repo, "rev-parse", "HEAD")
    for name in ("local.env", "cache/x"):
        tid = topic(p, name, "--no-auto-deploy")
        one(p, tid, name)
        p.ap("topic", "integrate", tid)
        reach(p, tid)
        assert name in p.ap("topic", "merge", tid, code=2)["error"]
        assert integ(p, tid)["status"] == "待合入"
    assert (repo / "local.env").read_text() == "本机密钥\n" and (repo / "cache/x").read_text() == "本机缓存\n"
    assert git(repo, "rev-parse", "HEAD") == head and git(repo, "status", "--porcelain") == ""


# ---------- P2 ----------

def test_p2_1_non_production_high_risk_really_stops(p, repo):
    live = setup(p, repo, extra={"staging": {}})
    low = topic(p, "低", "--target-env", "staging")
    one(p, low)
    reach(p, low)
    merged = p.ap("topic", "merge", low)
    assert "自动部署" in merged["policy"] and settled(p, merged) == "已上线" and live("staging")
    (p.home / "live-staging").unlink()
    high = topic(p, "高", "--target-env", "staging")
    one(p, high, "calc.py", "high")
    reach(p, high)
    merged = p.ap("topic", "merge", high)
    assert gated(p, merged) and not live("staging")
    assert "只能由用户" in p.ap("deploy", merged["release"], code=2)["error"]
    assert p.web("deploy", release=merged["release"]).status_code == 200
    p.until(lambda: p.ap("rel", merged["release"])["status"] == "已上线", 20)
    assert p.ap("rollback", merged["release"], "--reason", "演练")["run"]  # 非生产的退回不需要用户


def test_p2_2_concurrent_integrate_creates_one_integration_and_one_run(p, repo):
    setup(p, repo, verify=[{"name": "慢", "cmd": ["sleep", "1"]}])
    tid = topic(p, "并发", "--no-auto-deploy")
    pair(p, tid)
    with ThreadPoolExecutor(6) as pool:
        got = [r.json() for r in pool.map(lambda _: p.web("topic_integrate", topic=tid), range(6))]
    assert len({x["integration"] for x in got}) == 1 and sum(bool(x.get("existing")) for x in got) == 5
    assert db(p, "select count(*) from integration") == [(1,)] and db(p, "select count(*) from run where phase='集成'") == [(1,)]
    reach(p, tid)
    p.ap("topic", "edit", tid, "--auto-deploy")
    with ThreadPoolExecutor(4) as pool:
        assert {r.status_code for r in pool.map(lambda _: p.web("topic_merge", topic=tid), range(4))} == {200}
    assert db(p, "select count(*) from release") == [(1,)]


def test_p2_3_p2_4_merge_ignores_fetch_head_rewrites_and_global_gpg_signing(p, repo, monkeypatch):
    """编辑器后台 fetch 改写 FETCH_HEAD、全局开启签名但签名程序不可用，都不影响集成与合入。"""
    real = next(Path(d) / "git" for d in p.env["PATH"].split(":") if (Path(d) / "git").exists())
    shim = p.home / "bin"
    shim.mkdir()
    base = git(repo, "rev-parse", "HEAD")
    (shim / "git").write_text(f'#!/bin/sh\n"{real}" "$@"; code=$?\ncase "$*" in *fetch*ap-int*) echo "{base}\t\tbranch main of x" > "{repo}/.git/FETCH_HEAD";; esac\nexit $code\n')
    (shim / "git").chmod(0o755)
    conf = p.home / "gitconfig"
    conf.write_text("[commit]\n\tgpgsign = true\n[tag]\n\tgpgsign = true\n[gpg]\n\tprogram = /usr/bin/false\n")
    p.ap("down")
    p.env |= {"PATH": f"{shim}:{p.env['PATH']}", "GIT_CONFIG_GLOBAL": str(conf)}
    p.ap("up")
    setup(p, repo)
    tid = topic(p, "签名", "--no-auto-deploy")
    pair(p, tid)
    assert p.ap("topic", "integrate", tid)["status"] == "验证中"
    reach(p, tid)
    merged = p.ap("topic", "merge", tid)
    assert "main of x" in (repo / ".git/FETCH_HEAD").read_text()  # 确实被改写过
    assert git(repo, "rev-parse", "--short=7", "HEAD") == merged["commit"] and (repo / "a.txt").exists() and (repo / "b.txt").exists()
