"""Phase 2（P1）治理测试：计分板、范围规范切片与 ap context、分级验证档位与内置卫生棘轮、既有项目配置兼容。"""
import subprocess
import sys
import time
from pathlib import Path

from conftest import GOOD, git, start

from ap.config import parse_config


def test_existing_project_configs_backward_compatible():
    """既有 projects/market-daily 与 projects/xunyan 配置零破坏通过 parse_config。"""
    root = Path(__file__).resolve().parents[2] / "projects"
    for name in ("market-daily", "xunyan"):
        cfg_file = root / name / "project.yaml"
        if cfg_file.exists():
            cfg = parse_config(cfg_file.read_text())
            assert cfg["id"] == name and cfg["verify"]


def test_scorecard_north_star_net_tokens_and_first_pass(p, repo):
    """计分板准确区分首次实现与返修、净 Token（扣 cached）与总 Token、北极星三率与 Markdown 输出。"""
    p.show(liveness="live", state="running")
    t = start(p, repo, risk="low")

    # D-1 首次实现：codex，带 cached 用量，提交后被审查退回返修
    r1 = p.launch(t, "--model", "gpt-6.3-astra", agent="codex")
    wt = Path(p.home / "data/worktrees" / t)
    day = time.strftime(".codex/sessions/%Y/%m/%d/rollout-")
    p.session(
        day + "s1.jsonl",
        {"type": "session_meta", "payload": {"cwd": str(wt)}},
        {"type": "response_item", "payload": {"text": "Dispatch orca-1"}},
        {"type": "turn_context", "payload": {"model": "gpt-6.3-astra"}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
            "input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 200, "total_tokens": 1200}}}},
    )
    p.ap("worker", r1["dispatch"])
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b + 1\n")
    git(wt, "commit", "-qam", "bad fix")
    p.worker(r1["dispatch"], "submit", t, "--summary", "first try")
    p.review(t, "--verdict", "changes", "--finding", "calc.py:2 多加了 1", agent="claude")

    # D-3 返修实现：同模型修好并通过审查 + 验证 + 关闭
    r2 = p.launch(t, "--model", "gpt-6.3-astra", agent="codex")
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    git(wt, "commit", "-qam", "real fix")
    p.worker(r2["dispatch"], "submit", t, "--summary", "fixed", "--tokens", 500)
    p.review(t, "--verdict", "pass", "--resolved", "1", "--note", "已核实", agent="claude")
    # 审查 worker 默认 tokens_missing=等待平台采集，补一条最小 claude 会话让所有派工都有实测用量
    run = p.ap("test", t, "--wait")["run"]
    p.ap("accept", t, "1", "--run", run)
    p.ap("close", t, "--risk-left", "无")

    sc = p.ap("scorecard", "--project", "demo-app")
    ns = sc["northStar"]
    assert ns["closedTasks"] == 1 and ns["trustedClosedTasks"] == 1 and ns["trustedCompletionRate"] == 1.0
    assert ns["finishedDispatches"] == 4 and ns["outcomeRecorded"] == 4 and ns["dispatchOutcomeRate"] == 1.0

    impl_row = next(r for r in sc["rows"] if r["model"] == "gpt-6.3-astra" and r["kind"] == "实现")
    assert impl_row["attempts"] == 2
    assert impl_row["firstEvaluated"] == 1 and impl_row["firstPass"] == 0 and impl_row["firstPassRate"] == 0.0
    assert impl_row["reworkCount"] == 1 and impl_row["deliveries"] == 1
    # D-1 usage: input=200(1000-800), cached=800, output=200 => net=400, total=1200; D-3 self-reported=500 => net=900, total=1700
    assert impl_row["netTokens"] == 900 and impl_row["totalTokens"] == 1700
    assert impl_row["netTokensPerDelivery"] == 900 and impl_row["totalTokensPerDelivery"] == 1700
    assert impl_row["durationP50s"] is not None and impl_row["durationP95s"] is not None

    # /api/state 同步携带 scorecard，且 CLI --markdown 正常输出表格
    assert p.state()["scorecard"]["northStar"]["closedTasks"] == 1
    md = subprocess.run([sys.executable, "-m", "ap", "scorecard", "--project", "demo-app", "--markdown"],
                        capture_output=True, text=True, env=p.env, check=True).stdout
    assert "| 模型 | 额度池 |" in md and "gpt-6.3-astra" in md


def test_scope_sliced_rules_in_brief_and_project_context(p, repo):
    """project.yaml rules 按 task.scope 切片注入 brief.md，不相关规范不污染 Worker；ap context 输出单项目摘要。"""
    p.ap("import", repo)
    p.tests("demo-app", "unit/test_calc.py", GOOD)
    p.config(
        "demo-app",
        rules=[
            {"match": ["calc.py", "backend/**"], "read": ["docs/BACKEND.md"], "notes": ["加法保持纯函数语义"]},
            {"match": ["web/**"], "read": ["docs/WEB.md"], "notes": ["禁止使用内联样式"]},
        ],
        verify=[
            {"name": "单元测试", "use": "pytest", "path": "unit"},
            {"name": "卫生检查", "use": "hygiene"},
        ],
        verify_profiles={"docs_only": {"match": ["docs/**", "*.md"], "steps": ["卫生检查"]}},
    )
    p.ap("trust", "demo-app", "--quote", "认可规则与档位")
    t = p.ap("add", "demo-app", "修改计算", "--goal", "修加法", "--non-goals", "不改前端",
             "--scope", "calc.py", "--accept", "1+2=3", "--risk", "low", "--standalone")["task"]
    d = p.launch(t, agent="codex")["dispatch"]
    brief_text = (p.home / "data/workers" / d / "brief.md").read_text()
    assert "docs/BACKEND.md" in brief_text and "加法保持纯函数语义" in brief_text
    assert "docs/WEB.md" not in brief_text and "禁止使用内联样式" not in brief_text

    ctx = p.ap("context", "demo-app")
    assert ctx["project"] == "demo-app" and ctx["trusted"] is True
    assert ctx["rulesCount"] == 2 and ctx["verifyProfiles"] == ["docs_only"]
    assert len(ctx["openTasks"]) == 1 and len(ctx["runningWorkers"]) == 1


def test_verify_profiles_escalation_and_hygiene_ratchet(p, repo):
    """验证档位按改动路径自动分档、高风险与跨模块强制升档、禁止降档，以及内置 hygiene 棘轮正反例。"""
    # 先在原仓库放一个已超限的旧文件 legacy.py（15 行，上限设 10 行）测试棘轮不误杀旧债
    (repo / "legacy.py").write_text("".join(f"x_{i} = {i}\n" for i in range(15)))
    (repo / "docs").mkdir()
    (repo / "docs/ok.md").write_text("# OK\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "add legacy and docs")

    p.ap("import", repo)
    p.tests("demo-app", "unit/test_calc.py", GOOD)
    p.config(
        "demo-app",
        verify=[
            {"name": "单元测试", "use": "pytest", "path": "unit"},
            {"name": "卫生检查", "use": "hygiene", "max_py_lines": 10},
        ],
        verify_profiles={
            "docs_only": {"match": ["docs/**", "*.md"], "steps": ["卫生检查"]},
        },
    )
    p.ap("trust", "demo-app", "--quote", "允许卫生棘轮")

    # 1. 纯文档改动：自动命中 docs_only 档位（不跑 pytest），合法相对链接通过
    t_doc = p.ap("add", "demo-app", "补文档", "--goal", "新增说明", "--non-goals", "不改代码",
                 "--scope", "docs/", "--accept", "卫生通过", "--risk", "low", "--standalone")["task"]
    wt_doc = Path(p.ap("dispatch", t_doc, "--agent", "codex", "--manual")["path"])
    (wt_doc / "docs/guide.md").write_text("见 [正常文档](./ok.md)\n")
    assert "未提交改动" in p.ap("test", t_doc, "--trial", code=2)["error"]
    git(wt_doc, "add", "docs/guide.md")
    git(wt_doc, "commit", "-qm", "good doc")
    r_doc = p.ap("test", t_doc, "--trial", "--wait")
    assert r_doc["status"] == "通过" and r_doc["profile"] == "docs_only" and r_doc["tests"]["total"] == 3

    # 2. 断链反例：docs/guide.md 指向不存在的 ./missing.md -> hygiene 失败
    (wt_doc / "docs/guide.md").write_text("见 [断链](./missing.md)\n")
    git(wt_doc, "commit", "-qam", "broken link")
    r_bad_link = p.ap("test", t_doc, "--trial", "--wait", code=1)
    assert r_bad_link["status"] == "失败" and any("missing.md" in f["message"] for f in r_bad_link["failures"])

    # 3. 高风险任务即使只改文档也禁止降档，自动强制 default
    t_hi = p.ap("add", "demo-app", "高风险文档", "--goal", "高风险", "--non-goals", "无",
                "--scope", "docs/high.md", "--accept", "全量通过", "--risk", "high", "--standalone")["task"]
    r_hi_disp = p.web("dispatch", task=t_hi, tool="Codex", model="gpt-6.3-astra", family="gpt")
    assert r_hi_disp.status_code == 200
    wt_hi = Path(p.home / "data/worktrees" / t_hi)
    (wt_hi / "docs/high.md").write_text("# High\n")
    git(wt_hi, "add", "docs/high.md")
    git(wt_hi, "commit", "-qm", "high doc")
    assert "高风险任务禁止降档" in p.ap("test", t_hi, "--trial", "--profile", "docs_only", code=2)["error"]

    # 4. 代码行数棘轮：改 legacy.py 不增行通过；新增/增行超 10 行被拦；且改 .py 时禁止降档到 docs_only
    t_code = p.ap("add", "demo-app", "修代码并验棘轮", "--goal", "修加法", "--non-goals", "不膨胀",
                  "--scope", "calc.py", "--scope", "legacy.py", "--accept", "全部通过", "--risk", "low", "--standalone")["task"]
    wt_code = Path(p.ap("dispatch", t_code, "--agent", "codex", "--manual")["path"])
    (wt_code / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (wt_code / "legacy.py").write_text("".join(f"y_{i} = {i}\n" for i in range(14)))  # 15 -> 14 行（不增行，应放行）
    git(wt_code, "commit", "-qam", "fix and shrink legacy")
    assert "禁止降档" in p.ap("test", t_code, "--trial", "--profile", "docs_only", code=2)["error"]
    r_ok = p.ap("test", t_code, "--trial", "--wait")
    assert r_ok["status"] == "通过" and r_ok["profile"] == "default"

    # legacy.py 从 15 行涨到 16 行（> 上限 10 且大于基线 15）-> 棘轮拦截
    (wt_code / "legacy.py").write_text("".join(f"y_{i} = {i}\n" for i in range(16)))
    git(wt_code, "commit", "-qam", "bloat legacy")
    r_bloat = p.ap("test", t_code, "--trial", "--wait", code=1)
    assert r_bloat["status"] == "失败" and any("legacy.py" in f["message"] for f in r_bloat["failures"])

    # cancel-run 可干净取消正在运行的流水线
    p.config("demo-app", verify=[{"name": "慢步骤", "cmd": ["sleep", "30"]}, {"name": "卫生检查", "use": "hygiene"}])
    p.ap("trust", "demo-app", "--quote", "测试取消流水线")
    r_slow = p.ap("test", t_code, "--trial")
    cancelled = p.ap("cancel-run", r_slow["run"], "--reason", "误触全量")
    assert cancelled["status"] == "已取消" and p.ap("run", r_slow["run"])["status"] == "已取消"
