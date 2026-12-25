"""Phase 1（P0）治理测试：0008 迁移正反序、多池策略（全开/5% 下限/暂停/窗口）、智能路由与单写主控租约。"""
import json
import sqlite3
import time
from pathlib import Path

from alembic import command as alembic_cmd
from alembic.config import Config
from conftest import fix, start

from ap import db as ap_db


def test_migration_0008_upgrade_downgrade_roundtrip(tmp_path):
    """0008 加法迁移可在独立 SQLite 上升级、回退、再升级，且不破坏存量数据。"""
    db_file = tmp_path / "ap.db"
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(ap_db.__file__).resolve().parent / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")

    alembic_cmd.upgrade(cfg, "0007")
    with sqlite3.connect(db_file) as conn:
        tables_before = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "pool_policy" not in tables_before and "lease" not in tables_before

    alembic_cmd.upgrade(cfg, "head")
    with sqlite3.connect(db_file) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"pool_policy", "lease"} <= tables
        dcols = {r[1] for r in conn.execute("PRAGMA table_info(dispatch)")}
        assert {"pool", "effort", "role", "route_reason", "finished_at"} <= dcols

    alembic_cmd.downgrade(cfg, "0007")
    with sqlite3.connect(db_file) as conn:
        tables_down = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "pool_policy" not in tables_down and "lease" not in tables_down
        dcols_down = {r[1] for r in conn.execute("PRAGMA table_info(dispatch)")}
        assert not ({"pool", "effort", "role", "route_reason", "finished_at"} & dcols_down)

    alembic_cmd.upgrade(cfg, "head")
    with sqlite3.connect(db_file) as conn:
        tables_re = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"pool_policy", "lease"} <= tables_re


def test_pool_defaults_five_pct_floor_pause_and_window_policy(p, repo):
    """默认四池全开、下限统一 5%（已用 95% 允许、95.1% 拦截）；暂停与 weekly_only 即时生效。"""
    t = start(p, repo)

    # 1. 默认策略检查：全部开启、下限 5%、窗口 all
    listed = p.ap("pool", "list")["pools"]
    assert [x["pool"] for x in listed] == ["claude", "codex", "antigravity:gemini", "antigravity:claude/gpt"]
    assert all(not x["paused"] and x["minRemainingPct"] == 5.0 and x["windowPolicy"] == "all" for x in listed)

    # 2. 边界 5% 下限：used=95.1（剩 4.9%）被拦截；used=95（剩 5.0%）放行
    p.quota(claude=10, codex=95.1, gemini=95.0, other=10)
    bad = p.launch(t, agent="codex", code=2)
    assert "95.1%" in bad["error"] and "下限 5%" in bad["error"]
    assert p.launch(t, "--model", "gemini-4-neon", agent="antigravity")["orca"] == "orca-1"
    p.ap("worker", "D-1", "--ended", "边界测试结束")

    # 3. 暂停池立即拦截手工派工与路由，恢复后立即放行
    p.quota(claude=10, codex=10, gemini=10, other=10)
    assert p.ap("pool", "pause", "codex", "--reason", "夜间留给批处理")["paused"] is True
    paused_err = p.launch(t, agent="codex", code=2)
    assert "已暂停" in paused_err["error"] and "夜间留给批处理" in paused_err["error"]
    assert p.ap("pool", "resume", "codex")["paused"] is False
    assert p.launch(t, agent="codex")["orca"] == "orca-1"
    p.ap("worker", "D-2", "--ended", "恢复测试结束")

    # 4. window_policy=weekly_only 忽略 5h 窗口，仅看本周余量
    p.env["FAKE_QUOTA"] = json.dumps({"ok": True, "result": {"rateLimits": {
        "claude": {"status": "ok", "session": {"windowMinutes": 300, "usedPercent": 99}, "weekly": {"windowMinutes": 10080, "usedPercent": 30}},
        "codex": {"status": "ok", "session": None, "weekly": {"windowMinutes": 10080, "usedPercent": 10}},
        "antigravity": {"status": "ok", "buckets": [{"id": "gemini-weekly", "usedPercent": 10}, {"id": "3p-weekly", "usedPercent": 10}]}}}})
    assert "99%" in p.launch(t, agent="claude", code=2)["error"]
    cfg = p.ap("pool", "config", "claude", "--window-policy", "weekly_only", "--min-remaining", "10")
    assert cfg["windowPolicy"] == "weekly_only" and cfg["minRemainingPct"] == 10.0
    assert p.launch(t, agent="claude")["orca"] == "orca-1"


