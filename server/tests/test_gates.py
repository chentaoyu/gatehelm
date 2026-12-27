"""身份、证据和范围：清单第 1、2、8 至 16、61 条。增减用例的规则见 docs/TESTING.md。"""
import itertools
from pathlib import Path

from conftest import (
    GOOD,
    add,
    deliver,
    ended,
    finish,
    formal,
    git,
    one,
    reviewer,
    settled,
    setup,
    topic,
    work,
    write,
)

from ap.config import scopes_overlap
from ap.core import COMMANDS

RISKY = "calc.py"


def test_workers_stay_in_their_own_task_and_forged_callers_are_refused(p, repo):
    setup(p, repo)
    mine, other = add(p, None, "a.txt", "medium"), add(p, None, "b.txt", "medium")
    d = p.do("dispatch", task=mine, tool="Codex", family="gpt")["dispatch"]
    p.do("prepare_worker", dispatch=d)
    p.do("progress", d, task=mine, text="在改")
    trial = p.do("test", task=mine, trial=True)["run"]
    for name, args in (("show", {}), ("progress", {"text": "x"}), ("submit", {"summary": "s"}), ("test", {"trial": True}), ("ask", {"question": "x", "option": ["a", "b"]})):
        assert "只能操作自己的任务" in p.no(name, d, task=other, **args), name
    assert p.sql("select count(*) from event where task=? and text not like '创建任务%'", other) == [(0,)]
    for name, args in (("close", {"task": mine}), ("review", {"task": mine, "verdict": "pass"}), ("dispatch", {"task": other, "tool": "Codex"}),
                       ("dispatch_review", {"task": mine, "tool": "Claude"}), ("task_amend", {"task": mine, "reason": "x", "goal": "Worker 改的"}),
                       ("task_cancel", {"task": mine, "reason": "x"}), ("topic_merge", {"topic": "x"}), ("answer", {"question": "Q-1", "answer": "甲", "reason": "x"}),
                       ("accept", {"task": mine, "item": 1, "run": trial}), ("trust", {"project": "demo-app", "reason": "x"})):
        assert "不能执行这个操作" in p.no(name, d, **args), name
    assert "正式测试由主会话启动" in p.no("test", d, task=mine)
    write(p, mine, {"a.txt": "1\n"})
    p.do("submit", d, task=mine, summary="s")
    assert p.post("progress", d, task=mine, text="还想改").status_code == 401  # 派工结束后令牌失效
    r = reviewer(p, mine)
    assert "不能执行这个操作" in p.no("submit", r, task=mine, summary="s")
    assert "只能操作自己的任务" in p.no("review", r, task=other, verdict="pass")

    web = {"X-AP-Web": "1", "Origin": p.url}
    for head in ({}, {"X-AP-Web": "1"}, web | {"Origin": "http://evil.example"}, {"Authorization": "Bearer guess"}, {"Authorization": "Bearer guess", "X-AP-Worker": "1"}):
        assert p.http.post("/api/do/pause", json={"project": "demo-app"}, headers=head).status_code == 401, head
    assert p.http.post("/api/do/pause", json={"project": "demo-app"}, headers=web | {"Host": "evil.example"}).status_code == 403
    assert p.http.get("/api/state", headers={"Host": "evil.example"}).status_code == 403
    assert not p.state()["projects"][0]["paused"]


def test_dashboard_cannot_change_anything(p, repo):
    p.env |= {"AP_ACTOR": "你", "AP_SESSION_ID": "sess-x"}
    setup(p, repo)
    t, done = add(p, None, "a.txt"), add(p, None, "b.txt")
    deliver(p, done, {"b.txt": "1\n"})
    before = p.sql("select * from task"), p.sql("select * from project"), p.sql("select * from event")
    for name in sorted(COMMANDS.keys() - {"run_status", "release_preview"}):
        assert p.web(name, project="demo-app", task=t, reason="x").status_code == 403, name
    assert p.http.post("/api/projects/probe", json={"path": str(repo)}, headers={"X-AP-Web": "1", "Origin": p.url}).status_code == 403
    assert (p.sql("select * from task"), p.sql("select * from project"), p.sql("select * from event")) == before
    run = p.do("test", task=done, trial=True)["run"]
    assert p.web("run_status", run=run).status_code == p.web("release_preview", project="demo-app", env="prod").status_code == 200
    p.ap("cancel", t, "--reason", "不做了")  # 会话自报的名称不能冒充用户
    assert p.sql("select source, actor from event where task=? order by seq desc limit 1", t) == [("claimed", "主会话")]


