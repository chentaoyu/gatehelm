"""协作可靠：清单第 32 至 40、53、60、67 条。增减用例的规则见 docs/TESTING.md。"""
import json
import os
import shlex
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
import yaml
from conftest import add, deliver, ended, finish, formal, git, one, reach, reviewer, settled, setup, topic, work, write

from ap import clients, hygiene, onboarding
from ap.config import Refused, checked_config


def test_quota_models_and_independent_review_guard_dispatch(p, repo):
    setup(p, repo)
    t = add(p, None, "calc.py")
    p.quota(codex=99.5, gemini=100, other=88)
    got = p.launch(t, agent="codex", code=2)
    assert "99.5%" in got["error"] and got["available"] == ["claude 已用 10%", "antigravity:claude/gpt 已用 88%"]
    assert "100%" in p.launch(t, "--model", "gemini-4-carbon", code=2)["error"]  # 同一工具的两个额度池分开算
    p.env["FAKE_QUOTA"] = '{"ok":false,"error":{"message":"x"}}'
    assert "查不到" in p.launch(t, agent="claude", code=2)["error"]
    p.quota(codex=99)
    p.do("pool_pause", pool="claude", reason="留给主会话")
    assert "暂停" in p.launch(t, agent="claude", code=2)["error"]
    p.do("pool_resume", pool="claude")
    assert "已禁用" in p.launch(t, "--model", "claude-fable-5-2", agent="claude", code=2)["error"]
    assert p.do("show", task=t)["status"] == "就绪" and p.sql("select count(*) from dispatch") == [(0,)]  # 拒绝时什么都没改
    assert p.launch(t, agent="codex")["orca"] == "orca-1"  # 恰好到下限仍可用

    high = add(p, None, "deploy/run.sh", "high")
    assert "轻量小模型" in p.launch(high, "--model", "claude-haiku-5-5", agent="claude", code=2)["error"]
    deliver(p, high, {"deploy/run.sh": "echo 1\n"})
    p.quota(codex=1, claude=60, gemini=60, other=60)
    assert p.ap("route", high, "--review")["family"] != "gpt"  # 实现者同族的额度再多也不选
    p.quota(codex=1, claude=100, gemini=100, other=100)
    got = p.ap("route", high, "--review", code=2)
    assert "没有可用" in got["error"] and any("同族" in x for x in got["missing"])
    assert "同" in p.launch(high, "--review", agent="codex", code=2)["error"]


def long(n, tag=""):
    """恰好 n 个字，含换行和特殊字符，截掉任何一段都看得出来。"""
    head, tail = tag + '反引号 `whoami`、$(id)、"双引号"、\\n 不是换行\n第二行\n\n  缩进\t和制表符\n', f"\n{tag}结尾。"
    return head + "字" * (n - len(head) - len(tail)) + tail


def test_briefs_are_complete_and_never_truncated(p, repo):
    setup(p, repo)
    goal, rule, other = long(3000, "目标"), long(2000, "先"), "后一条裁决\n有两行"
    t = p.do("task_add", project="demo-app", title="改", goal=goal, non_goals=long(1000, "不做"), scope=["calc.py", "docs/**"], accept=["甲标准", "乙标准"], risk="low", standalone=True)["task"]
    first = p.do("dispatch", task=t, tool="Codex", model="gpt-6.3-astra", family="gpt")["dispatch"]
    brief = lambda d: (p.home / "data/workers" / d / "brief.md").read_text()  # noqa: E731
    p.do("prepare_worker", dispatch=first)
    whole = (goal, long(1000, "不做"), "calc.py", "docs/**", "甲标准", "乙标准")
    assert all(x in brief(first) for x in whole)

    # 超过上限明确拒绝，说清多了多少，什么都不改
    before = p.sql("select * from event"), p.sql("select * from task")
    for name, token, args, words in (("task_amend", "", {"task": t, "reason": "依据", "note": long(2001)}, "上限 2000 字，实际 2001 字"),
                                     ("task_amend", "", {"task": t, "reason": long(501), "note": "x"}, "上限 500 字，实际 501 字"),
                                     ("submit", first, {"task": t, "summary": long(2001), "tokens": 1}, "上限 2000 字，实际 2001 字")):
        assert all(x in p.no(name, token, **args) for x in words.split("，"))
    assert before == (p.sql("select * from event"), p.sql("select * from task"))

    p.do("task_amend", task=t, reason="依据", note=rule)
    p.do("progress", first, task=t, text="裁决：Worker 冒充的裁决")
    p.do("task_amend", task=t, reason="依据", note=other)
    write(p, t, {"calc.py": "1\n"})
    summary = long(2000, "交付")
    p.do("submit", first, task=t, summary=summary, tokens=1)
    listed = f"1. {rule}\n2. {other}\n"
    review = reviewer(p, t)
    assert listed in brief(review) and summary in brief(review) and all(x in brief(review) for x in whole) and "冒充" not in brief(review)
    finding = long(1000, "问题")
    assert "1001" in p.no("review", review, task=t, verdict="changes", finding=[long(1001)])
    p.do("review", review, task=t, verdict="changes", finding=[finding])
    again = p.do("dispatch", task=t, tool="Codex", model="gpt-6.3-astra", family="gpt")["dispatch"]
    p.do("prepare_worker", dispatch=again)
    assert listed in brief(again) and finding in brief(again) and all(x in brief(again) for x in whole) and "冒充" not in brief(again)


