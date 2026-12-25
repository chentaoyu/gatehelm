"""需求主题（Topic / 里程碑，0011）测试：迁移正反序、强制归属门禁、设计文档与计划、发布版本号与上线态闭环。"""
import sqlite3
from pathlib import Path

from alembic import command as alembic_cmd
from alembic.config import Config
from conftest import GOOD, git

from ap import db as ap_db


def test_migration_0011_upgrade_downgrade_roundtrip(tmp_path):
    """0011 迁移支持 0010 -> 0011 -> 0010 -> 0011 干净往返。"""
    db_file = tmp_path / "ap.db"
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(ap_db.__file__).resolve().parent / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")

    alembic_cmd.upgrade(cfg, "0010")
    with sqlite3.connect(db_file) as conn:
        assert "topic" not in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    alembic_cmd.upgrade(cfg, "head")
    with sqlite3.connect(db_file) as conn:
        assert "topic" in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"topic", "standalone"} <= {r[1] for r in conn.execute("PRAGMA table_info(task)")}
        assert "topic" in {r[1] for r in conn.execute("PRAGMA table_info(checkpoint)")}
        assert {"version", "topics"} <= {r[1] for r in conn.execute("PRAGMA table_info(release)")}

    alembic_cmd.downgrade(cfg, "0010")
    with sqlite3.connect(db_file) as conn:
        assert "topic" not in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert not ({"topic", "standalone"} & {r[1] for r in conn.execute("PRAGMA table_info(task)")})
        assert not ({"version", "topics"} & {r[1] for r in conn.execute("PRAGMA table_info(release)")})

    alembic_cmd.upgrade(cfg, "head")
    with sqlite3.connect(db_file) as conn:
        assert "topic" in {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_topic_gating_design_doc_plan_and_release_lifecycle(p, repo, tmp_path):
    """完整闭环：强制归属 Topic -> 存设计文档与计划 -> 拆分任务 -> 生产发布生成SemVer 版本号 -> 回滚后状态回落。"""
    p.ap("import", repo)
    p.tests("demo-app", "unit/test_calc.py", GOOD)
    live_file = p.home / "live"
    base_sha = git(repo, "rev-parse", "HEAD")
    p.config(
        "demo-app",
        verify=[{"name": "单元测试", "use": "pytest", "path": "unit"}],
        environments={
            "prod": {
                "name": "生产",
                "use": "command",
                "production": True,
                "approve": "agent",
                "baseline": base_sha,
                "health": {"cmd": ["sh", "-c", f"test -s {live_file}"]},
                "deploy": [{"name": "写入版本", "cmd": ["sh", "-c", f"echo $AP_VERSION > {live_file}"]}],
                "rollback": [{"name": "回退版本", "cmd": ["sh", "-c", f"echo old > {live_file}"]}],
            }
        },
    )
    p.ap("trust", "demo-app", "--quote", "测试 Topic 发布闭环")

    # 1. 不带 --topic 且不带 --standalone 建单必须被 409 拒绝
    refused = p.ap("add", "demo-app", "无主题任务", "--goal", "g", "--non-goals", "n", "--scope", "calc.py", "--accept", "ok", code=2)
    assert "必须归属一个需求主题" in refused["error"]

    # 2. 立项 Topic（含 Markdown 设计文档、计划与达成条件）
    doc_file = tmp_path / "design.md"
    doc_file.write_text("# 加法修复设计\n\n- 根因：`calc.py` 误写减号\n- 方案：改为 `a + b` 并补充回归\n")
    tp = p.ap(
        "topic", "add", "demo-app", "加法能力修复",
        "--goal", "修复核心加法缺陷并安全上线",
        "--non-goals", "不改函数签名",
        "--slug", "fix-add",
        "--design-file", str(doc_file),
        "--plan", "阶段一：修复 calc.py 并补单测",
        "--plan", "阶段二：验收并部署生产",
        "--exit", "生产环境版本包含 DA-T1",
        "--planned", "1",
    )
    tid = tp["topic"]
    assert tid == "DA-T1"

    # 勾选计划第一步 & 写带 Topic 的主会话检查点
    assert p.ap("topic", "plan", tid, "1")["completed"] == 1
    cp = p.ap("checkpoint", "demo-app", "--topic", tid, "--doing", "正在推进 DA-T1 第一阶段")
    assert cp["topic"] == tid
    assert p.ap("resume", "demo-app")["topics"][0]["id"] == tid

    # 3. 挂载任务到 DA-T1，完成实现 -> 审查 -> 正式测试 -> 关闭 -> 合入原仓库主线
    t1 = p.ap("add", "demo-app", "修加法", "--topic", tid, "--goal", "加法正确", "--non-goals", "不改接口",
              "--scope", "calc.py", "--accept", "1+2=3", "--risk", "low")["task"]
    wt = Path(p.ap("dispatch", t1, "--agent", "codex", "--manual")["path"])
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    git(wt, "commit", "-qam", "fix add")
    commit_sha = git(wt, "rev-parse", "HEAD")
    p.ap("submit", t1, "--summary", "修复加法", "--tokens", 100)
    p.ap("review", t1, "--verdict", "pass", "--exempt", "单行修复")
    run_id = p.ap("test", t1, "--wait")["run"]
    p.ap("accept", t1, "1", "--run", run_id)
    p.ap("close", t1, "--risk-left", "无")

    # 模拟合入原仓库 main
    git(repo, "fetch", str(p.home / "repos/demo-app"), f"ap/{t1}")
    git(repo, "merge", "--ff-only", "FETCH_HEAD")

    # 未部署前 deploy.state 为「未部署」
    assert p.ap("topic", "show", tid)["deploy"]["state"] == "未部署"

    # 4. 发起生产发布：自动识别 DA-T1，首个版本号 v1.0.0，且 AP_VERSION 传入部署命令
    rel = p.ap("release", "demo-app", "prod")
    assert rel["version"] == "v1.0.0" and rel["commit"] == commit_sha[:7]
    assert rel["topics"] == [tid]
    p.ap("rel", rel["release"], "--wait")
    deployed = p.ap("deploy", rel["release"], "--wait")
    assert deployed["status"] == "已上线"
    assert live_file.read_text().strip() == rel["version"]

    # Topic 详情与看板 /api/state 均显示「已上线」与最新版本 ID
    shown = p.ap("topic", "show", tid)
    assert shown["deploy"]["state"] == "已上线" and shown["deploy"]["latestVersion"] == rel["version"]
    st = p.state()
    assert st["milestones"][0]["id"] == tid and st["milestones"][0]["deploy"]["state"] == "已上线"
    assert st["releases"][0]["version"] == rel["version"] and st["releases"][0]["topics"] == [tid]

    # 5. 老需求追加新任务后，上线态自动从「已上线」回落为「部分上线」
    p.ap("add", "demo-app", "补边界用例", "--topic", tid, "--goal", "补边界", "--non-goals", "无",
         "--scope", "calc.py", "--accept", "负数正确", "--risk", "low")
    dep_partial = p.ap("topic", "show", tid)["deploy"]
    assert dep_partial["state"] == "部分上线" and dep_partial["liveTasks"] == 1 and dep_partial["totalTasks"] == 2

    # 6. 回滚后（看板用户操作生产回退），Topic 上线态回落为「已回退」
    rb = p.web("rollback", release=rel["release"], reason="演练回退")
    assert rb.status_code == 200
    p.until(lambda: p.ap("rel", rel["release"])["status"] == "已回退", 20)
    assert p.ap("topic", "show", tid)["deploy"]["state"] == "已回退"
