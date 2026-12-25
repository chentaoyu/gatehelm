"""发布准备阶段的 hygiene 棘轮与分级门禁选档回归测试。"""
from conftest import git

from ap import hygiene


def test_markdown_link_ratchet_ignores_legacy_broken_but_blocks_new_broken(tmp_path):
    """历史文档中原有断链在编辑其他行时不误拦；新增断链必须拦截。"""
    repo = tmp_path / "r"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    doc = repo / "docs" / "VERIFICATION.md"
    doc.parent.mkdir()
    doc.write_text("# 验收\n\n历史日志：[旧产物](../output/legacy-run/summary.json)\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    base = git(repo, "rev-parse", "HEAD")

    # 仅新增正常内容，旧断链保留 -> 棘轮放行
    doc.write_text(doc.read_text() + "\n补充说明：一切正常。\n")
    git(repo, "commit", "-qam", "append normal note")
    cases = dict(hygiene.run_hygiene(repo, base=base))
    assert cases["hygiene.markdown_links"] is None

    # 新增一条真实断链 -> 棘轮精准拦截且不重复报旧断链
    doc.write_text(doc.read_text() + "\n新断链：[坏链接](../missing/new-broken.md)\n")
    git(repo, "commit", "-qam", "add broken link")
    cases2 = dict(hygiene.run_hygiene(repo, base=base))
    assert cases2["hygiene.markdown_links"] is not None
    assert "new-broken.md" in cases2["hygiene.markdown_links"]
    assert "legacy-run" not in cases2["hygiene.markdown_links"]


def test_release_prepare_passes_baseline_to_hygiene_and_selects_profile(p, repo):
    """发布准备：存量超长文件 + 历史断链不被误拦；仅改文档走 docs_only 快速门禁；改高风险路径升档 default 去重跑全量。"""
    # 先制造历史超长 JS 文件（700 行 > 600）与历史断链文档作为现网 baseline
    big = repo / "legacy.js"
    big.write_text("\n".join(f"export const v{i} = {i}" for i in range(700)) + "\n")
    doc = repo / "docs" / "notes.md"
    doc.parent.mkdir()
    doc.write_text("# 说明\n\n[旧产物](../output/old.txt)\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "legacy baseline")
    base_sha = git(repo, "rev-parse", "HEAD")

    p.ap("import", repo)
    p.tests("demo-app", "unit/test_ok.py", "def test_ok():\n    pass\n")
    live_file = p.home / "live"
    p.config(
        "demo-app",
        risk_high=["deploy/**"],
        verify=[
            {"name": "卫生检查", "use": "hygiene", "max_py_lines": 800, "max_ui_lines": 600},
            {"name": "局部 L2", "cmd": ["sh", "-c", "echo L2_RAN; exit 1"]},
            {"name": "全量门禁", "cmd": ["sh", "-c", "echo FULL_OK"]},
        ],
        verify_profiles={
            "docs_only": {"match": ["docs/**"], "steps": ["卫生检查"]},
            "full": {"match": ["**"], "steps": ["卫生检查", "全量门禁"]},
        },
        environments={
            "prod": {
                "name": "生产",
                "use": "command",
                "production": True,
                "approve": "agent",
                "baseline": base_sha,
                "health": {"cmd": ["sh", "-c", f"test -s {live_file}"]},
                "deploy": [{"name": "写入版本", "cmd": ["sh", "-c", f"echo $AP_VERSION > {live_file}"]}],
                "rollback": [{"name": "回退", "cmd": ["sh", "-c", f"echo old > {live_file}"]}],
            }
        },
    )
    p.ap("trust", "demo-app", "--quote", "测试发布基线分档与棘轮")

    # 场景 1：仅改文档 -> 命中 docs_only（仅跑带 baseline 的卫生检查，既不被 legacy.js 700 行/old.txt 误拦，也不跑局部 L2/全量）
    doc.write_text(doc.read_text() + "\n新增一行有效说明。\n")
    git(repo, "commit", "-qam", "docs update")
    r1 = p.ap("release", "demo-app", "prod", "--deploy")
    done1 = p.ap("rel", r1["release"], "--wait")
    assert done1["status"] == "已上线"

    # 场景 2：改动高风险 deploy/** -> 升级为 default 档位（只跑 卫生检查 + 全量门禁，跳过必然失败的局部 L2，证明去重生效！）
    (repo / "deploy" / "run.sh").write_text("echo ok\n")
    git(repo, "commit", "-qam", "touch high risk deploy")
    # 高风险路径即使 approve=agent 且带 --deploy，也停下等用户批准
    r2 = p.ap("release", "demo-app", "prod", "--deploy")
    assert r2["approver"] == "用户" and p.ap("rel", r2["release"], "--wait")["status"] == "待批准"
    assert p.web("deploy", release=r2["release"]).status_code == 200
    done2 = p.ap("rel", r2["release"], "--wait")
    assert done2["status"] == "已上线"