def test_new_session_gets_the_whole_picture(p, repo):
    setup(p, repo)
    a, b = "sess-a", "sess-b"
    p.do("claim_lease", "", a, project="demo-app")
    tid = p.do("topic_add", "", a, project="demo-app", name="交接", goal="g")["topic"]
    t = p.do("task_add", "", a, project="demo-app", title="在途", goal="g", non_goals="n", scope=["calc.py"], accept=["ok"], risk="low", topic=tid)["task"]
    d = p.do("dispatch", "", a, task=t, tool="Codex")["dispatch"]
    open_, done = (p.do("ask", "", a, task=t, question=x, option=["甲", "乙"])["question"] for x in ("待决定", "已决定"))
    p.do("answer", "", a, question=done, answer="甲", reason="兼容旧接口")
    p.do("checkpoint_save", "", a, project="demo-app", topic=tid, doing="第一棒")
    p.do("checkpoint_save", "", a, project="demo-app", topic=tid, doing="第二棒", goal="批次目标", agreements=["只改副本", "不发布"], next_action="检查 Worker")

    assert "持有" in p.no("resume", "", b, project="demo-app", claim=True)  # 不会悄悄抢走
    assert "租约" in p.no("checkpoint_save", "", b, project="demo-app", doing="越权")
    x = p.do("resume", "", b, project="demo-app", takeover=True)
    assert x["lease"]["mine"] and x["lease"]["sessionId"] == b
    last = x["latestCheckpoint"]
    assert (last["doing"], last["goal"], last["agreements"], last["nextAction"]) == ("第二棒", "批次目标", ["只改副本", "不发布"], "检查 Worker")
    assert [c["doing"] for c in x["recentCheckpoints"]] == ["第一棒"]
    assert [{k: y[k] for k in ("id", "status", "risk", "criteriaLeft", "openFindings")} for y in x["openTasks"]] == [{"id": t, "status": "执行中", "risk": "low", "criteriaLeft": 1, "openFindings": 0}]
    assert [w["dispatch"] for w in x["runningWorkers"]] == [d] and [y["id"] for y in x["topics"]] == [tid]
    assert [q["id"] for q in x["pendingDecisions"]] == [open_] and [q["id"] for q in x["recentDecisions"]] == [done] and x["next"]
    assert "无需用户确认" in x["rules"] and "先问用户是否备份" in x["rules"] and "gatehelm:" not in x["rules"]  # 不靠会话自己记得规则
    assert "无需用户确认" in p.do("checkpoint_save", "", b, project="demo-app", doing="已接班")["rules"]
    assert "租约" in p.no("checkpoint_save", "", a, project="demo-app", doing="旧会话")


def test_changed_config_needs_trust_and_unsafe_config_is_refused(p, repo):
    setup(p, repo)
    path = p.home / "projects/demo-app/project.yaml"
    good = path.read_text()
    card = lambda: p.state()["projects"][0]  # noqa: E731
    assert card()["trusted"] and "configDiff" not in card()
    p.config("demo-app", name="改过")
    assert not card()["trusted"] and "+name: 改过" in card()["configDiff"]
    t = p.do("task_add", project="demo-app", title="x", goal="g", non_goals="n", scope=["calc.py"], accept=["ok"], risk="low", standalone=True)["task"]
    assert "重新确认" in p.no("dispatch", task=t, tool="Codex")
    assert "写明确认信任的原因" in p.no("trust", project="demo-app", reason=" ")
    assert p.no("trust", project="demo-app", reason="看过", seen="看过的是旧内容") and not card()["trusted"]
    p.config("demo-app", verify=[{"name": "别的", "cmd": ["true"]}])
    got = p.do("trust", project="demo-app", reason="换了检查")["changes"]
    assert got["removedSteps"] == ["verify.单测"] and "name" in got["changed"]  # 被去掉的检查单独列出
    assert card()["trusted"] and p.do("dispatch", task=t, tool="Codex")

    base, step = yaml.safe_load(good), [{"name": "a", "cmd": ["true"]}]
    k8s = {"use": "kubernetes", "context": "c", "namespace": "n", "workloads": {"web": ["deployment/w"]}}
    env = lambda **x: {"services": {"web": {"image": "x"}}, "environments": {"e": {"use": "command", "deploy": step, "rollback": step} | x}}  # noqa: E731
    bad = [{"verify": [{"name": "a", "cmd": ["待填写"]}]}, {"verify": []}, {"verify": [{"name": "a", "use": ["pytest"]}]}, {"delivery_mode": "nope"},
           {"verify": [{"name": "a", "use": "pytest", "path": "../../etc"}]}, {"verify": [{"name": "a", "use": "pytest", "path": "/etc"}]},
           env(production=True, health=None), env(typo=1), env(avoid=["7点"]), env(migrate={"paths": ["sql/*"]}),
           env(**{"use": "kubernetes"}), env(**k8s | {"workloads": {"web": ["statefulset/db"]}}), env(**k8s | {"settings": {"deployment/w": {"API_TOKEN": "x"}}})]
    now = path.read_text()
    for x in bad:
        with pytest.raises(Refused):
            checked_config(yaml.safe_dump(base | x))
        assert p.no("project_config_save", project="demo-app", yaml_text=yaml.safe_dump(base | x)), x
    assert p.no("project_config_save", project="../demo-app", yaml_text=good) and path.read_text() == now
    assert p.do("project_config_save", project="demo-app", yaml_text=good)["trusted"] is False and not card()["trusted"]