def test_main_session_delivers_high_risk_work_and_amendments_void_old_evidence(p, repo):
    bad = p.home / "bad"
    setup(p, repo, verify=[{"name": "单测", "cmd": ["test", "!", "-e", str(bad)]}])
    tid = topic(p, "全程", "--no-auto-deploy")
    t = p.do("task_add", project="demo-app", title="改", goal="旧目标", non_goals="旧不做", scope=["a.txt"], accept=["旧标准", "留下"], risk="medium", topic=tid)["task"]
    assert "原因" in p.no("task_edit", task=t, risk="low")
    p.do("task_edit", task=t, risk="high")
    deliver(p, t, {"a.txt": "1\n"})
    brief = lambda d: (p.home / "data/workers" / d / "brief.md").read_text()  # noqa: E731
    row = lambda: next(x for x in p.state()["tasks"] if x["id"] == t)  # noqa: E731

    def prove(old=None):
        """重新审查、测试，逐条验收，返回运行编号和这次审查的任务书。old 是已作废的运行。"""
        d = reviewer(p, t)
        p.do("review", d, task=t, verdict="pass")
        assert "没有通过的验证流水线" in p.no("close", task=t, risk_left="无")
        assert not old or "不能作为证据" in p.no("accept", task=t, item=1, run=old)
        run = formal(p, t)["run"]
        for i in range(len(row()["criteria"])):
            p.do("accept", task=t, item=i + 1, run=run)
        return run, brief(d)
    run, text = prove()
    assert "要求修订" not in text and row()["status"] == "accept"
    p.do("task_amend", task=t, reason="依据", note="只补充说明")
    assert row()["status"] == "accept" and [c["state"] for c in row()["criteria"]] == ["pass", "pass"]  # 只加裁决不影响证据

    late = p.do("dispatch_review", task=t, tool="Claude", model="claude-opus-5-6", family="claude")["dispatch"]  # 修订前派出、修订后才交的审查
    p.do("prepare_worker", dispatch=late)
    for i, (change, old, new) in enumerate((({"goal": "新目标"}, "旧目标", "新目标"), ({"non_goals": "新不做"}, "旧不做", "新不做"),
                                            ({"scope": ["a.txt", "more.txt"]}, "['a.txt']", "more.txt"), ({"accept": ["新标准", "留下"]}, "旧标准", "新标准"))):
        p.do("task_amend", task=t, reason=f"依据{i}", **change)
        assert row()["status"] == "review" and {c["state"] for c in row()["criteria"]} == {"pending"}, change
        assert "待审查" in p.no("close", task=t, risk_left="无"), change
        if i == 0:
            assert "已修订" in p.no("review", late, task=t, verdict="pass")
            p.do("worker_ended", dispatch=late, reason="审查的是旧要求")
        was, (run, text) = run, prove(run)
        assert run != was and "要求修订" in text and old in text and new in text and f"依据{i}" in text, change

    p.do("send_back", task=t, reason="复核")
    assert "首次派工前" in p.no("task_edit", task=t, risk="low", reason="想省事")  # 派过工就不能降低风险来绕开审查
    deliver(p, t, {"a.txt": "2\n"})

    # 审查通过后一条命令收尾：缺审查、测试失败就停下，后面的都不做；再次运行接着做，不重复测试
    done = lambda code=0: p.ap("finish", t, "--risk-left", "无", "--note", "2=看过实物", code=code)  # noqa: E731
    runs = lambda: p.sql("select count(*) from run where task=? and trial=0", t)[0][0]  # noqa: E731
    was = runs()
    assert "审查" in str(done(1)) and row()["status"] == "review" and runs() == was
    p.do("review", reviewer(p, t), task=t, verdict="pass")
    bad.touch()
    assert "失败" in str(done(1)) and row()["status"] == "accept" and {c["state"] for c in row()["criteria"]} == {"pending"}
    bad.unlink()
    other = add(p, tid, "b.txt")
    assert other in str(done()) and row()["status"] == "done" and not (repo / "a.txt").exists()  # 同主题还有任务没做完，先不合入
    assert ["RUN-" in row()["criteria"][0]["evidence"], row()["criteria"][1]["evidence"]] == [True, "主会话确认：看过实物"]
    was = runs()
    p.do("task_cancel", task=other, reason="不做了")
    git(repo, "commit", "-q", "--allow-empty", "-m", "主线前进")
    bad.touch()
    assert "集成" in str(done(1)) and not (repo / "a.txt").exists()
    bad.unlink()
    assert "已合入" in str(done()) and (repo / "a.txt").read_text() == "2\n" and runs() == was  # 集成失败过，处理后重新集成
    p.sql("update integration set error='合入后待同步' where status='已合入'")  # 合入后中断：再次运行要接着做完
    assert "已合入" in str(done()) and not p.sql("select 1 from integration where error is not null and status='已合入'")
    head = git(repo, "rev-parse", "HEAD")
    assert "已合入" in str(done()) and git(repo, "rev-parse", "HEAD") == head  # 做完了再运行也没有副作用


