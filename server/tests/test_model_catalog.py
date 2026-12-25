"""动态模型库（0009）测试：迁移正反序、Orca 刷新自动升级至最新旗舰、分池隔离、人工钉选与禁用拦截。"""
import json
import sqlite3
from pathlib import Path

from alembic import command as alembic_cmd
from alembic.config import Config
from conftest import start

from ap import db as ap_db


def test_migration_0009_upgrade_downgrade_roundtrip(tmp_path):
    """0009 加法迁移支持 0008 -> 0009 -> 0008 -> 0009 可逆往返。"""
    db_file = tmp_path / "ap.db"
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(ap_db.__file__).resolve().parent / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")

    alembic_cmd.upgrade(cfg, "0008")
    with sqlite3.connect(db_file) as conn:
        assert "model_catalog" not in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    alembic_cmd.upgrade(cfg, "head")
    with sqlite3.connect(db_file) as conn:
        assert "model_catalog" in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        pcols = {r[1] for r in conn.execute("PRAGMA table_info(pool_policy)")}
        assert {"lead_model", "lead_effort", "sub_model", "sub_effort"} <= pcols

    alembic_cmd.downgrade(cfg, "0008")
    with sqlite3.connect(db_file) as conn:
        assert "model_catalog" not in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        pcols_down = {r[1] for r in conn.execute("PRAGMA table_info(pool_policy)")}
        assert not ({"lead_model", "lead_effort", "sub_model", "sub_effort"} & pcols_down)

    alembic_cmd.upgrade(cfg, "head")
    with sqlite3.connect(db_file) as conn:
        assert "model_catalog" in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_dynamic_model_refresh_auto_upgrade_pin_and_disable(p, repo):
    """手动刷新模型库后，各池自动选最新旗舰并隔离分池能力；支持 pin 覆盖、清除与 disable 拦截。"""
    t = start(p, repo, risk="medium")

    p.env["FAKE_MODELS"] = json.dumps({
        "ok": True,
        "result": [
            {"agent": "claude", "models": [
                {"id": "claude-opus-5-6", "label": "Opus 5.6", "efforts": [{"value": "medium"}, {"value": "high"}, {"value": "xhigh"}]},
                {"id": "claude-sonnet-5-6", "label": "Sonnet 5.6", "efforts": [{"value": "medium"}, {"value": "high"}]},
                {"id": "claude-opus-5-5", "label": "Opus 5.5", "efforts": [{"value": "high"}]},
                {"id": "claude-haiku-5-5", "label": "Haiku 5.5", "efforts": [{"value": "low"}]},
                {"id": "opus", "label": "Opus", "efforts": [{"value": "high"}]},
            ]},
            {"agent": "antigravity", "models": [
                {"id": "gemini-4-neon", "label": "Gemini Neon", "efforts": [{"value": "high"}]},
                {"id": "gemini-helium", "label": "Gemini Helium", "efforts": [{"value": "medium"}, {"value": "high"}]},
                {"id": "claude-opus-5-5", "label": "Claude Opus 5.5", "efforts": [{"value": "high"}]},
                {"id": "claude-sonnet-5-5", "label": "Claude Sonnet 5.5", "efforts": [{"value": "medium"}]},
            ]},
            {"agent": "codex", "models": [
                {"id": "gpt-6.3-astra", "label": "GPT-6.3-Astra", "efforts": [{"value": "high"}]},
                {"id": "gpt-6.2-sol", "label": "GPT-6.2-Sol", "efforts": [{"value": "medium"}]},
            ]},
        ],
    })

    refreshed = p.ap("models", "refresh")
    assert refreshed["total"] == 11 and refreshed["added"] == 11
    eff = {x["pool"]: x for x in refreshed["effective"]}
    # claude 池自动选最新 5.6；antigravity:claude/gpt 仅到 5.5，分池严格隔离！
    assert eff["claude"]["lead"]["model"] == "claude-opus-5-6" and eff["claude"]["lead"]["source"] == "catalog"
    assert eff["claude"]["sub"]["model"] == "claude-sonnet-5-6"
    assert eff["antigravity:claude/gpt"]["lead"]["model"] == "claude-opus-5-5"
    assert eff["codex"]["lead"]["model"] == "gpt-6.3-astra" and eff["codex"]["sub"]["model"] == "gpt-6.2-sol"
    assert eff["antigravity:gemini"]["lead"]["model"] == "gemini-4-neon" and eff["antigravity:gemini"]["sub"]["model"] == "gemini-helium"

    # 路由验证：仅让 claude 池有余量，route 自动推选 claude-opus-5-6
    p.quota(claude=10, codex=98, gemini=98, other=98)
    assert p.ap("route", t)["model"] == "claude-opus-5-6"

    # 人工 pin 覆盖后立即切到钉选模型；clear 后恢复自动选最新 5.6
    pinned = p.ap("models", "pin", "claude", "--lead", "claude-opus-5-5", "--lead-effort", "xhigh")
    assert pinned["lead"]["model"] == "claude-opus-5-5" and pinned["lead"]["source"] == "pin"
    assert p.ap("route", t)["model"] == "claude-opus-5-5"
    p.ap("models", "pin", "claude", "--clear")
    assert p.ap("route", t)["model"] == "claude-opus-5-6"

    # 禁用 claude-opus-5-6 后，路由自动降级到 claude-opus-5-5，手工派工也被拦截
    p.ap("models", "disable", "claude-opus-5-6")
    assert p.ap("route", t)["model"] == "claude-opus-5-5"
    assert "已禁用" in p.launch(t, "--model", "claude-opus-5-6", agent="claude", code=2)["error"]
    p.ap("models", "enable", "claude-opus-5-6")
    assert p.ap("route", t)["model"] == "claude-opus-5-6"

    # 二次刷新时若有新版 claude-opus-5-7 上线，未钉选池自动升级，且已下线的 claude-opus-5-5 标为不可用
    p.env["FAKE_MODELS"] = json.dumps({
        "ok": True,
        "result": [
            {"agent": "claude", "models": [
                {"id": "claude-opus-5-7", "label": "Opus 5.7", "efforts": [{"value": "high"}]},
                {"id": "claude-opus-5-6", "label": "Opus 5.6", "efforts": [{"value": "high"}]},
            ]},
        ],
    })
    r2 = p.ap("models", "refresh")
    assert r2["added"] == 1 and r2["removed"] == 4
    assert p.ap("route", t)["model"] == "claude-opus-5-7"
    assert p.state()["models"]["count"] >= 2