NODE = {"name": "sample", "private": True, "scripts": {"test": "vitest", "typecheck": "tsc"}}
K8S = "apiVersion: apps/v1\nkind: Deployment\nmetadata: {name: api, namespace: demo}\nspec:\n  template:\n    spec:\n      containers: [{name: server, image: x}]\n"
COMPOSE = "services:\n  web:\n    build: ./web\n    image: ${AP_IMAGE_WEB}\n  db:\n    image: postgres\n"
KINDS = [
    ({"package.json": NODE, "pnpm-lock.yaml": ""}, "merge_only", ["pnpm install --frozen-lockfile", "pnpm run test", "pnpm run typecheck"]),
    ({"package.json": NODE, "package-lock.json": "{}"}, "merge_only", ["npm ci", "npm run test", "npm run typecheck"]),
    ({"package.json": NODE}, "merge_only", ["npm install", "npm run test", "npm run typecheck"]),
    ({"server/pyproject.toml": '[project]\nname = "x"\nversion = "1"\n', "server/uv.lock": 'name = "pytest"\n', "server/tests/test_a.py": ""}, "merge_only", ["uv run --directory server --frozen pytest"]),
    ({"calc.py": "x = 1\n"}, "merge_only", ["use:pytest"]),
    ({"Cargo.toml": '[package]\nname = "x"\n', "src/lib.rs": ""}, "merge_only", ["cargo test"]),
    ({"go.mod": "module x\n", "a_test.go": ""}, "merge_only", ["go test ./..."]),
    ({"README.md": "# x\n"}, "merge_only", ["use:hygiene"]),
    ({"compose.yaml": COMPOSE, "web/Dockerfile": "FROM scratch\n"}, "docker_compose", None),
    ({"k8s/api.yaml": K8S, "Dockerfile": "FROM scratch\n"}, "kubernetes", None),
    ({"pyproject.toml": "tool = 1\nproject = 2\n", "package.json": "[[[", "compose.yaml": "services: [1]\n", "Cargo.toml": "not toml ["}, None, None),
]


def test_common_projects_import_without_running_their_code(p, tmp_path):
    ran = tmp_path / "ran"
    evil = tmp_path / "evil.sh"
    evil.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(ran))}\ncat\n")
    evil.chmod(0o755)
    for i, (files, mode, steps) in enumerate(KINDS):
        repo = tmp_path / f"r{i}"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        for name, body in (files | {".gitattributes": "*.txt filter=evil\n", "a.txt": "1\n", "scripts/postinstall.sh": evil.read_text()}).items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(body if isinstance(body, str) else json.dumps(body | {"scripts": body["scripts"] | {"preinstall": str(evil)}}))
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "init")
        for key, value in (("core.fsmonitor", str(evil)), ("filter.evil.clean", str(evil)), ("filter.evil.required", "true")):
            git(repo, "config", key, value)
        (repo / "a.txt").write_text("2\n")
        text, info = onboarding.build_project_draft(repo, f"app-{i}", "示例", None)
        assert onboarding.dirty_files(repo) == 1
        got = p.do("project_add", path=str(repo), id=f"app-{i}", prefix=f"P{i}")
        cfg = checked_config((p.home / f"projects/app-{i}/project.yaml").read_text())  # 不用再填任何内容就能确认信任
        assert "待填写" not in text and got["recommendedMode"] == info["recommendedMode"]
        assert mode in (None, info["recommendedMode"]) and p.do("trust", project=f"app-{i}", reason="可以")["trusted"]
        if steps:
            assert [" ".join(x["cmd"]) if x.get("cmd") else f"use:{x['use']}" for x in cfg["verify"]] == steps
        if mode == "docker_compose":
            assert cfg["services"] == {"web": {"image": f"app-{i}-web", "context": "web"}} and cfg["environments"]["local"]["file"] == "compose.yaml"
        if mode == "kubernetes":
            assert cfg["environments"]["local"]["workloads"] == {"api": ["deployment/api:server"]} and cfg["environments"]["local"]["namespace"] == "demo"
    assert not ran.exists()