def test_only_the_lease_holder_writes(p, repo):
    # 不受租约约束的命令逐个写明原因。以后新增的写命令没有登记时，这条会失败
    free = {"show", "history", "next_steps", "run_status", "excerpt", "release_status", "release_preview", "queue_status", "pool_list", "check_quota_cmd", "route",
            "doctor", "resume", "project_context", "model_list", "worker_info", "usage_summary", "scorecard", "services", "topic_list", "topic_show", "project_validate",  # 只读
            "claim_lease", "release_lease",  # 租约自身，另有规则
            "project_add", "queue_config", "pool_pause", "pool_resume", "pool_config", "model_refresh", "model_pin", "model_toggle",  # 不属于某个项目
            "clients_provision", "install_cli"}  # 只改本机的客户端规则和命令
    setup(p, repo)
    tid = topic(p, "租约", "--no-auto-deploy")
    done = one(p, tid)
    t = add(p, tid, "a.txt")
    d = p.do("dispatch", task=t, tool="Codex", family="gpt")["dispatch"]
    q = p.do("ask", task=t, question="选哪个？", option=["甲", "乙"])["question"]
    (repo / "c.txt").write_text("1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "c")
    rel = p.do("release", project="demo-app", env="prod")
    p.do("claim_lease", "", "s1", project="demo-app")
    args = {"project": "demo-app", "task": t, "topic": tid, "dispatch": d, "question": q, "run": rel["run"], "release": rel["release"], "target": t, "path": "/x", "env": "prod",
            "title": "x", "name": "x", "goal": "g", "doing": "x", "reason": "x", "summary": "x", "text": "x", "answer": "甲", "tool": "Codex", "verdict": "pass", "item": 1,
            "step": 1, "result": "failed", "option": ["a", "b"], "agent": "codex",
            "yaml_text": (p.home / "projects/demo-app/project.yaml").read_text()}
    before = p.sql("select * from task order by id"), p.sql("select * from topic")
    for name in sorted(COMMANDS.keys() - free):
        need = {k: v for k, v in args.items() if k in COMMANDS[name].__annotations__}
        if name == "ask":
            need["question"] = "再问？"
        for session in ("s2", ""):
            assert "主控租约由" in p.no(name, "", session, **need), name
    assert (p.sql("select * from task order by id"), p.sql("select * from topic")) == before
    p.do("show", "", "s2", task=done)
    p.do("progress", "", "s1", task=t, text="持有者照常写")

    assert "主控租约" in p.no("claim_lease", "", "s2", project="demo-app")
    for session in ("s2", ""):
        assert "只能由租约持有者" in p.no("release_lease", "", session, project="demo-app")
    p.do("claim_lease", "", "s2", project="demo-app", takeover=True)
    p.no("progress", "", "s1", task=t, text="x")
    p.sql("update lease set expires_at=1")
    p.do("progress", "", "s1", task=t, text="过期后不再占用")


def test_close_requires_every_piece_of_evidence(p, repo):
    setup(p, repo, risk_high=["deploy/**"])
    main = git(repo, "rev-parse", "HEAD"), git(repo, "status", "--porcelain")
    first, t = add(p, None, "a.txt"), add(p, None, "b.txt", "medium")
    p.do("task_edit", task=t, depends_on=[first])
    assert f"依赖未完成：{first}" in p.no("dispatch", task=t, tool="Codex")
    finish(p, first, {"a.txt": "1\n"})
    who = {"task": t, "risk_left": "无"}

    deliver(p, t, {"b.txt": "1\n"})
    d = reviewer(p, t)
    assert "还有阻断问题没处理" in p.no("review", d, task=t, verdict="pass", finding=["有错"])
    p.do("review", d, task=t, verdict="pass", note="看过")
    own = ended(p, p.do("test", task=t, trial=True)["run"])["run"]
    p.sql("update run set trial=0, task=? where n=?", first, int(own[4:]))  # 提交和测试代码都一样，只有任务不同
    assert "不能作为证据" in p.no("accept", task=t, item=1, run=own)
    assert p.no("close", task=t).split("；")[1:] == ["验收未通过：ok", "没有通过的验证流水线", "没有写明剩余风险"]
    run = formal(p, t)["run"]
    assert p.no("close", **who).split("；")[1:] == ["验收未通过：ok"]
    p.do("accept", task=t, item=1, run=run)
    kept = p.sql("select test_review, verified, findings from task where id=?", t)[0]

    def lacking(column, value):
        """只缺这一项证据时，原因里也只有这一项。"""
        p.sql(f"update task set {column}=? where id=?", value, t)  # noqa: S608
        out = p.no("close", **who).split("；")[1:]
        p.sql("update task set test_review=?, verified=?, findings=? where id=?", *kept, t)
        return out
    assert lacking("verified", None) == ["没有通过的验证流水线"]
    p.sql("update task set criteria=? where id=?", '[{"text": "ok", "state": "pass"}]', t)
    assert p.no("close", **who).split("；")[1:] == ["验收未通过：ok"]  # 标成通过但没有证据
    p.do("accept", task=t, item=1, run=run)
    n, tokens = p.sql("select n, tokens from dispatch where task=? and kind='实现'", t)[0]
    for change, back, why in (("outcome=null", "outcome='已核收'", "没有登记结果"), ("tokens=null, tokens_missing=null", f"tokens={tokens}", "没有用量，也没写原因")):
        p.sql(f"update dispatch set {change} where n=?", n)  # noqa: S608
        assert p.no("close", **who).split("；")[1:] == [f"派工 D-{n} {why}"]
        p.sql(f"update dispatch set {back} where n=?", n)  # noqa: S608
    assert lacking("findings", '[{"text": "有错", "blocking": true}]') == ["阻断问题未处理：有错"]
    p.sql("update dispatch set outcome='x' where task=? and kind='审查'", t)
    assert p.no("close", **who).split("；")[1:] == ["缺少独立审查"]
    p.sql("update dispatch set outcome='已核收' where task=? and kind='审查'", t)
    assert p.do("close", **who)["status"] == "已完成"
    assert (git(repo, "rev-parse", "HEAD"), git(repo, "status", "--porcelain")) == main  # 原仓库始终没有被动过

    risky = add(p, None, "deploy/run.sh")
    assert deliver(p, risky, {"deploy/run.sh": "echo 2\n"})["risk"] == "high"  # 改到高风险文件自动升级


def test_old_evidence_expires_when_code_tests_or_config_change(p, repo):
    hold = p.home / "hold"
    setup(p, repo, verify=[{"name": "单测", "cmd": ["sh", "-c", f"while [ -e {hold} ]; do sleep 0.05; done"]}])
    t = add(p, None, "a.txt")
    p.do("dispatch", task=t, tool="Codex", family="gpt")
    write(p, t, {"a.txt": "1\n"})
    trial = ended(p, p.do("test", task=t, trial=True)["run"])
    assert trial["status"] == "通过" and trial["trial"] is True
    p.do("submit", task=t, summary="s", tokens=1)
    p.do("review", task=t, verdict="pass", exempt="单行")
    assert "不能作为证据" in p.no("accept", task=t, item=1, run=trial["run"])
    ended(p, p.do("test", task=t, trial=True, rerun=True)["run"])  # 审查通过之后的试跑也不算
    assert "没有通过的验证流水线" in p.no("close", task=t, risk_left="无")

    first = formal(p, t)["run"]
    p.do("accept", task=t, item=1, run=first)
    p.tests("demo-app", "unit/test_x.py", "def test_changed():\n    pass\n")
    assert "测试代码又改了" in p.no("test", task=t)
    assert "不能作为证据" in p.no("accept", task=t, item=1, run=first)
    assert "不是当前提交和测试代码" in p.no("close", task=t, risk_left="无")
    p.do("review", task=t, verdict="pass", exempt="单行")
    again = formal(p, t)["run"]
    assert again != first

    delivery, old = p.sql("select delivery, verified from task where id=?", t)[0]
    commit = git(work(p, t), "rev-parse", "HEAD")
    write(p, t, {"a.txt": "2\n"})
    hold.touch()
    slow = p.do("test", task=t, rerun=True)["run"]
    p.until(lambda: p.sql("select state from step where run=? and name='单测'", int(slow[4:])) == [("running",)])
    p.sql("update task set verified=null where id=?", t)
    p.sql("update task set delivery=? where id=?", delivery.replace(commit, git(work(p, t), "rev-parse", "HEAD")), t)
    hold.unlink()
    assert ended(p, slow)["status"] == "通过" and "没有通过的验证流水线" in p.no("close", task=t, risk_left="无")  # 旧提交这时才跑完，不能证明新提交
    p.sql("update task set verified=? where id=?", old, t)
    assert "又有新提交" in p.no("test", task=t)
    assert "不能作为证据" in p.no("accept", task=t, item=1, run=again)
    assert "不是当前提交和测试代码" in p.no("close", task=t, risk_left="无")
    p.sql("update task set delivery=? where id=?", delivery, t)
    p.do("accept", task=t, item=1, run=again)

    p.config("demo-app", verify=[{"name": "换了", "cmd": ["true"]}])
    assert "确认后改过" in p.no("test", task=t)
    p.do("trust", project="demo-app", reason="可以")
    fresh = formal(p, t)["run"]  # 换了验证步骤，不能沿用任何一次旧结果
    assert int(fresh[4:]) == p.sql("select max(n) from run")[0][0] and fresh != slow
    assert p.sql("select name from step where run=? and state='pass' and name in ('单测', '换了')", int(fresh[4:])) == [("换了",)]


def test_missing_skipped_failed_or_timed_out_tests_never_pass(p, repo):
    setup(p, repo, verify=[{"name": "单元测试", "use": "pytest", "path": "unit"}])
    t = add(p, None, RISKY)
    deliver(p, t, {RISKY: "def add(a, b):\n    return a + b\n"})

    def result(body, **config):
        p.tests("demo-app", "unit/test_x.py", body)
        if config:
            p.config("demo-app", **config)
            p.do("trust", project="demo-app", reason="可以")
        p.do("review", task=t, verdict="pass", exempt="单行")
        r = formal(p, t)
        if r["status"] != "通过":
            assert "不能作为证据" in p.no("accept", task=t, item=1, run=r["run"])
        return r["status"], r.get("failures", [{}])[0].get("message", "")
    status, why = result("x = 1\n")
    assert status == "失败" and "没有产生测试结果" in why
    status, why = result("import pytest\n@pytest.mark.skip\ndef test_x():\n    pass\n")
    assert status == "失败" and "跳过" in why
    assert result("def test_x():\n    assert 1 == 2\n")[0] == "失败"
    assert result(GOOD)[0] == "通过"
    status, why = result(GOOD, verify=[{"name": "卡住", "cmd": ["sleep", "60"], "timeout_s": 1}])
    assert status == "失败" and "超时" in why


def test_review_is_independent_and_rework_clears_old_evidence(p, repo):
    setup(p, repo)
    t = add(p, None, "a.txt", "medium")
    deliver(p, t, {"a.txt": "1\n"})
    for how in ({"tool": "Claude", "no_tokens": "x"}, {"exempt": "小改"}):  # 主会话不能自己给中风险任务登记审查
        p.no("review", task=t, verdict="pass", **how)
    p.do("review", reviewer(p, t), task=t, verdict="pass")
    p.do("accept", task=t, item=1, run=formal(p, t)["run"])
    p.do("review", reviewer(p, t), task=t, verdict="changes", finding=["写死了"])
    row = next(x for x in p.state()["tasks"] if x["id"] == t)
    assert row["status"] == "ready" and row["criteria"] == [{"text": row["criteria"][0]["text"], "state": "pending"}]  # 旧的验收凭据也要清掉
    assert p.sql("select test_review, verified from task where id=?", t) in ([(None, None)], [("null", "null")])
    deliver(p, t, {"a.txt": "2\n"})
    assert "写死了" in p.no("review", reviewer(p, t), task=t, verdict="pass")  # 上次的问题没处理不能通过

    high = add(p, None, "b.txt", "high")
    deliver(p, high, {"b.txt": "1\n"})
    assert "不同模型家族" in p.no("dispatch_review", task=high, tool="Codex", family="gpt")
    d = reviewer(p, high)
    p.sql("update dispatch set family='gpt' where n=?", int(d[2:]))
    assert "不同模型家族" in p.no("review", d, task=high, verdict="pass")
    p.sql("update dispatch set family='claude' where n=?", int(d[2:]))
    p.do("review", d, task=high, verdict="pass")
    p.do("accept", task=high, item=1, run=formal(p, high)["run"])
    p.sql("update dispatch set family='gpt' where n=?", int(d[2:]))
    assert p.no("close", task=high, risk_left="无").split("；")[1:] == ["高风险任务缺少不同模型家族的审查"]


def test_typed_criteria_need_attachments_from_the_delivered_commit(p, repo):
    setup(p, repo)
    out = p.home / "made"
    out.mkdir()
    image = b"\x89PNG\r\n\x1a\n" + bytes(range(256))
    (out / "页面.png").write_bytes(image)
    (out / "返回.md").write_text("GET /total 200\nAuthorization: Bearer should-not-leak-1234\n{\"total\": 3}\n")
    (out / "对账.sql").write_text("select sum(x) from t; -- 3\n")
    (out / "空.png").touch()
    (out / "录像.webm").write_bytes(b"\x1aE\xdf\xa3" + bytes(64))
    png, api, sql = (str(out / x) for x in ("页面.png", "返回.md", "对账.sql"))
    hint = lambda *accept: p.ap("add", "demo-app", f"提示 {accept}", "--goal", "g", "--non-goals", "n", "--scope", "web/src/x.css", "--standalone", *accept).get("proofHint", "")  # noqa: E731
    assert "[界面]" in hint("--accept", "好看") and not hint("--accept", "[界面] 好看")

    t = p.do("task_add", project="demo-app", title="合计", goal="g", non_goals="n", scope=["a.txt"], risk="medium", standalone=True,
             accept=["能跑", "[界面] 首页显示合计", "【接口] 查询返回合计"])["task"]
    row = lambda: next(x for x in p.state()["tasks"] if x["id"] == t)  # noqa: E731
    text = lambda d: (p.home / "data/workers" / d / "brief.md").read_text()  # noqa: E731

    def build(body=None):
        d = p.do("dispatch", task=t, tool="Codex", model="gpt-6.3-astra", family="gpt")["dispatch"]
        p.do("prepare_worker", dispatch=d)
        if body:
            write(p, t, {"a.txt": body})
        return d

    # 缺哪条说哪条，文件不对也不收，拒绝后没有留下交付
    d = build("1\n")
    assert "--proof" in text(d)
    why = p.no("submit", d, task=t, summary="s")
    assert "首页显示合计" in why and "查询返回合计" in why and "能跑" not in why
    good = [f"2={png}", f"3={api}"]
    for bad in ([good[0]], [f"2={api}", good[1]], [good[0], f"3={png}"], [f"2={out / '空.png'}", good[1]], [f"2={out / '没有.png'}", good[1]], [f"2={out / '录像.webm'}", good[1]],
                [*good, f"1={api}"], [*good, f"9={png}"], [*good, png]):
        p.no("submit", d, task=t, summary="s", proofs=bad)
    assert row()["status"] == "running" and not row().get("delivery")
    assert not [x for x in (p.home / "data/proofs").rglob("*") if x.is_file()]

    # 存的是副本，文本里的密钥已遮盖，审查者能从任务书里打开
    p.worker(d, "submit", t, "--summary", "s", "--proof", good[0], "--proof", good[1])
    keep = [(x["item"], x["kind"], x["path"]) for x in p.do("show", task=t)["proofs"]]
    assert [x[:2] for x in keep] == [(2, "界面"), (3, "接口")]
    (out / "页面.png").rename(out / "新.png")
    r = reviewer(p, t)
    assert all(path in text(r) for *_, path in keep)
    assert open(keep[0][2], "rb").read() == image
    assert "should-not-leak" not in open(keep[1][2]).read() and '"total": 3' in open(keep[1][2]).read()

    # 改了代码，旧附件作废。主会话可以先交付，但缺附件不能通过审查
    p.do("review", r, task=t, verdict="changes", finding=["合计错了"])
    d, good = build("2\n"), [f"2={out / '新.png'}", f"3={api}"]
    assert "首页显示合计" in p.no("submit", d, task=t, summary="s")
    assert len(p.do("submit", task=t, summary="s", tokens=1, proofs=good[1:])["proofMissing"]) == 1
    assert "首页显示合计" in p.no("review", reviewer(p, t), task=t, verdict="pass", resolved=[1])

    # 提交没变，只补缺的那份。审查后新增带类型的标准，也要补齐
    p.do("send_back", task=t, reason="补截图")
    p.do("submit", build(), task=t, summary="s", proofs=good[:1])
    assert [x["item"] for x in p.do("show", task=t)["proofs"]] == [2, 3]
    p.do("review", reviewer(p, t), task=t, verdict="pass", resolved=[1])
    p.do("task_amend", task=t, reason="要对账", accept=["[数据] 合计对得上", *(c["text"] for c in row()["criteria"])])
    assert "合计对得上" in p.no("review", reviewer(p, t), task=t, verdict="pass")
    p.do("send_back", task=t, reason="补对账")
    p.do("submit", build(), task=t, summary="s", proofs=[f"1={sql}"])
    assert [(x["item"], x["kind"]) for x in p.do("show", task=t)["proofs"]] == [(1, "数据"), (3, "界面"), (4, "接口")]  # 跟着标准走，不跟序号走
    p.do("review", reviewer(p, t), task=t, verdict="pass")

    # 附件文件丢了不能关闭，找回来才行
    run = formal(p, t)["run"]
    for i in range(1, 5):
        p.do("accept", task=t, item=i, run=run)
    shot = Path(p.do("show", task=t)["proofs"][1]["path"])
    shot.rename(out / "丢失")
    assert "首页显示合计" in p.no("close", task=t, risk_left="无")
    (out / "丢失").rename(shot)
    p.do("close", task=t, risk_left="无")
    line = next(x for x in p.do("report", project="demo-app", since="0", full=False)["text"].splitlines() if "附件" in x)
    assert t in line and all(x in line for x in ("界面 1", "接口 1", "数据 1"))

    # 两条标准文字相同也要各交各的
    t = p.do("task_add", project="demo-app", title="两条", goal="g", non_goals="n", scope=["b.txt"], standalone=True, accept=["[数据] 对得上"] * 2)["task"]
    p.do("dispatch", task=t, tool="Codex", family="gpt")
    write(p, t, {"b.txt": "1\n"})
    assert ["第 2 条" in x for x in p.do("submit", task=t, summary="s", tokens=1, proofs=[f"1={sql}"])["proofMissing"]] == [True]
    p.do("send_back", task=t, reason="补第二份")
    p.do("dispatch", task=t, tool="Codex", family="gpt")
    assert "proofMissing" not in p.do("submit", task=t, summary="s", tokens=1, proofs=[f"2={api}"])
    assert [(x["item"], x["name"]) for x in p.do("show", task=t)["proofs"]] == [(1, "对账.sql"), (2, "返回.md")]


def test_reduced_checks_never_stand_in_for_the_full_suite(p, repo):
    fast, full = {"name": "快", "cmd": ["true"]}, {"name": "全量", "cmd": ["true"]}
    live = setup(p, repo, prod={"after": "stage"}, extra={"stage": {}}, verify=[fast, full], verify_profiles={
        "docs": {"match": ["docs/**"], "steps": ["快"]}, "quick": {"match": ["**"], "steps": ["快"], "trial_only": True}, "full": {"match": ["**"], "steps": ["快", "全量"]}})

    def names(run):
        return [x[0] for x in p.sql("select name from step where run=? and name in ('快', '全量') order by i", int(run[4:]))]

    def ready(scope, risk="low"):
        t = add(p, None, scope, risk)
        deliver(p, t, {scope: "1\n"})
        assert names(p.do("test", task=t, trial=True, profile="quick")["run"]) == ["快"] if risk != "high" else True
        p.do("review", *([] if risk == "low" else [reviewer(p, t)]), task=t, verdict="pass", **({"exempt": "x"} if risk == "low" else {}))
        return t
    code, docs, high = ready("a.txt"), ready("docs/a.md"), ready("docs/b.md", "high")
    p.no("test", task=code, profile="quick")
    p.no("test", task=code, profile="docs")
    p.no("test", task=high, profile="docs")
    assert names(formal(p, code)["run"]) == names(formal(p, high)["run"]) == ["快", "全量"]
    assert names(formal(p, docs)["run"]) == ["快"]

    # 测试环境只需要精简检查时，生产离现网更远，不能拿它当全套；同一份全套结果才可以复用
    def commit(name):
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text("1\n")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", name)

    def stage():
        r = p.do("release", project="demo-app", env="stage")
        assert settled(p, r) == "已上线" and live("stage")
        return names(r["run"])
    commit("z.txt")
    assert stage() == ["快", "全量"]
    commit("docs/c.md")
    assert stage() == ["快"]
    r = p.do("release", project="demo-app", env="prod")
    assert not r["tests_reused"] and names(r["run"]) == ["快", "全量"] and settled(p, r) == "待批准"
    p.do("release_cancel", release=r["release"])
    r2 = p.do("release", project="demo-app", env="prod")
    assert r2["tests_reused"] == r["run"]

    def again(change=lambda: None):
        """取消上一次，改好后重新准备。返回是否复用了旧结果。"""
        nonlocal r2
        assert settled(p, r2) == "待批准"
        p.do("release_cancel", release=r2["release"])
        change()
        r2 = p.do("release", project="demo-app", env="prod")
        return bool(r2["tests_reused"])

    def same_name():
        p.config("demo-app", verify=[fast, {"name": "全量", "cmd": ["sh", "-c", "true"]}])
        p.do("trust", project="demo-app", reason="可以")
    assert again(lambda: p.tests("demo-app", "unit/test_x.py", "def test_changed():\n    pass\n")) is False  # 测试代码变了要重跑
    assert again() is True
    assert again(same_name) is False  # 步骤同名但命令变了，也要重跑


def test_overlapping_scopes_never_run_together_and_agree_with_git(p, repo, tmp_path):
    setup(p, repo)
    a, b, c = add(p, None, "src/**"), add(p, None, "src/x.py"), add(p, None, "docs/**")
    held = lambda: f"修改范围与 {a} 重叠" in p.no("dispatch", task=b, tool="Codex")  # noqa: E731
    deliver(p, a, {"src/new.py": "1\n"}, before=held)
    assert held()  # 待审查、待验收时仍然占着范围
    p.do("review", task=a, verdict="pass", exempt="单行")
    assert held()
    p.do("dispatch", task=c, tool="Codex")
    assert "重叠" in p.no("task_amend", task=c, reason="x", scope=["src/*.py"])

    # 以 Git 自己的匹配结果为准：两种写法命中同一个文件时，必须判为重叠
    tree = tmp_path / "tree"
    names = ["src/a.py", "src/b.py", "src/ab.py", "src/sub/a.py", "src/authx/a.py", "src/auth/login.py", "docs/a.md", "a.py", "a/x/b.py", "a/b.py", "ax/b.py", "src/中.py", "src/a*b.py", "Src/a.py2"]
    tree.mkdir()
    git(tree, "init", "-q")
    for x in names:
        (tree / x).parent.mkdir(parents=True, exist_ok=True)
        (tree / x).write_text("x")
    git(tree, "add", ".")
    globs = ["src/**", "src/*.py", "src/auth**", "src/**/a.py", "**/a.py", "a/**/b.py", "a**/*.py", "src/[ab].py", "src/[!a].py", "src/???.py", "src/a\\*b.py", "docs", "docs/", "*.py", "src/a.py", "**"]
    hit = {x: set(git(tree, "-c", "core.quotePath=off", "ls-files", "--", f":(glob){x}").splitlines()) for x in globs}
    assert all(hit.values())
    for x, y in itertools.product(globs, repeat=2):
        if hit[x] & hit[y]:
            assert scopes_overlap([x], [y]), (x, y)
    for x, y in (("src/**", "docs/**"), ("src/*.py", "src/sub/a.py"), ("src/[ab].py", "src/[cd].py"), ("src/**", "src2/**")):
        assert not scopes_overlap([x], [y]), (x, y)


def test_out_of_scope_changes_and_reviewer_edits_are_refused(p, repo):
    setup(p, repo)
    t = add(p, None, RISKY, "medium")
    p.do("dispatch", task=t, tool="Codex", family="gpt")
    wt = work(p, t)
    (wt / RISKY).write_text("def add(a, b):\n    return a + b\n")
    assert "没提交的改动" in p.no("submit", task=t, summary="s", tokens=1)
    write(p, t, {"deploy/run.sh": "echo 2\n"})
    assert "改动超出范围：deploy/run.sh" in p.no("submit", task=t, summary="s", tokens=1)
    git(wt, "checkout", "-q", "HEAD~1", "--", "deploy/run.sh")
    git(wt, "commit", "-qm", "还原")

    # 执行中并入主线：别人合入的文件不算越界，自己的照样算
    (repo / "other.txt").write_text("别人的\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "别人的")
    git(wt, "fetch", "-q", str(repo), "main")  # 不更新 origin/main，平台要自己取最新主线
    git(wt, "merge", "-q", "--no-edit", "FETCH_HEAD")
    (wt / git(wt, "rev-parse", "--git-common-dir") / "refs/remotes/origin/main.lock").touch()  # 别的任务正在更新 origin/main，不能妨碍交付
    write(p, t, {"deploy/run.sh": "echo 3\n"})
    told = p.no("submit", task=t, summary="s", tokens=1)
    assert "改动超出范围：deploy/run.sh" in told and "other.txt" not in told
    git(wt, "checkout", "-q", "HEAD~1", "--", "deploy/run.sh")
    git(wt, "commit", "-qm", "还原")
    p.do("submit", task=t, summary="s", tokens=1)

    d = reviewer(p, t)
    (wt / RISKY).write_text("x = 1\n")
    assert "审查期间文件被改动" in p.no("review", d, task=t, verdict="pass")
    git(wt, "checkout", "-q", RISKY)
    p.tests("demo-app", "unit/test_x.py", "def test_ok():\n    assert True\n")
    assert "审查期间文件被改动" in p.no("review", d, task=t, verdict="pass")
    p.tests("demo-app", "unit/test_x.py", "def test_ok():\n    pass\n")
    p.do("review", d, task=t, verdict="pass")