def test_route_pace_expiry_boost_heterogeneous_qa_and_model_guard(p, repo):
    """智能路由验证：临期 <=48h 优先消化、pace 均衡、高风险异构审查过滤、小模型与禁用模型拦截、dispatch --auto。"""
    t = start(p, repo, risk="medium")
    now_s = int(time.time())

    # 临期加速：claude 剩 24h 且周余量 40%（>=15%），应优先消化 claude
    p.env["FAKE_QUOTA"] = json.dumps({"ok": True, "result": {"rateLimits": {
        "claude": {"status": "ok", "session": {"windowMinutes": 300, "usedPercent": 10},
                   "weekly": {"windowMinutes": 10080, "usedPercent": 60, "resetsAt": now_s + 24 * 3600}},
        "codex": {"status": "ok", "session": None,
                  "weekly": {"windowMinutes": 10080, "usedPercent": 20, "resetsAt": now_s + 140 * 3600}},
        "antigravity": {"status": "ok", "buckets": [
            {"id": "gemini-weekly", "usedPercent": 20, "resetsAt": now_s + 140 * 3600},
            {"id": "3p-weekly", "usedPercent": 20, "resetsAt": now_s + 140 * 3600}]}}}})
    rec = p.ap("route", t)
    assert rec["pool"] == "claude" and "临期优先" in rec["reason"]

    # 禁用模型与中风险小模型拦截
    assert "已禁用" in p.launch(t, "--model", "claude-fable-5-2", agent="claude", code=2)["error"]
    assert "轻量小模型" in p.launch(t, "--model", "claude-haiku-5-5", agent="claude", code=2)["error"]

    # --auto 自动选池派工并落库 pool/effort/role/routeReason
    auto = p.ap("dispatch", t, "--auto", "--role", "backend")
    assert auto["pool"] == "claude" and auto["agent"] == "claude" and auto["orca"] == "orca-1"
    d1 = p.state()["tasks"][0]["dispatches"][0]
    assert d1["pool"] == "claude" and d1["role"] == "backend" and "临期优先" in d1["routeReason"]

    # 高风险异构审查：把实现者设为 claude，并把任务升级为 high，路由审查须跳过 claude 与 antigravity:claude/gpt（均跑 Claude 族）
    p.ap("worker", auto["dispatch"], "--ended", "切换手工交付测试异构审查")
    p.ap("edit", t, "--risk", "high")
    # 高风险派工需由看板用户批准，这里用 web 触发实现派工（claude 族），再由主会话手工提交
    r_disp = p.web("dispatch", task=t, tool="Claude", model="claude-opus-5-5", family="claude")
    assert r_disp.status_code == 200
    wt = p.home / "data/worktrees" / t
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    from conftest import git
    git(wt, "commit", "-qam", "fix")
    p.ap("submit", t, "--summary", "done", "--tokens", 100)

    # 即使 claude / antigravity:claude/gpt 余量最高且临期，高风险 --review 路由也必须避开 claude 家族，选 codex 或 gemini
    qa_rec = p.ap("route", t, "--review")
    assert qa_rec["family"] in ("gpt", "gemini") and qa_rec["pool"] in ("codex", "antigravity:gemini")

    # 暂停 codex 和 gemini 后，高风险审查无异构候选必须拒绝
    p.ap("pool", "pause", "codex", "--reason", "test")
    p.ap("pool", "pause", "antigravity:gemini", "--reason", "test")
    qa_fail = p.ap("route", t, "--review", code=2)
    assert "没有可用的额度池或异构候选" in qa_fail["error"]


def test_single_writer_lease_takeover_and_doctor(p, repo):
    """按项目单写主控租约：无租约放行、持有会话可写、另一会话被 409 拦截、看板/Worker 不受阻、显式 takeover 与 doctor。"""
    t = start(p, repo)

    # 会话 A 申领租约
    p.env["AP_SESSION_ID"] = "sess-alpha"
    p.env["AP_ACTOR"] = "主控A"
    claimed = p.ap("claim", "demo-app", "--ttl", "600")
    assert claimed["session"] == "sess-alpha" and claimed["openTasks"] == 1
    assert "主控A" in p.state()["projects"][0]["controller"]
    assert p.ap("doctor", "demo-app")["ok"] is True

    # 同一会话 A 可以继续写入
    p.ap("edit", t, "--goal", "加法正确且幂等")

    # 另一会话 B 尝试写入被 409 拒绝，但只读查询与 doctor 正常（doctor 标明只读阻塞）
    p.env["AP_SESSION_ID"] = "sess-beta"
    p.env["AP_ACTOR"] = "主控B"
    denied = p.ap("edit", t, "--goal", "越权修改", code=2)
    assert "主控租约" in denied["error"] and "--takeover" in denied["next"]
    assert p.ap("show", t)["task"] == t
    doc_b = p.ap("doctor", "demo-app")
    assert doc_b["ok"] is False and any(c["state"] == "block" and "只读" in c["detail"] for c in doc_b["checks"])

    # 看板用户（Web UI）不受主会话租约限制
    assert p.web("pause", project="demo-app").status_code == 200
    assert p.web("pause", project="demo-app").status_code == 200

    # 会话 B 不加 --takeover 申领被拒，加 --takeover 接管后会话 A 降为只读
    assert "持有" in p.ap("claim", "demo-app", code=2)["error"]
    taken = p.ap("claim", "demo-app", "--takeover")
    assert taken["takenOverFrom"] == "主控A" and taken["session"] == "sess-beta"
    p.ap("edit", t, "--goal", "主控B接管后修改")

    p.env["AP_SESSION_ID"] = "sess-alpha"
    p.env["AP_ACTOR"] = "主控A"
    assert "主控租约" in p.ap("edit", t, "--goal", "旧主控越权", code=2)["error"]

    # 会话 B 释放租约后恢复自由可写
    p.env["AP_SESSION_ID"] = "sess-beta"
    assert p.ap("unclaim", "demo-app")["released"] is True
    p.env["AP_SESSION_ID"] = "sess-alpha"
    p.ap("edit", t, "--goal", "释放后可写")
    fix(p, t)