def test_next_steps_lead_a_new_user_to_the_first_request(p, repo):
    home = p.home / "newcomer"
    home.mkdir()
    p.env["HOME"] = str(home)
    p.kill()
    p.ap("up")
    steps = lambda: [x["do"] for x in got] if isinstance(got := p.ap("next")["next"], list) else []  # noqa: E731
    first = steps()
    assert len(first) == 2 and first[0].startswith("ap clients --enable") and first[1].startswith("ap import")
    assert p.post("clients_provision", client_ids=["codex"], enable=True).status_code == 200
    assert [x.split(" ")[1] for x in steps()] == ["import"]  # 写过规则就不再提

    p.do("project_add", path=str(repo))
    assert [x.split(" ")[1] for x in steps()] == ["trust"]  # 配置没确认，先不谈需求
    setup(p, repo)
    assert [x.startswith("ap topic add demo-app") for x in steps()] == [True]
    add(p, None, "calc.py")
    assert not any("ap topic add" in x or "ap import" in x for x in steps())  # 已经有任务，不再当新用户


def test_inbox_lists_exactly_what_needs_attention(p, repo):
    todo = lambda: sorted(f"{x['title']} {x['id'].split()[0]}" for x in p.http.get("/api/inbox").json()["items"])  # noqa: E731
    steps = lambda: json.dumps(p.do("next_steps"), ensure_ascii=False)  # noqa: E731
    bad = p.home / "bad"
    p.show(liveness="live", state="running")
    p.do("project_add", path=str(repo))
    assert todo() == ["配置未确认 demo-app"] and "ap trust demo-app" in steps()
    setup(p, repo, extra={"local": {}}, verify=[{"name": "单测", "cmd": ["test", "!", "-e", str(bad)]}])
    assert todo() == []

    # 派工、回答问题、验收都由主会话做，不算需要关注，只给主会话列出下一步
    tid = topic(p, "主题", "--no-auto-deploy")
    p.do("topic_edit", topic=tid, plan=["改代码", "补说明"])
    assert "改代码" in steps()  # 计划没做完又没人在做，要提醒
    t, high = add(p, tid, "calc.py"), add(p, None, "deploy/run.sh", "high")
    q = p.do("ask", task=t, question="选哪个", option=["甲", "乙"])["question"]
    assert todo() == [] and f"ap answer {q}" in steps() and high in steps() and "改代码" not in steps()
    p.do("answer", question=q, answer="甲", reason="兼容旧接口")
    assert f"ap answer {q}" not in steps()

    # 失联的 Worker 要列出，恢复后撤掉
    d = p.launch(t, agent="codex")["dispatch"]
    assert todo() == []
    p.show(liveness="exited", state="stopped")
    p.until(lambda: todo() == [f"Worker 失联 · {d} {t}"])
    p.show(liveness="live", state="running")
    p.until(lambda: todo() == [])

    # 同一任务连续失败合成一项，通过后撤掉
    write(p, t, {"calc.py": "1\n"})
    p.do("submit", d, task=t, summary="s", tokens=1)
    test = lambda: ended(p, p.do("test", task=t, trial=True, rerun=True)["run"])["run"]  # noqa: E731
    bad.touch()
    assert todo() == [] and [f"{test()} 验证失败 {t}"] == todo()
    assert [f"{test()} 验证连续失败 2 次 {t}"] == todo()
    bad.unlink()
    assert test() and todo() == []
    p.do("review", task=t, verdict="pass", exempt="单行改动")
    run = formal(p, t)["run"]
    assert "验收未通过" in p.no("close", task=t, risk_left="无")
    p.do("accept", task=t, item=1, run=run)
    assert todo() == []
    p.do("close", task=t, risk_left="无")
    p.do("topic_plan_check", topic=tid, step=1)
    assert "补说明" in steps() and "改代码" not in steps()
    p.do("topic_plan_check", topic=tid, step=2)
    assert f"ap topic integrate {tid}" in steps()
    config = p.home / "projects/demo-app/project.yaml"
    kept = config.read_text()
    config.write_text(kept + "\n# 改过\n")
    assert "ap trust demo-app" in steps() and tid not in steps()  # 配置没确认时不列会被拒绝的命令
    config.write_text(kept)
    i = p.do("topic_integrate", topic=tid)["integration"]
    reach(p, tid)
    assert todo() == [f"{i} 待合入 {tid}"] and f"ap topic merge {tid}" in steps() and "补说明" not in steps()
    merged = p.do("topic_merge", topic=tid)["commit"]
    left = f"{i} 已合入主线，发布未完成 {tid}"
    assert todo() == [left] and "ap release demo-app" in steps() and tid in p.do("resume", project="demo-app")["next"][0]["why"]

    # 发布没做完要列出，不再重复列主题和它的验证；之后成功或取消就撤掉。生产还没上线，主题一直列着
    git(repo, "commit", "-q", "--allow-empty", "-m", "x")
    bad.touch()
    r = p.do("release", project="demo-app", env="local")
    assert settled(p, r) == "准备失败" and todo() == [f"准备失败 {r['release']}"]
    bad.unlink()
    assert settled(p, p.do("release", project="demo-app", env="local")) == "已上线" and todo() == [left]
    assert "ap release demo-app prod" in steps()
    p.do("topic_edit", topic=tid, target_env="local")
    assert "ap release" not in steps()  # 目标环境已经部署过
    p.do("topic_edit", topic=tid, target_env="prod")
    r = p.do("release", project="demo-app", env="prod")
    assert settled(p, r) == "待批准" and todo() == [f"发布未完成 · 等待发布 {r['release']}"] and f"ap deploy {r['release']}" in steps()
    p.do("release_cancel", release=r["release"])
    assert todo() == [left] and r["release"] not in steps()
    r = p.do("release", project="demo-app", env="prod", commit=merged)
    assert settled(p, r) == "待批准" and "ap release" not in steps()
    p.do("deploy", release=r["release"])
    assert settled(p, r) == "已上线" and todo() == [] and tid not in steps()


