"""需求主题阶段 3 集成合入（Merge Train）与阶段 4-5 风险分级自动部署测试（Migration 0012）。"""
import sqlite3
from pathlib import Path

from alembic import command as alembic_cmd
from alembic.config import Config
from conftest import GOOD, git

from ap import db as ap_db


def _setup_project(p, repo, *, approve="agent", migrate=None):
    p.ap("import", repo)
    p.tests("demo-app", "unit/test_calc.py", GOOD)
    live_file = p.home / "live"
    base_sha = git(repo, "rev-parse", "HEAD")
    prod_env = {
        "name": "生产",
        "use": "command",
        "production": True,
        "approve": approve,
        "baseline": base_sha,
        "health": {"cmd": ["sh", "-c", f"test -s {live_file}"]},
        "deploy": [{"name": "写入版本", "cmd": ["sh", "-c", f"echo $AP_VERSION > {live_file}"]}],
        "rollback": [{"name": "回退版本", "cmd": ["sh", "-c", f"echo old > {live_file}"]}],
    }
    if migrate:
        prod_env["migrate"] = migrate
    p.config(
        "demo-app",
        verify=[{"name": "单元测试", "use": "pytest", "path": "unit"}],
        environments={"prod": prod_env},
    )
    p.ap("trust", "demo-app", "--quote", "测试集成合入与自动部署")
    return live_file


def _finish_task(p, tid, files: dict[str, str], *, risk="low"):
    wt = Path(p.ap("dispatch", tid, "--agent", "codex", "--manual")["path"])
    for rel, content in files.items():
        path = wt / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    git(wt, "add", ".")
    git(wt, "commit", "-qm", f"impl {tid}")
    p.ap("submit", tid, "--summary", f"完成 {tid}", "--tokens", 120)
    if risk == "high":
        p.review(tid, "--verdict", "pass", agent="claude")
    else:
        p.ap("review", tid, "--verdict", "pass", "--exempt", "单元测试覆盖")
    run_id = p.ap("test", tid, "--wait")["run"]
    p.ap("accept", tid, "1", "--run", run_id)
    if risk == "high":
        res = p.web("close", task=tid, risk_left="无")
        assert res.status_code == 200, res.text
        return res.json()
    return p.ap("close", tid, "--risk-left", "无")


def test_migration_0012_upgrade_downgrade_roundtrip(tmp_path):
    """0012 迁移支持 0011 -> 0012 -> 0011 -> 0012 干净往返。"""
    db_file = tmp_path / "ap.db"
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(ap_db.__file__).resolve().parent / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")

    alembic_cmd.upgrade(cfg, "0011")
    with sqlite3.connect(db_file) as conn:
        assert "integration" not in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    alembic_cmd.upgrade(cfg, "head")
    with sqlite3.connect(db_file) as conn:
        assert "integration" in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"auto_deploy", "target_env"} <= {r[1] for r in conn.execute("PRAGMA table_info(topic)")}

    alembic_cmd.downgrade(cfg, "0011")
    with sqlite3.connect(db_file) as conn:
        assert "integration" not in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert not ({"auto_deploy", "target_env"} & {r[1] for r in conn.execute("PRAGMA table_info(topic)")})

    alembic_cmd.upgrade(cfg, "head")
    with sqlite3.connect(db_file) as conn:
        assert "integration" in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_topic_half_auto_merge_and_tiered_cd_autodeploy(p, repo):
    """两并行低风险任务全部关闭 -> 自动触发多分支集成与交叉验证 -> 拦截脏工作树 -> 一键合入原仓库 main -> 自动部署上线。"""
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    git(repo, "commit", "-qam", "green baseline")
    live_file = _setup_project(p, repo)
    tid = p.ap("topic", "add", "demo-app", "并行交付闭环", "--goal", "两任务并行后自动集成并自动部署")["topic"]
    t1 = p.ap("add", "demo-app", "加乘法", "--topic", tid, "--goal", "支持乘法", "--non-goals", "无",
              "--scope", "calc.py", "--accept", "乘法正确", "--risk", "low")["task"]
    t2 = p.ap("add", "demo-app", "加辅助模块", "--topic", tid, "--goal", "新增 helper", "--non-goals", "无",
              "--scope", "helper.py", "--accept", "模块就绪", "--risk", "low")["task"]

    # 关闭第 1 个任务：第 2 个未关闭，不应触发集成
    c1 = _finish_task(p, t1, {"calc.py": "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n"})
    assert "integration" not in c1
    assert p.ap("topic", "show", tid).get("integration") is None

    # 关闭第 2 个任务：自动启动多分支合并与交叉验证 RUN
    c2 = _finish_task(p, t2, {"helper.py": "VALUE = 42\n"})
    assert c2["integration"]["status"] == "验证中"
    p.until(lambda: (p.ap("topic", "show", tid).get("integration") or {}).get("status") == "待合入", 25)
    shown = p.ap("topic", "show", tid)
    assert shown["integration"]["tasks"] == [t1, t2]
    assert shown["integration"]["run"].startswith("RUN-")

    # 边界保护：原仓库有未提交脏文件时，必须拒绝合入且不污染原仓库
    dirty_file = repo / "uncommitted.txt"
    dirty_file.write_text("wip\n")
    refused = p.ap("topic", "merge", tid, code=2)
    assert "未提交改动" in refused["error"]
    assert p.ap("topic", "show", tid)["integration"]["status"] == "待合入"
    dirty_file.unlink()

    # 一键合入原仓库 main：自动 fast-forward 并按纯代码策略自动触发 CD 发布上线
    merged = p.ap("topic", "merge", tid)
    assert merged["status"] == "已合入"
    assert merged["release"].startswith("REL-")
    assert merged["version"] == "v1.0.0"
    assert "自动部署" in merged["policy"]
    assert (repo / "helper.py").read_text().strip() == "VALUE = 42"
    assert "def mul" in (repo / "calc.py").read_text()

    # 无需人工再点批准，自动准备 -> 部署 -> 生产已上线
    p.until(lambda: p.ap("rel", merged["release"])["status"] == "已上线", 25)
    assert live_file.read_text().strip() == merged["version"]
    final_topic = p.ap("topic", "show", tid)
    assert final_topic["deploy"]["state"] == "已上线"
    assert final_topic["integration"]["release"] == merged["release"]


