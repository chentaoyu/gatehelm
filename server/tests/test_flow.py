"""端到端测试：启动真实服务进程，用临时 Git 仓库和命令行走完整流程。"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
from conftest import GOOD, fix, git, start


def test_full_flow(p, repo):
    before = git(repo, "status", "--porcelain", "--branch"), git(repo, "rev-parse", "HEAD"), git(repo, "branch", "-a"), git(repo, "worktree", "list")
    t = start(p, repo)
    assert p.ap("next")["next"][0]["do"] == f"ap dispatch {t}"
    wt = fix(p, t)
    assert p.ap("dispatch", t, "--agent", "codex", "--manual")["existing"] is True
    assert "正式运行" in p.ap("test", t, code=2)["error"]
    p.ap("submit", t, "--summary", "改为加法", "--no-tokens", "测试")
    p.ap("review", t, "--verdict", "pass", "--tool", "Claude", "--no-tokens", "测试")
    r = p.ap("test", t, "--wait")
    assert r["status"] == "通过" and r["tests"] == {"total": 1, "passed": 1, "failed": 0, "skipped": 0}
    assert p.ap("test", t, "--wait") == {**r, "reused": True}
    assert "验收未通过" in p.ap("close", t, "--risk-left", "无", code=2)["missing"][0]
    p.ap("accept", t, 1, "--run", r["run"])
    assert p.ap("close", t, "--risk-left", "无")["status"] == "已完成"
    p.ap("archive", t)
    assert not wt.exists()
    after = git(repo, "status", "--porcelain", "--branch"), git(repo, "rev-parse", "HEAD"), git(repo, "branch", "-a"), git(repo, "worktree", "list")
    assert before == after


def test_test_change_invalidates_review(p, repo):
    t = start(p, repo)
    fix(p, t)
    p.ap("submit", t, "--summary", "x", "--no-tokens", "x")
    p.ap("review", t, "--verdict", "pass", "--exempt", "单行修正")
    p.tests("demo-app", "unit/test_calc.py", "def test_x():\n    assert True\n")
    assert "重新查验" in p.ap("test", t, code=2)["missing"][0]
    p.tests("demo-app", "unit/test_calc.py", GOOD)
    assert p.ap("test", t, "--wait")["status"] == "通过"


def test_trial_never_counts(p, repo):
    t = start(p, repo)
    fix(p, t)
    trial = p.ap("test", t, "--trial", "--wait")
    assert trial["status"] == "通过" and trial["trial"] is True
    p.ap("submit", t, "--summary", "x", "--no-tokens", "x")
    p.ap("review", t, "--verdict", "pass", "--exempt", "单行修正")
    assert "不能作为证据" in p.ap("accept", t, 1, "--run", trial["run"], code=2)["error"]
    assert any("没有通过的验证流水线" in m for m in p.ap("close", t, "--risk-left", "无", code=2)["missing"])


def test_failure_receipt_is_small_and_logs_stay(p, repo):
    t = start(p, repo)
    p.tests("demo-app", "unit/test_many.py", "import pytest, os\n@pytest.mark.parametrize('i', range(300))\ndef test_big(i):\n"
            "    print('password=hunter2hunter2', os.environ.get('FAKE_API_TOKEN'))\n    assert False, 'data:image/png;base64,' + 'A' * 4000\n")
    fix(p, t)
    r = p.ap("test", t, "--trial", "--wait", code=1)
    size = len(json.dumps(r, ensure_ascii=False, separators=(",", ":")).encode())
    assert size <= 1024 and r["tests"]["failed"] == 300 and len(r["failures"]) + r["more_failures"] == 300
    assert "AAAA" not in json.dumps(r)
    run = p.state()["runs"][0]
    logs = httpx.get(p.url + next(a["url"] for a in run["artifacts"] if a["name"] == "单元测试日志"), trust_env=False)
    assert len(logs.content) > 100_000 and "hunter2" not in logs.text and "should-not-leak" not in logs.text
    assert "sandbox" in logs.headers["content-security-policy"]
    e = p.ap("excerpt", next(a["id"] for a in run["artifacts"] if a["name"] == "单元测试日志"), "--grep", "assert False")
    assert e["text"] and len(json.dumps(e, ensure_ascii=False).encode()) <= 2300


def test_no_tests_or_all_skipped_is_failure(p, repo):
    t = start(p, repo)
    p.tests("demo-app", "unit/test_calc.py", "import pytest\n@pytest.mark.skip\ndef test_x():\n    pass\n")
    fix(p, t)
    assert "跳过" in p.ap("test", t, "--trial", "--wait", code=1)["failures"][0]["message"]
    p.tests("demo-app", "unit/test_calc.py", "x = 1\n")
    assert "没有产生测试结果" in p.ap("test", t, "--trial", "--wait", code=1)["failures"][0]["message"]


def test_scope_risk_and_dirty_checks(p, repo):
    t = start(p, repo)
    wt = fix(p, t)
    (wt / "deploy/run.sh").write_text("echo 2\n")
    assert "没提交" in p.ap("submit", t, "--summary", "x", "--no-tokens", "x", code=2)["missing"][0]
    git(wt, "commit", "-qam", "deploy")
    assert "deploy/run.sh" in p.ap("submit", t, "--summary", "x", "--no-tokens", "x", code=2)["missing"][0]
    t2 = p.ap("add", "demo-app", "改部署", "--goal", "g", "--non-goals", "n", "--scope", "deploy/**", "--accept", "a", "--risk", "low", "--standalone")["task"]
    wt2 = Path(p.ap("dispatch", t2, "--agent", "codex", "--manual")["path"])
    (wt2 / "deploy/run.sh").write_text("echo 3\n")
    git(wt2, "commit", "-qam", "deploy")
    assert p.ap("submit", t2, "--summary", "x", "--no-tokens", "x")["risk"] == "high"
    assert "不同模型家族" in p.launch(t2, "--review", agent="codex", code=2)["error"]
    p.review(t2, "--verdict", "pass")


def test_user_only_actions_and_origin(p, repo):
    p.ap("import", repo)
    p.tests("demo-app", "unit/test_calc.py", GOOD)
    assert "用户确认" in p.ap("trust", "demo-app", code=2)["error"]
    bad = httpx.post(p.url + "/api/do/trust", json={"project": "demo-app"}, headers={"X-AP-Web": "1", "Origin": "http://evil.example"}, trust_env=False)
    assert bad.status_code == 401
    assert httpx.get(p.url + "/api/state", headers={"Host": "evil.example"}, trust_env=False).status_code == 403
    t = p.ap("add", "demo-app", "x", "--goal", "g", "--non-goals", "n", "--scope", "calc.py", "--accept", "a", "--risk", "medium", "--standalone")["task"]
    assert "没有确认信任" in p.ap("dispatch", t, "--agent", "codex", "--manual", code=2)["missing"][0]
    seen = p.state()["projects"][0]["configHash"]
    p.config("demo-app", name="看过之后被改")
    assert p.web("trust", project="demo-app", seen=seen).status_code == 409
    assert p.web("trust", project="demo-app", seen=p.state()["projects"][0]["configHash"]).status_code == 200
    p.config("demo-app", verify=[{"name": "别的", "cmd": ["true"], "report": "x.xml"}])
    assert "确认后改过" in p.ap("dispatch", t, "--agent", "codex", "--manual", code=2)["missing"][0]
    q = p.ap("ask", t, "用哪种？", "--option", "A", "--option", "B")["question"]
    assert p.web("answer", question=q, answer="A").status_code == 200
    events = [(e["source"], e["text"]) for e in p.state()["events"]]
    assert ("user", "用哪种？ → A") in events


def test_medium_risk_close_needs_user(p, repo):
    t = start(p, repo, risk="medium")
    fix(p, t)
    p.ap("submit", t, "--summary", "x", "--no-tokens", "x")
    assert "平台派出" in p.ap("review", t, "--verdict", "pass", "--tool", "Claude", "--no-tokens", "x", code=2)["error"]
    p.review(t, "--verdict", "pass")
    r = p.ap("test", t, "--wait")
    p.ap("accept", t, 1, "--run", r["run"])
    assert p.ap("close", t, "--risk-left", "无", code=2)["missing"] == ["中、高风险任务由用户在看板上关闭"]
    assert p.web("close", task=t, risk_left="无").json()["status"] == "已完成"


def test_rework_resets_evidence(p, repo):
    t = start(p, repo)
    wt = fix(p, t, "def add(a, b):\n    return 3\n")
    p.ap("submit", t, "--summary", "x", "--no-tokens", "x")
    p.ap("review", t, "--verdict", "changes", "--tool", "Claude", "--finding", "写死了返回值", "--no-tokens", "x")
    p.ap("dispatch", t, "--agent", "codex", "--manual")
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    git(wt, "commit", "-qam", "again")
    p.ap("submit", t, "--summary", "x", "--no-tokens", "x")
    assert p.ap("review", t, "--verdict", "pass", "--tool", "Claude", "--no-tokens", "x", code=2)["missing"] == ["写死了返回值"]
    p.ap("review", t, "--verdict", "pass", "--tool", "Claude", "--resolved", 1, "--no-tokens", "x")
    assert [d.get("outcome") for d in p.state()["tasks"][0]["dispatches"]] == ["需返修", "已核收", "通过", "已核收"]


def test_kill_resumes_without_repeating_finished_steps(p, repo, tmp_path):
    t = start(p, repo)
    marks = tmp_path / "marks"
    p.config("demo-app", verify=[
        {"name": "先完成", "cmd": ["sh", "-c", f"echo first >> {marks}"]},
        {"name": "慢步骤", "cmd": ["sh", "-c", f"echo slow >> {marks}; sleep 4; echo end >> {marks}"]},
        {"name": "单元测试", "use": "pytest", "path": "unit"}])
    p.ap("trust", "demo-app", "--quote", "可以")
    fix(p, t)
    r = p.ap("test", t, "--trial")
    for _ in range(100):
        if marks.exists() and "slow" in marks.read_text():
            break
        time.sleep(0.1)
    p.kill()
    p.ap("up")
    done = p.ap("run", r["run"], "--wait")
    assert done["status"] == "通过"
    time.sleep(4)  # 等到残留进程本应写完的时间，确认它已被结束
    assert marks.read_text().split() == ["first", "slow", "slow", "end"]
    assert any("从中断的步骤继续：慢步骤" in e["text"] for e in p.state()["events"])


def test_kill_stops_unrepeatable_step(p, repo, tmp_path):
    t = start(p, repo)
    marks = tmp_path / "marks"
    p.config("demo-app", verify=[{"name": "只能一次", "cmd": ["sh", "-c", f"echo once >> {marks}; sleep 3"], "repeatable": False},
                                 {"name": "单元测试", "use": "pytest", "path": "unit"}])
    p.ap("trust", "demo-app", "--quote", "可以")
    fix(p, t)
    r = p.ap("test", t, "--trial")
    while not marks.exists():
        time.sleep(0.1)
    p.kill()
    p.ap("up")
    done = p.ap("run", r["run"], "--wait", code=0)
    assert done["status"] == "失败" and "不能重复执行" in done["failures"][0]["message"]
    assert marks.read_text().split() == ["once"]


def test_timeout(p, repo):
    t = start(p, repo)
    p.config("demo-app", verify=[{"name": "卡住", "cmd": ["sleep", "60"], "timeout_s": 1}, {"name": "单元测试", "use": "pytest", "path": "unit"}])
    p.ap("trust", "demo-app", "--quote", "可以")
    fix(p, t)
    r = p.ap("test", t, "--trial", "--wait", code=1)
    assert "超时" in r["failures"][0]["message"] and r["tests"]["passed"] == 1


def test_chinese_actor_and_short_errors(p, repo):
    p.env["AP_ACTOR"] = "主会话 甲"
    p.ap("import", repo)
    assert p.state()["events"][0]["actor"] == "主会话 甲"
    (p.home / "data/token").write_bytes(b"\xff\xfe")
    r = subprocess.run([sys.executable, "-m", "ap", "next"], capture_output=True, text=True, env=p.env)
    assert r.returncode == 1 and len(r.stdout) < 400 and r.stderr == ""
    assert "Traceback" in (p.home / "data/cli-errors.log").read_text()


def test_worker_token_scope_and_expiry(p, repo):
    t = start(p, repo)
    other = p.ap("add", "demo-app", "另一个", "--goal", "g", "--non-goals", "n", "--scope", "b.py", "--accept", "a", "--risk", "low", "--standalone")["task"]
    d = p.launch(t, agent="codex")["dispatch"]
    home = p.home / "data/workers" / d
    token = (home / "token").read_text()
    assert token not in (home / "brief.md").read_text() + (p.home / "orca.log").read_text()
    assert (home / "token").stat().st_mode & 0o77 == 0
    p.worker(d, "note", t, "正在修改")
    assert "只能操作自己的任务" in p.worker(d, "show", other, code=2)["error"]
    for cmd in (["close", t], ["dispatch", other, "--agent", "codex", "--manual"], ["review", t, "--verdict", "pass"], ["trust", "demo-app", "--quote", "x"]):
        assert "不能执行" in p.worker(d, *cmd, code=2)["error"]
    assert "主会话启动" in p.worker(d, "test", t, code=2)["error"]
    wt = p.home / "data/worktrees" / t
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    git(wt, "commit", "-qam", "fix")
    assert p.worker(d, "test", t, "--trial", "--wait")["status"] == "通过"
    p.worker(d, "submit", t, "--summary", "改好了")
    assert "失效" in p.worker(d, "note", t, "还想继续", code=2)["error"]
    assert ("observed", "D-1 已启动，执行器编号 orca-1") in [(e["source"], e["text"]) for e in p.state()["events"]]


def test_reviewer_cannot_edit(p, repo):
    t = start(p, repo, risk="medium")
    wt = fix(p, t)
    p.ap("submit", t, "--summary", "x", "--no-tokens", "x")
    d = p.launch(t, "--review")["dispatch"]
    assert p.launch(t, "--review")["existing"] is True
    (wt / "calc.py").write_text("x = 1\n")
    assert "被改动" in p.worker(d, "review", t, "--verdict", "pass", code=2)["error"]
    git(wt, "checkout", "calc.py")
    p.tests("demo-app", "unit/test_calc.py", GOOD + "# 改\n")
    assert "被改动" in p.worker(d, "review", t, "--verdict", "pass", code=2)["error"]
    p.tests("demo-app", "unit/test_calc.py", GOOD)
    assert p.worker(d, "review", t, "--verdict", "pass")["status"] == "待验收"
    assert p.state()["tasks"][0]["dispatches"][1]["family"] == "gemini"


def test_launch_failure_and_unknown(p, repo):
    t = start(p, repo)
    r = p.launch(t, code=1, fail='{"ok":false,"error":{"message":"agent missing","failedStage":"agent_readiness"}}')
    assert "agent missing" in r["detail"] and p.ap("show", t)["status"] == "就绪"
    r = p.launch(t, fail='{"ok":false,"result":{"dispatchId":"orca-2","state":"outcome_unknown"}}')
    assert "不明" in r["state"] and p.ap("show", t)["status"] == "执行中"
    assert p.launch(t)["existing"] is True  # 结果不明时不会再启动第二个
    assert p.ap("worker", r["dispatch"], "--ended", "已确认停止")["status"] == "就绪"


def test_quota_blocks_before_anything_changes(p, repo):
    t = start(p, repo)
    p.quota(codex=97, gemini=100, other=88)
    r = p.launch(t, agent="codex", code=2)
    assert "97%" in r["error"] and r["available"] == ["claude 已用 10%", "antigravity:claude/gpt 已用 88%"]
    assert "100%" in p.launch(t, "--model", "gemini-4-carbon", code=2)["error"]
    p.env["FAKE_QUOTA"] = '{"ok":false,"error":{"message":"x"}}'
    assert "查不到" in p.launch(t, agent="claude", code=2)["error"]
    assert p.ap("show", t)["status"] == "就绪" and p.state()["tasks"][0]["dispatches"] == []
    p.quota(gemini=100, other=88)
    assert p.launch(t, "--model", "claude-sonnet-5-5")["orca"] == "orca-1"
    p.ap("worker", "D-1", "--ended", "x")
    p.launch(t, "--model", "gemini-4-carbon", "--skip-quota", "可以用")
    assert any("转述用户同意（“可以用”）" in e["text"] for e in p.state()["events"])


def test_config_change_shows_diff_and_needs_trust(p, repo):
    start(p, repo)
    assert "configDiff" not in p.state()["projects"][0]
    p.config("demo-app", verify=[{"name": "单元测试", "use": "pytest", "path": "unit", "requirements": "r.txt"}])
    x = p.state()["projects"][0]
    assert "重新确认" in p.ap("next")["next"][0]["wait_user"]
    assert x["trusted"] is False and "+  requirements: r.txt" in x["configDiff"] and "r.txt" in x["testCommand"]


def d_of(p, n):
    return next(d for t in p.state()["tasks"] for d in t["dispatches"] if d["id"] == n)


def test_usage_from_each_tool(p, repo):
    """三种会话格式：累计值取最后一次、重复行只算一次、半行跳过、别的会话不算。"""
    p.show(liveness="live", state="running")
    t = start(p, repo)
    r = p.launch(t, agent="codex")
    wt = str(p.home / "data/worktrees" / t)
    day = time.strftime(".codex/sessions/%Y/%m/%d/rollout-")
    count = lambda i, c, o: {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {  # noqa: E731
        "input_tokens": i, "cached_input_tokens": c, "output_tokens": o, "total_tokens": i + o}}}}
    meta = lambda cwd: {"type": "session_meta", "payload": {"cwd": cwd}}  # noqa: E731
    task = {"type": "response_item", "payload": {"text": "Dispatch orca-1"}}
    p.session(day + "a.jsonl", meta(wt), task, {"type": "turn_context", "payload": {"model": "gpt-x"}}, count(100, 60, 5), count(300, 200, 9), count(300, 200, 9), broken=True)
    p.session(day + "b.jsonl", meta("/other"), task, count(9000, 0, 0))
    p.session(day + "c.jsonl", meta(wt), {"text": "Dispatch orca-9"}, count(9000, 0, 0))
    d = p.ap("worker", r["dispatch"])
    assert d["tokens"] == 309 and d["usage"] == {"input": 100, "cached": 200, "output": 9, "calls": 2, "models": ["gpt-x"]}
    # 交付时没有上报用量，也不会覆盖实测值
    wt_path = Path(wt)
    (wt_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    git(wt_path, "commit", "-qam", "fix")
    p.worker(r["dispatch"], "submit", t, "--summary", "x", "--tokens", 1)
    assert d_of(p, r["dispatch"])["tokens"] == 309

    v = p.launch(t, "--review", agent="claude")
    reply = lambda i, out: {"type": "assistant", "cwd": wt, "message": {"id": i, "model": "claude-x", "usage": {  # noqa: E731
        "input_tokens": 1, "cache_creation_input_tokens": 10, "cache_read_input_tokens": 100, "output_tokens": out}}}
    slug = f".claude/projects/-x-worktrees-{t}/"
    p.session(slug + "s.jsonl", {"type": "user", "cwd": wt, "message": {"content": "Dispatch orca-1"}}, reply("m1", 2), reply("m1", 7), reply("m2", 3))
    p.session(slug + "s/subagents/agent-1.jsonl", reply("m3", 4))
    d = p.ap("worker", v["dispatch"])
    assert d["tokens"] == 3 * 111 + 14 and d["usage"]["calls"] == 3
    p.worker(v["dispatch"], "review", t, "--verdict", "pass", "--note", "看过")

    w = p.launch(t, "--review", agent="antigravity")
    call_ = lambda i: {"type": "PLANNER_RESPONSE", "response_id": i, "model": "gem", "input_tokens": 5, "cache_read_tokens": 50, "output_tokens": 1}  # noqa: E731
    p.session("Library/Application Support/orca/agy-sessions/h/brain/c/.system_generated/logs/transcript_full.jsonl",
              {"type": "USER_INPUT", "content": "Dispatch orca-1"}, call_("r1"), call_("r1"), call_("r2"))
    p.session("Library/Application Support/orca/agy-sessions/g/brain/c/.system_generated/logs/transcript_full.jsonl",
              {"type": "USER_INPUT", "content": "别的任务"}, {"type": "GENERIC", "content": "orca-1"}, call_("r9"))
    assert p.ap("worker", w["dispatch"])["tokens"] == 112
    total = p.ap("usage", t)
    assert total["total"] == 309 + 347 + 112 and "unknown" not in total
    assert "codex 本周已用 10%" in p.ap("usage")["quota"]


def test_usage_missing_says_why(p, repo):
    t = start(p, repo)
    r = p.launch(t)
    p.show(liveness="live", state="running")
    assert "还在运行" in p.ap("worker", r["dispatch"], "--ended", "停了", code=2)["error"]  # 还在运行，不能登记
    p.show(liveness="exited", state="stopped")
    p.ap("worker", r["dispatch"], "--ended", "停了")
    d = p.until(lambda: (x := d_of(p, r["dispatch"]))["tokensMissing"] == "没有找到会话记录" and x)
    assert d["state"] == "finished" and "tokens" not in d
    assert p.ap("usage", t)["unknown"] == [r["dispatch"]]


def test_lost_worker_is_reported_once_and_never_restarted(p, repo):
    t = start(p, repo)
    p.show(liveness="live", state="running")
    r = p.launch(t)["dispatch"]
    time.sleep(2.5)
    assert d_of(p, r)["state"] == "running"
    (p.home / "show.json").unlink()  # Orca 查不到，不等于已经退出
    time.sleep(2.5)
    assert d_of(p, r)["state"] == "running" and p.ap("worker", r)["liveness"] == "查不到"
    p.show(liveness="exited", state="stopped")
    d = p.until(lambda: (x := d_of(p, r))["state"] == "lost" and x)
    assert d["action"] == "已退出，没有交付"
    assert p.ap("next")["next"][0] == {"do": f"ap worker {r}", "why": f"{t} 的 Worker 已退出，没有交付"}
    time.sleep(2.5)
    events = [e["text"] for e in p.state()["events"] if "需要核实" in e["text"]]
    assert len(events) == 1
    assert (p.home / "orca.log").read_text().count("worker-start") == 1
    p.show(liveness="live", state="running")
    p.until(lambda: d_of(p, r)["state"] == "running")
    assert any("恢复正常" in e["text"] for e in p.state()["events"])
    p.show(liveness="exited", state="stopped")
    p.ap("worker", r, "--ended", "额度用尽")
    assert p.ap("next")["next"][0]["do"] == f"ap dispatch {t}"


def test_judge():
    from ap.monitor import judge
    live = {"liveness": "live", "state": "running", "waitingOnHuman": "unknown"}
    assert judge(live, 5) is None and "没有动静" in judge(live, 25)
    assert judge(None, 5) is None and judge({"liveness": "unverifiable"}, 5) is None and "查不到" in judge(None, 12)
    assert "人工" in judge(live | {"waitingOnHuman": True}, 0) and "人工" in judge(live | {"waitingOnHuman": {"kind": "prompt"}}, 0)
    assert "没有在平台交付" in judge(live | {"state": "succeeded"}, 0)


def test_upgrade_keeps_data(p, repo):
    """旧结构的数据库升级后，原有记录还在，并且先做了备份。"""
    from alembic import command

    from ap.db import _alembic
    t = start(p, repo)
    p.kill()
    command.downgrade(_alembic(f"sqlite:///{p.home / 'data/platform.sqlite'}"), "0002")
    p.ap("up")
    assert p.ap("show", t)["title"] == "修正加法" and list((p.home / "data/backups").glob("0002-*.sqlite"))


def test_down_is_remembered_and_app_start_keeps_path(p, repo):
    """桌面 App 靠 stopped 标记判断是否主动停止，并沿用终端里的 PATH。"""
    assert p.ap("down")["ok"] and (p.home / "data/stopped").exists()
    assert p.ap("down")["existing"] is True
    app = {"HOME": os.environ["HOME"], "PATH": "/usr/bin:/bin", "AP_FROM_APP": "1", "AP_HOME": str(p.home), "AP_PORT": str(p.port)}
    subprocess.run([sys.executable, "-m", "ap", "up"], check=True, capture_output=True, env=app)
    assert not (p.home / "data/stopped").exists()
    t = start(p, repo)
    assert p.ap("test", t, "--trial", code=2)  # 服务可用
    shown = subprocess.run(["ps", "-E", "-ww", "-o", "command=", "-p", str(p.pid())], check=True, capture_output=True, text=True).stdout
    assert f"PATH={os.environ['PATH']}" in shown