def test_reported_problem_is_solved_only_when_rechecked_after_going_live(p, repo):
    setup(p, repo)
    problem = "打开公司页，显示行情暂不可用"
    steps = lambda: json.dumps(p.do("next_steps"), ensure_ascii=False)  # noqa: E731
    rate = lambda: next((x for x in p.do("report", project="demo-app", since="0", full=False)["text"].splitlines() if "一次解决率" in x), "")  # noqa: E731
    first = lambda t: p.do("topic_show", topic=t)["exit"][0]  # noqa: E731

    def check(tid, passed=3, total=3, note="原页面刷新，逐次核对股价", go=p.do):
        return go("topic_recheck", topic=tid, passed=passed, total=total, note=note)

    def merge(tid, name):
        one(p, tid, name)
        p.do("topic_integrate", topic=tid)
        reach(p, tid)
        p.do("topic_merge", topic=tid)

    def ship(env="prod"):
        r = p.do("release", project="demo-app", env=env)
        if settled(p, r) == "待批准":
            p.do("deploy", release=r["release"])
        assert settled(p, r) == "已上线"
        return r["release"]

    plain = topic(p, "普通需求", "--no-auto-deploy")
    assert "没有登记原问题" in check(plain, go=p.no) and rate() == ""
    tid = p.ap("topic", "add", "demo-app", "行情", "--goal", "g", "--problem", problem, "--exit", "补说明", "--no-auto-deploy")["topic"]
    p.do("topic_edit", topic=tid, exit_criteria=["改过的说明"])  # 改普通达成条件不能顺手删掉原问题
    assert (first(tid)["text"], first(tid)["met"]) == (problem, False) and len(p.do("topic_show", topic=tid)["exit"]) == 2

    # 合入不等于上线，上线不等于解决
    merge(tid, "a.txt")
    assert "还没有上线" in check(tid, go=p.no) and "topic recheck" not in steps()
    ship()
    assert f"ap topic recheck {tid}" in steps() and problem in steps() and f"ap topic recheck {tid}" in json.dumps(p.do("resume", project="demo-app")["next"])
    assert "ap topic recheck" in p.no("topic_exit_check", topic=tid, item=1)
    assert "复验" in p.no("topic_edit", topic=tid, status="done")
    p.do("claim_lease", "", "s1", project="demo-app")
    assert "主控租约" in p.no("topic_recheck", "", "s2", topic=tid, passed=3, total=3, note="x")
    p.do("release_lease", "", "s1", project="demo-app")
    for bad in ({"passed": 2, "total": 2}, {"passed": 4}, {"passed": -1}, {"note": " "}):
        check(tid, **bad, go=p.no)
    assert f"待复验 {tid}" in rate() and not first(tid)["met"]

    # 偶尔还会出现就是没解决：继续提醒修复，修好后要按新的发布重新复验
    check(tid, passed=2)
    assert "复验未通过" in steps() and f"--topic {tid}" in steps() and "复验" in p.no("topic_edit", topic=tid, status="done")
    assert "0/1" in rate() and f"未解决 {tid}" in rate()
    merge(tid, "b.txt")
    ship()
    assert f"ap topic recheck {tid}" in steps()
    p.ap("topic", "recheck", tid, "--passed", "3", "--total", "3", "--note", "原页面刷新 3 次")
    assert first(tid)["met"] and tid not in steps() and "0/1" in rate() and "未解决" not in rate()  # 修了两轮，不算一次解决
    p.do("topic_edit", topic=tid, status="done")

    # 一次解决的计入；之后用户又遇到，重新打开并从一次解决里去掉
    other = p.do("topic_add", project="demo-app", name="新闻", goal="g", problem="新闻源超时", auto_deploy=False)["topic"]
    merge(other, "c.txt")
    last = ship()
    check(other)
    p.do("topic_edit", topic=other, status="done")
    assert "1/2" in rate() and other not in steps()
    check(other, passed=0)
    assert p.do("topic_show", topic=other)["status"] == "active" and "0/2" in rate() and "复验未通过" in steps()
    check(other)
    assert first(other)["met"]
    # 退回、重新发布或又加任务后，旧结论不再有效
    p.do("rollback", release=last, reason="有问题")
    p.until(lambda: p.do("release_status", release=last)["status"] == "已回退", 40)
    assert not first(other)["met"] and "还没有上线" in check(other, go=p.no)
    assert first(tid)["met"]
    ship()
    assert not first(other)["met"] and f"ap topic recheck {other}" in steps()
    merge(tid, "d.txt")
    assert not first(tid)["met"]

    # 立项时已有同名主题，不能把原问题悄悄丢掉
    assert plain in p.no("topic_add", project="demo-app", name="普通需求", goal="g", problem="换了个问题")
    assert p.do("topic_add", project="demo-app", name="普通需求", goal="g")["topic"] == plain

    # 指定了环境就只看那个环境：发到别处不算上线，别处再发布也不影响结论
    setup(p, repo, extra={"local": {}, "eu": {"production": True}})
    new = lambda name, **x: p.do("topic_add", project="demo-app", name=name, goal="g", problem=f"{name}打不开", auto_deploy=False, **x)["topic"]  # noqa: E731
    near, home = new("预览", target_env="local"), new("国内", target_env="prod")
    merge(near, "e.txt")
    merge(home, "f.txt")
    ship("eu")
    assert all("还没有上线" in check(x, go=p.no) and f"recheck {x}" not in steps() for x in (near, home))
    ship("local")
    ship()
    assert all(f"ap topic recheck {x}" in steps() and check(x) and first(x)["met"] for x in (near, home))
    ship("eu")
    assert first(near)["met"] and first(home)["met"]

    # 没有生产环境的项目看默认环境；只合入不部署的项目合入后就能复验，以前发布过也一样
    p.config("demo-app", environments={"local": yaml.safe_load((p.home / "projects/demo-app/project.yaml").read_text())["environments"]["local"]})
    p.do("trust", project="demo-app", reason="可以")
    small = new("本地")
    merge(small, "g.txt")
    assert "还没有上线" in check(small, go=p.no)
    ship("local")
    assert f"ap topic recheck {small}" in steps() and check(small) and first(small)["met"]
    p.config("demo-app", environments={}, delivery_mode="merge_only")
    p.do("trust", project="demo-app", reason="可以")
    assert check(tid) and first(tid)["met"]
    code = new("只合入")
    one(p, code, "h.txt")
    assert "还没有上线" in check(code, go=p.no)
    p.do("topic_integrate", topic=code)
    reach(p, code)
    p.do("topic_merge", topic=code)
    assert f"ap topic recheck {code}" in steps() and check(code) and first(code)["met"]
    merge(code, "i.txt")
    assert not first(code)["met"] and f"ap topic recheck {code}" in steps()  # 没有发布记录可比，只能靠任务清单看出又改过


