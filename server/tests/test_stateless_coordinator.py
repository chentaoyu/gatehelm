"""无状态主会话（0010）测试：checkpoint 落库、ap amend 运行中口径修订、跨会话/换模型 ap resume 无缝接管。"""
import sqlite3
from pathlib import Path

from alembic import command as alembic_cmd
from alembic.config import Config
from conftest import fix, start

from ap import db as ap_db


def test_migration_0010_upgrade_downgrade_roundtrip(tmp_path):
    """0010 迁移可干净升级、回退、再升级。"""
    db_file = tmp_path / "ap.db"
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(ap_db.__file__).resolve().parent / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")

    alembic_cmd.upgrade(cfg, "0009")
    with sqlite3.connect(db_file) as conn:
        assert "checkpoint" not in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    alembic_cmd.upgrade(cfg, "head")
    with sqlite3.connect(db_file) as conn:
        assert "checkpoint" in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    alembic_cmd.downgrade(cfg, "0009")
    with sqlite3.connect(db_file) as conn:
        assert "checkpoint" not in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    alembic_cmd.upgrade(cfg, "head")
    with sqlite3.connect(db_file) as conn:
        assert "checkpoint" in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_stateless_coordinator_handoff_and_amend(p, repo):
    """主会话 A 存 checkpoint + 运行中 ap amend 修订口径；新会话 B（换 Agent/模型）一键 ap resume --takeover 无缝接管。"""
    t = start(p, repo, risk="low")

    # 会话 A（Gemini）接手、建检查点、派工并运行中修订口径
    p.env["AP_SESSION_ID"] = "sess-gemini-1"
    p.env["AP_ACTOR"] = "Antigravity(Gemini)"
    r_a = p.ap("resume", "demo-app", "--claim")
    assert r_a["lease"]["mine"] is True and r_a["doctorOk"] is True

    cp = p.ap(
        "checkpoint", "demo-app",
        "--goal", "试跑 3 个小任务且不合回原仓库",
        "--doing", "已派出实现 Worker，等待提交后安排异构 QA",
        "--agree", "只在平台副本验证，不改原仓库",
        "--agree", "不触碰生产发布",
        "--next", "收到交付后运行 ap dispatch --review --auto",
        "--notes", "关注边界回归",
    )
    assert cp["id"] == "CP-1" and cp["doing"].startswith("已派出实现")

    # 项目卡片 doing 字段自动反映最新检查点
    st = p.state()
    assert st["projects"][0]["doing"] == cp["doing"]
    assert st["checkpoints"][0]["id"] == "CP-1"

    # 派工进入 running，验证 ap amend 可在执行中修订验收口径并同步给后续审查/新会话
    fix(p, t)
    amended = p.ap(
        "amend", t,
        "--reason", "Worker 核实后端已支持日期搜索，保留日期字段并允许补充单测",
        "--scope", "extra_test.py",
        "--accept", "1+2=3 且保留日期字段",
        "--note", "已回复 Worker 采用方案 A",
    )
    assert amended["invalidatedReview"] is True and "extra_test.py" in amended["scope"]
    assert "保留日期字段" in amended["criteria"][0]

    # 非持有会话 B（换成 Claude Code 新会话）只读 resume 能看到完整上下文，但不能写；--takeover 一键无缝接管
    p.env["AP_SESSION_ID"] = "sess-claude-2"
    p.env["AP_ACTOR"] = "ClaudeCode(Opus5.6)"
    peek = p.ap("resume", "demo-app")
    assert peek["lease"]["mine"] is False and peek["doctorOk"] is False
    assert peek["latestCheckpoint"]["goal"] == "试跑 3 个小任务且不合回原仓库"
    assert len(peek["latestCheckpoint"]["agreements"]) == 2
    assert "ap dispatch --review --auto" in peek["latestCheckpoint"]["nextAction"]
    assert "主控租约" in p.ap("checkpoint", "demo-app", "--doing", "越权存盘", code=2)["error"]

    # 会话 B 执行一键 --takeover 接班后，立即具备写权限并能继续推进任务与存盘
    taken = p.ap("resume", "demo-app", "--takeover")
    assert taken["lease"]["mine"] is True and taken["doctorOk"] is True
    assert taken["latestCheckpoint"]["id"] == "CP-1"
    cp2 = p.ap("checkpoint", "demo-app", "--doing", "ClaudeCode 已接班，准备审查交付")
    assert cp2["id"] == "CP-2"
    assert p.state()["projects"][0]["doing"] == "ClaudeCode 已接班，准备审查交付"