def test_high_risk_topic_stops_at_human_approval_gate(p, repo):
    """高风险任务即使开 auto_deploy，合入后也必须强制停靠在阶段 4 人工审批闸门（待批准），不可自动上生产。"""
    live_file = _setup_project(p, repo, approve="agent")
    tid = p.ap("topic", "add", "demo-app", "高风险变更主题", "--goal", "验证高风险自动停在人工审批")["topic"]
    t1 = p.ap("add", "demo-app", "高风险修复", "--topic", tid, "--goal", "修加法", "--non-goals", "无",
              "--scope", "calc.py", "--accept", "1+2=3", "--risk", "high")["task"]
    # 高风险派工需由用户或先在网页确认，此处用网页身份直接测试高风险关闭后集成
    p.web("dispatch", task=t1, tool="Codex", model="gpt-6.3-astra", family="codex")
    wt = p.home / "data/worktrees" / t1
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    git(wt, "commit", "-qam", "high risk fix")
    p.ap("submit", t1, "--summary", "高风险修复", "--tokens", 150)
    p.review(t1, "--verdict", "pass", agent="claude")
    run_id = p.ap("test", t1, "--wait")["run"]
    p.ap("accept", t1, "1", "--run", run_id)
    assert p.web("close", task=t1, risk_left="已通过异构审查").status_code == 200

    p.until(lambda: (p.ap("topic", "show", tid)["integration"] or {}).get("status") == "待合入", 20)
    merged = p.ap("topic", "merge", tid)
    assert merged["status"] == "已合入"
    assert "人工审批闸门" in merged["policy"]
    assert merged["approver"] == "用户"

    # 准备完成后必须停在「待批准」，不能自动上线
    p.until(lambda: p.ap("rel", merged["release"])["status"] == "待批准", 20)
    assert not live_file.exists()

    # 用户在网页点击「批准部署」后才上线
    assert p.web("deploy", release=merged["release"]).status_code == 200
    p.until(lambda: p.ap("rel", merged["release"])["status"] == "已上线", 20)
    assert live_file.read_text().strip() == merged["version"]


def test_integration_merge_conflict_surfaces_conflicting_files(p, repo):
    """两个并行分支修改同一文件同一行时，自动合并阶段应明确报告「合并冲突」与冲突文件清单并拒绝合入。"""
    _setup_project(p, repo)
    tid = p.ap("topic", "add", "demo-app", "冲突演练主题", "--goal", "验证合并冲突捕获")["topic"]
    t1 = p.ap("add", "demo-app", "改法一", "--topic", tid, "--goal", "g1", "--non-goals", "n",
              "--scope", "calc.py", "--accept", "ok", "--risk", "low")["task"]
    t2 = p.ap("add", "demo-app", "改法二", "--topic", tid, "--goal", "g2", "--non-goals", "n",
              "--scope", "calc.py", "--accept", "ok", "--risk", "low")["task"]

    _finish_task(p, t1, {"calc.py": "def add(a, b):\n    return a + b  # impl-1\n"})
    res2 = _finish_task(p, t2, {"calc.py": "def add(a, b):\n    return b + a  # impl-2\n"})
    assert res2["integration"]["status"] == "合并冲突"
    assert "calc.py" in res2["integration"]["conflicts"]

    shown = p.ap("topic", "show", tid)
    assert shown["integration"]["status"] == "合并冲突"
    assert "calc.py" in shown["integration"]["conflicts"]

    # 冲突状态下不允许强行合入原仓库
    refused = p.ap("topic", "merge", tid, code=2)
    assert "只有「待合入」状态" in refused["error"]