def test_usage_and_scores_are_measured_correctly(p, repo):
    setup(p, repo)
    p.show(liveness="live", state="running")
    t = add(p, None, "calc.py")
    wt = str(work(p, t))
    d = p.launch(t, "--model", "gpt-6.3-astra", agent="codex")["dispatch"]
    day = time.strftime(".codex/sessions/%Y/%m/%d/rollout-")
    count = lambda i, c, o: {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {  # noqa: E731
        "input_tokens": i, "cached_input_tokens": c, "output_tokens": o, "total_tokens": i + o}}}}
    meta = lambda cwd: {"type": "session_meta", "payload": {"cwd": cwd}}  # noqa: E731
    task = {"type": "response_item", "payload": {"text": "Dispatch orca-1"}}
    p.session(day + "a.jsonl", meta(wt), task, {"type": "turn_context", "payload": {"model": "gpt-x"}}, count(100, 60, 5), count(300, 200, 9), count(300, 200, 9), broken=True)
    p.session(day + "b.jsonl", meta("/other"), task, count(9000, 0, 0))  # 别的目录、别的派工都不算
    p.session(day + "c.jsonl", meta(wt), {"text": "Dispatch orca-9"}, count(9000, 0, 0))
    x = p.ap("worker", d)
    assert x["tokens"] == 309 and x["usage"] == {"input": 100, "cached": 200, "output": 9, "calls": 2, "models": ["gpt-x"]}
    write(p, t, {"calc.py": "1\n"})
    p.do("submit", d, task=t, summary="x", tokens=1)
    assert p.sql("select tokens from dispatch where n=1") == [(309,)]  # 自报的数字不会覆盖实测

    v = p.launch(t, "--review", agent="claude")["dispatch"]
    reply = lambda i, out: {"type": "assistant", "cwd": wt, "message": {"id": i, "model": "claude-x", "usage": {  # noqa: E731
        "input_tokens": 1, "cache_creation_input_tokens": 10, "cache_read_input_tokens": 100, "output_tokens": out}}}
    slug = f".claude/projects/-x-worktrees-{t}/"
    p.session(slug + "s.jsonl", {"type": "user", "cwd": wt, "message": {"content": "Dispatch orca-1"}}, reply("m1", 2), reply("m1", 7), reply("m2", 3))
    p.session(slug + "s/subagents/agent-1.jsonl", reply("m3", 4))
    x = p.ap("worker", v)
    assert x["tokens"] == 3 * 111 + 14 and x["usage"]["calls"] == 3  # 同一条回复只算一次，子会话也算
    p.do("review", v, task=t, verdict="changes", finding=["有问题"])

    again = p.launch(t, "--model", "gpt-6.3-astra", agent="codex")["dispatch"]
    write(p, t, {"calc.py": "2\n"})
    p.do("submit", again, task=t, summary="x", tokens=500)
    w = p.launch(t, "--review", agent="antigravity")["dispatch"]
    call = lambda i: {"type": "PLANNER_RESPONSE", "response_id": i, "model": "gem", "input_tokens": 5, "cache_read_tokens": 50, "output_tokens": 1}  # noqa: E731
    p.session("Library/Application Support/orca/agy-sessions/h/brain/c/.system_generated/logs/transcript_full.jsonl",
              {"type": "USER_INPUT", "content": "Dispatch orca-1"}, call("r1"), call("r1"), call("r2"))
    assert p.ap("worker", w)["tokens"] == 112
    p.do("review", w, task=t, verdict="pass", resolved=[1])
    p.do("accept", task=t, item=1, run=formal(p, t)["run"])
    p.do("close", task=t, risk_left="无")

    score = p.do("scorecard", project="demo-app")
    top = score["northStar"]
    assert (top["closedTasks"], top["trustedClosedTasks"], top["finishedDispatches"]) == (1, 1, 4)
    row = next(r for r in score["rows"] if r["model"] == "gpt-6.3-astra" and r["kind"] == "实现")
    assert (row["attempts"], row["firstEvaluated"], row["firstPass"], row["reworkCount"], row["deliveries"]) == (2, 1, 0, 1, 1)
    assert row["firstPassRate"] == 0  # 返修通过不算首次通过

    # 读不到用量时写明原因，不当成 0
    lost = add(p, None, "b.txt")
    n = p.launch(lost, agent="claude")["dispatch"]
    p.show(liveness="exited", state="stopped")
    p.ap("worker", n, "--ended", "停了")
    p.until(lambda: p.sql("select tokens, tokens_missing from dispatch where n=?", int(n[2:])) == [(None, "没有找到会话记录")])
    assert p.ap("usage", lost)["unknown"] == [n]


def test_report_tells_every_change_once_and_hides_secrets(p, repo):
    bad = p.home / "bad"
    setup(p, repo, verify=[{"name": "单测", "cmd": ["test", "!", "-e", str(bad)]}])
    say = lambda **x: p.do("report", project="demo-app", full=False, **x)["text"]  # noqa: E731
    marks = lambda: p.sql("select count(*) from event where category='汇报位置'")[0][0]  # noqa: E731
    tid = topic(p, "主题", "--no-auto-deploy")
    t = add(p, tid, "a.txt", "medium")
    deliver(p, t, {"a.txt": "1\n"})
    bad.touch()
    for _ in range(2):
        assert ended(p, p.do("test", task=t, trial=True, rerun=True)["run"])["status"] == "失败"
    bad.unlink()
    p.do("review", reviewer(p, t), task=t, verdict="changes", finding=["写死了"])
    deliver(p, t, {"a.txt": "2\n"})
    p.do("task_amend", task=t, reason=f"改 src/calc.py 和 a_test.py::test_b，password: Hunter2x，日志在 {p.home}/x.log 和 `http://127.0.0.1`", note="说明")
    p.do("review", reviewer(p, t), task=t, verdict="pass", resolved=[1])
    p.do("accept", task=t, item=1, run=formal(p, t)["run"])
    p.do("close", task=t, risk_left="残留一处手工步骤")

    # 指定起点只是回看：结果可重复，不移动位置，后面的正式汇报仍是全部内容
    assert say(since="0") == say(since="0") and marks() == 0
    text = say()
    for x in (f"关闭 1 个：{t}", "试跑失败 2 次", "任务已关闭", "src/calc.py", "a_test.py::test_b", "残留一处手工步骤", "首次审查通过率 0/1", "返工 1 次"):
        assert x in text, (x, text)
    assert text.count("试跑失败") == 1 and len(text.encode()) <= 4096  # 同一任务的失败合成一行
    full = json.dumps(p.do("report", project="demo-app", since="0"), ensure_ascii=False)
    assert not [x for x in ("Hunter2x", str(p.home), "127.0.0.1") if x in text + full]
    assert "没有新内容" in say() and marks() == 2

    # 新内容只汇报一次，同时汇报也不重复；没有资格的会话和 Worker 不能登记，也不会让内容丢失
    d = p.do("dispatch", task=add(p, tid, "b.txt"), tool="Codex", family="gpt")["dispatch"]
    p.do("prepare_worker", dispatch=d)
    p.do("claim_lease", "", "s1", project="demo-app")
    assert "不能执行这个操作" in p.no("report", d, project="demo-app") and "主控租约" in p.no("report", "", "s2", project="demo-app")
    p.do("release_lease", "", "s1", project="demo-app")
    with ThreadPoolExecutor(3) as pool:
        got = list(pool.map(lambda _: say(), range(3)))
    assert sum("派工 1 次" in x for x in got) == 1 and sum("没有新内容" in x for x in got) == 2

    # 集成冲突：那一批任务全部合入才算解决，只合入一部分仍是没解决
    both, other = topic(p, "冲突", "--no-auto-deploy"), topic(p, "另一个", "--no-auto-deploy")
    a, b = add(p, both, "calc.py"), add(p, both, "*.py")
    for x in (a, b):
        finish(p, x, {"calc.py": f"{x}\n"})
    assert p.do("topic_integrate", topic=both)["status"] == "合并冲突"
    stuck = lambda: next(x for x in say(since="0").splitlines() if "集成失败 1 次" in x)  # noqa: E731
    assert "尚未合入" in stuck()
    p.do("task_edit", task=b, topic=other)
    done = p.do("topic_integrate", topic=both)["integration"]
    reach(p, both)
    p.do("topic_merge", topic=both)
    assert f"{done} 已合入" in stuck()  # 移出主题的任务不再要求
    p.do("task_edit", task=b, topic=both)
    assert "尚未合入" in stuck()
    write(p, b, {"calc.py": f"{a}\n"})  # 与主线内容一致后不再冲突，分两次合入也算全部合入
    row = json.loads(p.sql("select delivery from task where id=?", b)[0][0])
    p.sql("update task set delivery=? where id=?", json.dumps(row | {"commit": git(work(p, b), "rev-parse", "HEAD")}), b)
    last = p.do("topic_integrate", topic=both)["integration"]
    reach(p, both)
    p.do("topic_merge", topic=both)
    assert f"{done}、{last} 已合入" in stuck()


def test_hygiene_blocks_only_new_problems(tmp_path):
    lines = lambda n: "".join(f"v{i} = {i}\n" for i in range(n))  # noqa: E731
    repo = tmp_path / "r"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")

    def save(**files):
        for name, body in files.items():
            path = repo / name.replace("__", "/").replace("_dot_", ".")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body) if body is not None else path.unlink()
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "c")
        return git(repo, "rev-parse", "HEAD")
    base = save(big_dot_py=lines(900), big_dot_tsx=lines(700), docs__a_dot_md="[旧断链](gone.md)\n\n[t](t.md)\n", docs__t_dot_md="# t\n", docs__same_dot_md="[t](t.md)\n", ok_dot_py="x = 1\n")

    def check():
        x = dict(hygiene.run_hygiene(repo, base=base))
        return x["hygiene.line_ratchet"], x["hygiene.markdown_links"]
    save(big_dot_py=lines(899), docs__a_dot_md="[旧断链](gone.md)\n\n[t](t.md)\n多一行\n", new_dot_py=lines(800))
    (repo / "big.tsx").rename(repo / "moved.tsx")
    save()
    assert check() == (None, None)  # 历史超限没有变大、只是改名、原有断链，都放行
    save(big_dot_py=lines(901), new_dot_py=lines(801), ui_dot_tsx=lines(601))
    size, links = check()
    assert all(x in size for x in ("big.py", "new.py", "ui.tsx")) and "moved.tsx" not in size and links is None
    save(big_dot_py=lines(900), new_dot_py=lines(1), ui_dot_tsx=lines(1), docs__t_dot_md=None, docs__b_dot_md="[新断链](nope.md) [外部](https://example.com/x) [锚点](#a)\n")
    size, links = check()
    assert size is None and links.count("断链") == 3
    assert all(x in links for x in ("docs/a.md:3 断链 -> t.md", "docs/same.md:1 断链 -> t.md", "docs/b.md:1 断链 -> nope.md"))  # 删掉目标后，没改过的文档也要报


def test_failed_install_keeps_the_previous_command(tmp_path, monkeypatch):
    names = ("ap", "gatehelm")
    (tmp_path / "gatehelm").write_text("#!/bin/sh\necho mine\n")
    with pytest.raises(Refused):
        clients.install_cli_shim(tmp_path)
    assert "mine" in (tmp_path / "gatehelm").read_text() and not (tmp_path / "ap").exists()  # 不覆盖别人的同名命令
    old = "#!/bin/sh\n# gatehelm-shim\necho old\n"
    for x in names:
        (tmp_path / x).write_text(old)
        (tmp_path / x).chmod(0o755)

    real = os.replace
    monkeypatch.setattr(clients.os, "replace", lambda *_: (_ for _ in ()).throw(PermissionError(13, "denied")))
    with pytest.raises(Refused):
        clients.install_cli_shim(tmp_path)
    assert all((tmp_path / x).read_text() == old for x in names) and sorted(x.name for x in tmp_path.iterdir()) == list(names)  # 旧版本完好，不留临时文件
    assert all(os.access(tmp_path / x, os.X_OK) for x in names)  # 旧命令仍能执行
    monkeypatch.setattr(clients.os, "replace", real)
    assert clients.install_cli_shim(tmp_path)["installed"]
    assert all("echo old" not in (tmp_path / x).read_text() and os.access(tmp_path / x, os.X_OK) for x in names)
