"""部署流水线。规则用命令目标测试；Docker 和 K8s 用真实环境，资源都是临时建立的。"""
import json
import os
import shutil
import socket
import subprocess
import uuid
from datetime import datetime, timedelta

import httpx
import pytest
from conftest import GOOD, fix, git, start

OK = "def add(a, b):\n    return a + b\n"


def sh_step(name, script):
    return {"name": name, "cmd": ["sh", "-c", script]}


def setup_repo(p, repo, tmp_path, **envs):
    """项目的部署就是把提交号写进一个文件，方便核对现网到底是哪个版本。"""
    (repo / "calc.py").write_text(OK)
    git(repo, "commit", "-qam", "base")
    p.ap("import", repo)
    p.tests("demo-app", "unit/test_calc.py", GOOD)
    live = tmp_path / "live"
    base = {"use": "command", "health": {"cmd": ["sh", "-c", f"! grep -q bad {live}-$AP_ENV"], "wait_s": 1}, "baseline": git(repo, "rev-parse", "HEAD"),
            "deploy": [sh_step("写入", f"echo $AP_COMMIT > {live}-$AP_ENV")], "rollback": [sh_step("恢复", f"echo $AP_PREVIOUS_COMMIT > {live}-$AP_ENV")]}
    p.config("demo-app", environments={k: base | v for k, v in (envs or {"prod": {"production": True}}).items()})
    p.ap("trust", "demo-app", "--quote", "可以")
    return lambda env="prod": (tmp_path / f"live-{env}").read_text().strip() if (tmp_path / f"live-{env}").exists() else None


def change(repo, text="# x\n"):
    (repo / "calc.py").write_text(OK + text)
    git(repo, "commit", "-qam", "change")
    return git(repo, "rev-parse", "HEAD")


def rel(p, n):
    return next(r for r in p.state()["releases"] if r["id"] == n)


def test_production_needs_user_then_rollback(p, repo, tmp_path):
    live = setup_repo(p, repo, tmp_path)
    base, new = git(repo, "rev-parse", "HEAD"), change(repo)
    r = p.ap("release", "demo-app", "prod")
    got = p.ap("rel", r["release"], "--wait")
    assert got["status"] == "待批准" and got["rollback_to"] == base[:7] and live() is None
    assert [c["state"] for c in rel(p, r["release"])["checks"]] == ["pass", "pass"]
    assert httpx.get(p.url + "/api/inbox", trust_env=False).json()["items"][0]["title"] == "可以部署"
    assert "等待批准" in p.ap("next")["next"][0]["wait_user"]
    # 主会话不能代批，也不能同时准备第二个
    agent = httpx.post(p.url + "/api/do/deploy", json={"release": r["release"]}, trust_env=False, headers={"Authorization": f"Bearer {(p.home / 'data/token').read_text()}"})
    assert agent.status_code == 409 and "只能由用户" in agent.json()["error"]
    assert "一次只能有一个部署" in p.ap("release", "demo-app", "prod", code=2)["missing"][0]
    assert p.web("deploy", release=r["release"]).status_code == 200
    assert p.ap("rel", r["release"], "--wait")["status"] == "已上线" and live() == new
    assert p.web("deploy", release=r["release"]).status_code == 409
    # 第二次部署复用测试结果以外的内容，退回后回到上一个版本
    newer = change(repo, "# y\n")
    r2 = p.ap("release", "demo-app", "prod")
    p.ap("rel", r2["release"], "--wait")
    p.web("deploy", release=r2["release"])
    assert p.ap("rel", r2["release"], "--wait")["status"] == "已上线" and live() == newer
    assert rel(p, r["release"])["status"] == "已取代"
    assert "只能由用户" in p.ap("rollback", r2["release"], "--reason", "x", code=2)["error"]
    assert p.web("rollback", release=r["release"], reason="x").status_code == 409  # 不是当前版本
    p.web("rollback", release=r2["release"], reason="有问题")
    assert p.ap("rel", r2["release"], "--wait")["status"] == "已回退" and live() == new
    assert rel(p, r["release"])["status"] == "已上线"
    assert any("有问题" in e["text"] and e["source"] == "user" for e in p.state()["events"])


def test_failed_health_rolls_back(p, repo, tmp_path):
    live = setup_repo(p, repo, tmp_path, prod={"production": True, "deploy": [sh_step("写入", f"echo bad > {tmp_path}/live-prod")]})
    base = git(repo, "rev-parse", "HEAD")
    r = p.ap("release", "demo-app", "prod")["release"]
    p.ap("rel", r, "--wait")
    p.web("deploy", release=r)
    got = p.ap("rel", r, "--wait")
    assert got["status"] == "已回退" and "健康检查没有通过" in json.dumps(got["failures"], ensure_ascii=False) and live() == base
    assert not [e for e in p.state()["environments"] if e["version"]]


def test_failed_backup_leaves_live_untouched(p, repo, tmp_path):
    live = setup_repo(p, repo, tmp_path, prod={"production": True, "before": [sh_step("备份数据", "exit 3")]})
    r = p.ap("release", "demo-app", "prod")["release"]
    p.ap("rel", r, "--wait")
    p.web("deploy", release=r)
    assert p.ap("rel", r, "--wait", code=1)["status"] == "部署失败" and live() is None
    assert any("现网没有改动" in e["text"] for e in p.state()["events"])


def test_staging_first_then_same_images(p, repo, tmp_path):
    live = setup_repo(p, repo, tmp_path, staging={}, prod={"production": True, "after": "staging"})
    assert "staging 环境部署成功" in p.ap("release", "demo-app", "prod", code=2)["missing"][0]
    r = p.ap("release", "demo-app", "staging")["release"]
    assert p.ap("rel", r, "--wait")["status"] == "已上线" and live("staging")
    r = p.ap("release", "demo-app", "prod")
    assert p.ap("rel", r["release"], "--wait")["status"] == "待批准"
    assert [c["name"] for c in rel(p, r["release"])["checks"]] == ["检查部署目标"]  # 同一提交不重复测试


def test_gates(p, repo, tmp_path):
    now = datetime.now()
    window = f"{now - timedelta(minutes=5):%H:%M}-{now + timedelta(minutes=30):%H:%M}"
    live = setup_repo(p, repo, tmp_path, prod={"production": True, "avoid": [window]}, nobase={"baseline": None})
    git(repo, "checkout", "-qb", "side")
    side = change(repo)
    git(repo, "checkout", "-q", "main")
    p.ap("release", "demo-app", "prod", "--commit", side, code=2)
    git(repo, "merge", "-q", "side")
    assert "baseline" in p.ap("release", "demo-app", "nobase", code=2)["missing"][0]
    r = p.ap("release", "demo-app", "prod")["release"]
    p.ap("rel", r, "--wait")
    assert "不允许部署的时间段" in p.web("deploy", release=r).json()["error"]
    p.config("demo-app", name="改过")
    p.ap("trust", "demo-app", "--quote", "可以")
    assert "配置改过" in p.web("deploy", release=r).json()["error"] and live() is None
    assert p.web("release_cancel", release=r).json()["status"] == "已取消"


def test_blocked_paths(p, repo, tmp_path):
    setup_repo(p, repo, tmp_path, prod={"production": True, "block_paths": ["sql/**"]})
    change(repo)
    p.ap("release", "demo-app", "prod")
    (repo / "sql").mkdir()
    (repo / "sql/001.sql").write_text("select 1;")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "迁移")
    assert any("sql/001.sql" in m for m in p.ap("release", "demo-app", "prod", code=2)["missing"])


def test_main_session_approves_when_user_configured_it(p, repo, tmp_path):
    live = setup_repo(p, repo, tmp_path, prod={"production": True, "approve": "agent", "block_paths": ["k8s/**"]})
    r = p.ap("release", "demo-app", "prod")
    assert r["approver"] == "主会话" and p.ap("rel", r["release"], "--wait")["next"].startswith("ap deploy")
    assert p.ap("cancel", r["release"])["status"] == "已取消"  # 由主会话批准的，主会话可以取消
    r = p.ap("release", "demo-app", "prod")
    p.ap("rel", r["release"], "--wait")
    assert p.state()["environments"][0]["approve"] == "agent"
    assert httpx.get(p.url + "/api/inbox", trust_env=False).json()["items"] == []  # 不打扰用户
    assert p.ap("next")["next"][0]["do"] == f"ap deploy {r['release']} --wait"
    assert p.ap("deploy", r["release"], "--wait")["status"] == "已上线" and live() == git(repo, "rev-parse", "HEAD")
    assert any("批准部署" in e["text"] and e["source"] != "user" for e in p.state()["events"])
    assert p.ap("rollback", r["release"], "--reason", "演练")["run"]
    assert p.ap("rel", r["release"], "--wait")["status"] == "已回退"
    # 不能自动部署的文件：说明怎么处理后可以继续，但改由用户批准
    (repo / "k8s").mkdir()
    (repo / "k8s/a.yaml").write_text("a")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "清单")
    assert "--handled" in p.ap("release", "demo-app", "prod", code=2)["missing"][0]
    r = p.ap("release", "demo-app", "prod", "--handled", "已手工应用")
    assert r["approver"] == "用户" and p.ap("rel", r["release"], "--wait")["status"] == "待批准"
    assert "只能由用户" in p.ap("deploy", r["release"], code=2)["error"]
    assert "人工处理：已手工应用" in rel(p, r["release"])["note"]


def test_migration_needs_user_and_runs_in_order(p, repo, tmp_path):
    steps = tmp_path / "steps"
    mark = lambda x: sh_step(x, f"echo {x} >> {steps}")  # noqa: E731
    live = setup_repo(p, repo, tmp_path, prod={"production": True, "approve": "agent", "migrate": {"paths": ["sql/*.sql"], "before": [mark("backup")], "run": [mark("migrate")]},
                                               "deploy": [sh_step("写入", f"echo deploy >> {steps}; test ! -e {tmp_path}/fail && echo $AP_COMMIT > {tmp_path}/live-prod")]})
    r = p.ap("release", "demo-app", "prod")
    assert "migrations" not in r
    p.ap("rel", r["release"], "--wait")
    assert p.ap("deploy", r["release"], "--wait")["status"] == "已上线" and steps.read_text().split() == ["deploy"]
    good = live()

    def migration(name):
        (repo / "sql/rollback").mkdir(parents=True, exist_ok=True)
        (repo / f"sql/{name}.sql").write_text("select 1;")
        (repo / f"sql/rollback/{name}.sql").write_text("select 1;")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", name)
        steps.unlink(missing_ok=True)
        r = p.ap("release", "demo-app", "prod")
        assert r["migrations"] == [f"sql/{name}.sql"] and r["approver"] == "用户"
        assert p.ap("rel", r["release"], "--wait")["status"] == "待批准"
        assert "包含数据库迁移" in p.ap("deploy", r["release"], code=2)["error"]
        assert p.web("deploy", release=r["release"]).status_code == 200
        return p.ap("rel", r["release"], "--wait")["status"]
    (tmp_path / "fail").touch()
    assert migration("001") == "已回退" and live() == good and steps.read_text().split() == ["backup", "migrate", "deploy"]
    assert any("数据库改动保留" in e["text"] for e in p.state()["events"])
    (tmp_path / "fail").unlink()
    git(repo, "rm", "-q", "sql/001.sql")
    git(repo, "commit", "-qm", "换一个")
    assert migration("002") == "已上线" and live() == git(repo, "rev-parse", "HEAD")


def test_only_changed_services_are_selected(p, repo, tmp_path):
    """服务写明 paths 后，只准备和现网相比有改动的服务。构建本身在这里一定失败，不需要 Docker。"""
    setup_repo(p, repo, tmp_path, prod={"production": True, "approve": "agent"})
    stop = [sh_step("停", "exit 1")]
    p.config("demo-app", services={"api": {"image": "ap-a", "paths": ["calc.py"], "prepare": stop}, "web": {"image": "ap-b", "paths": ["web/**"], "prepare": stop}})
    p.ap("trust", "demo-app", "--quote", "可以")
    assert "已经是最新" in p.ap("release", "demo-app", "prod", code=2)["error"]
    change(repo)
    r = p.ap("release", "demo-app", "prod")
    assert r["services"] == ["api"]
    p.ap("rel", r["release"], "--wait", code=1)
    r = p.ap("release", "demo-app", "prod", "--service", "web")
    assert r["services"] == ["web"] and r["not_included"] == ["api"] and r["tests_reused"]
    p.ap("rel", r["release"], "--wait", code=1)
    # 只改部署配置时，测试结果仍然有效
    p.config("demo-app", name="改过")
    p.ap("trust", "demo-app", "--quote", "可以")
    assert p.ap("release", "demo-app", "prod")["tests_reused"]


def test_user_click_deploys_without_second_approval(p, repo, tmp_path):
    """网页上点部署：先预览，确认后测试、构建、部署一次完成。主会话没有授权时不能这样做。"""
    live = setup_repo(p, repo, tmp_path)
    assert p.state()["environments"][0]["approve"] == "user"  # 没写 approve 时按用户批准
    new = change(repo)
    x = p.web("release_preview", project="demo-app", env="prod").json()
    assert x["commit"] == new and not x["missing"] and x["tests_reused"] is None
    r = p.ap("release", "demo-app", "prod", "--deploy")["release"]
    assert p.ap("rel", r, "--wait")["status"] == "待批准"
    assert "只能由用户取消" in p.ap("cancel", r, code=2)["error"]  # 等用户批准的，主会话不能取消后重发
    assert p.web("release_cancel", release=r).json()["status"] == "已取消"
    r = p.web("release", project="demo-app", env="prod", commit=new, auto=True).json()
    assert r["approver"] == "已批准" and r["tests_reused"]
    assert p.until(lambda: rel(p, r["release"])["status"] == "已上线") and live() == new
    assert any("批准部署" in e["text"] and "准备好后直接部署" in e["text"] and e["source"] == "user" for e in p.state()["events"])
    env = p.until(lambda: (e := p.state()["environments"][0])["services"] and e["services"][0]["commit"] == new[:7] and e)
    assert env["services"][0]["whole"] and env["services"][0]["managed"]
    # 准备期间配置改过，不能直接部署
    newer = change(repo, "# z\n")
    p.tests("demo-app", "unit/test_slow.py", "import time\ndef test_a():\n    time.sleep(3)\n")
    r = p.web("release", project="demo-app", env="prod", commit=newer, auto=True).json()["release"]
    p.config("demo-app", name="改过")
    p.until(lambda: rel(p, r)["status"] == "待批准", 20)
    assert live() == new and any("改过" in e["text"] and "等你批准" in e["text"] for e in p.state()["events"])


def test_finished_step_log_is_readable_while_running(p, repo, tmp_path):
    setup_repo(p, repo, tmp_path, prod={"production": True, "approve": "agent", "before": [sh_step("备份", "echo 备份完成")], "deploy": [sh_step("写入", f"sleep 4; echo $AP_COMMIT > {tmp_path}/live-prod")]})
    r = p.ap("release", "demo-app", "prod", "--deploy")["release"]
    run = p.until(lambda: next((x for x in p.state()["runs"] if x["kind"] == "发布 · 部署" and any(s["name"] == "写入" and s["state"] == "running" for s in x["steps"])), None), 20)
    i = next(i for i, s in enumerate(run["steps"]) if s["name"] == "备份")
    get = lambda step: httpx.get(f"{p.url}/api/runs/{run['id']}/log?step={step}", trust_env=False).json()  # noqa: E731
    assert get(i)["step"] == "备份" and "备份完成" in get(i)["text"] and get(99)["text"] == ""
    assert p.ap("rel", r, "--wait")["status"] == "已上线"
    done = next(x for x in p.state()["runs"] if x["id"] == run["id"])
    assert any(a["step"] == i and "备份" in a["name"] for a in done["artifacts"])


def test_unfinished_task_blocks_production(p, repo):
    t = start(p, repo)
    p.config("demo-app", environments={"prod": {"use": "command", "production": True, "health": {"cmd": ["true"]}, "baseline": git(repo, "rev-parse", "HEAD"),
                                                "deploy": [sh_step("d", "true")], "rollback": [sh_step("r", "true")]}})
    p.ap("trust", "demo-app", "--quote", "可以")
    fix(p, t)
    p.ap("submit", t, "--summary", "x", "--no-tokens", "x")
    git(repo, "pull", "-q", str(p.home / "repos/demo-app"), f"ap/{t}")
    assert f"包含未完成的任务 {t}" in p.ap("release", "demo-app", "prod", code=2)["missing"][0]
    p.ap("review", t, "--verdict", "pass", "--exempt", "单行")
    run = p.ap("test", t, "--wait")["run"]
    p.ap("accept", t, 1, "--run", run)
    p.ap("close", t, "--risk-left", "无")
    r = p.ap("release", "demo-app", "prod")
    assert r["tasks"] == [t] and r["tests_reused"] == run


def test_kill_during_deploy_continues(p, repo, tmp_path):
    marker = tmp_path / "steps"
    live = setup_repo(p, repo, tmp_path, prod={"production": True, "before": [sh_step("备份", f"echo b >> {marker}")],
                                               "deploy": [sh_step("写入", f"echo d >> {marker}; sleep 3; echo $AP_COMMIT > {tmp_path}/live-prod")]})
    r = p.ap("release", "demo-app", "prod")["release"]
    p.ap("rel", r, "--wait")
    p.web("deploy", release=r)
    p.until(lambda: marker.exists() and "d" in marker.read_text())
    p.kill()
    p.ap("up")
    assert p.ap("rel", r, "--wait")["status"] == "已上线" and live() == git(repo, "rev-parse", "HEAD")
    assert marker.read_text().split() == ["b", "d", "d"]  # 已完成的备份不重复


def test_passed_tests_are_reused_after_later_step_fails(p, repo, tmp_path):
    setup_repo(p, repo, tmp_path)
    p.config("demo-app", services={"web": {"image": "ap-none", "prepare": [sh_step("没网", f"test -e {tmp_path}/net")]}})
    p.ap("trust", "demo-app", "--quote", "可以")
    first = p.ap("release", "demo-app", "prod")
    assert p.ap("rel", first["release"], "--wait", code=1)["status"] == "准备失败"
    assert p.ap("release", "demo-app", "prod")["tests_reused"] == first["run"]


def test_live_log_and_step_times(p, repo, tmp_path):
    """运行中就能看日志末尾，密钥已遮盖；结束后每一步都有开始时间。"""
    script = f"i=0; while [ $i -lt 4000 ]; do echo line-$i password=hunter2hunter2; i=$((i+1)); done; sleep 4; echo $AP_COMMIT > {tmp_path}/live-prod"
    setup_repo(p, repo, tmp_path, prod={"production": True, "deploy": [sh_step("写入", script)]})
    r = p.ap("release", "demo-app", "prod")["release"]
    p.ap("rel", r, "--wait")
    p.web("deploy", release=r)
    run = p.ap("rel", r)["run"]
    get = lambda: httpx.get(f"{p.url}/api/runs/{run}/log", trust_env=False).json()  # noqa: E731
    got = p.until(lambda: (x := get())["bytes"] > 120_000 and x)
    assert got["step"] == "写入" and "line-3999" in got["text"] and "line-0 " not in got["text"]
    assert "hunter2" not in got["text"] and got["text"].startswith("line-") and len(got["text"]) <= 100_000
    p.ap("rel", r, "--wait")
    assert get()["text"] == ""
    steps = next(x for x in p.state()["runs"] if x["id"] == run)["steps"]
    done = [x for x in steps if x["state"] == "pass"]
    assert len(done) >= 4 and all(x["startedAt"] for x in done) and [x["startedAt"] for x in done] == sorted(x["startedAt"] for x in done)


@pytest.mark.parametrize("change_, words", [
    ({"use": "kubernetes"}, "context"), ({"production": True, "health": None}, "health"), ({"typo": 1}, "不认识的字段"), ({"avoid": ["7点"]}, "avoid"),
    ({"use": "kubernetes", "context": "c", "namespace": "n", "workloads": {"web": ["statefulset/db"]}}, "有状态"),
    ({"use": "kubernetes", "context": "c", "namespace": "n", "workloads": {"web": ["deployment/w"]}, "settings": {"deployment/w": {"API_TOKEN": "x"}}}, "像是密钥"),
    ({"use": "kubernetes", "context": "c", "namespace": "n", "workloads": {"web": ["deployment/w"]}, "settings": {"deployment/z": {"A": "x"}}}, "不在其中"),
    ({"approve": "agent"}, "只用于生产环境"), ({"migrate": {"paths": ["sql/*"]}}, "paths 和 run")])
def test_bad_config_is_refused(change_, words):
    import yaml

    from ap.config import Refused, parse_config
    env = {"use": "command", "deploy": [sh_step("a", "b")], "rollback": [sh_step("a", "b")]} | change_
    cfg = {"tests": "platform", "verify": [{"name": "t", "use": "pytest"}], "services": {"web": {"image": "x"}}, "environments": {"prod": env}}
    with pytest.raises(Refused, match=words):
        parse_config(yaml.safe_dump(cfg))


@pytest.mark.parametrize("line, times", [("#2 ERROR: failed to authorize: DeadlineExceeded: context deadline exceeded", 3), ("#9 ERROR: process did not complete: exit code: 1", 1)])
def test_build_retries_only_registry_timeouts(monkeypatch, tmp_path, line, times):
    from types import SimpleNamespace

    from ap import deploy as d
    (tmp_path / "out").mkdir()
    calls = []

    def fake(n, i, cmd, *a):
        calls.append(cmd)
        d.say(n, i, line)
        return 1
    monkeypatch.setattr(d.pl, "run_dir", lambda n: tmp_path)
    monkeypatch.setattr(d, "sh", fake)
    monkeypatch.setattr(d, "RETRY_S", 0)
    assert d.do_build(1, 0, {"service": "web"}, SimpleNamespace(n=1, commit="a" * 40), {"services": {"web": {"image": "x"}}}, {}, None) == 1 and len(calls) == times


def test_window_across_midnight():
    from ap.config import in_window
    assert in_window(["23:00-01:00"], "00:30") and in_window(["23:00-01:00"], "23:30") and not in_window(["23:00-01:00"], "01:00")
    assert in_window(["19:15-20:30"], "19:15") and not in_window(["19:15-20:30"], "20:30")


# ---------- 真实 Docker 与 K8s ----------

def docker(*a, check=True):
    return subprocess.run(["docker", *a], check=check, capture_output=True, text=True).stdout.strip()


needs_docker = pytest.mark.skipif(not shutil.which("docker") or subprocess.run(["docker", "info"], check=False, capture_output=True).returncode != 0, reason="Docker 没有运行")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def web_repo(repo, image):
    (repo / "calc.py").write_text(OK)
    (repo / "index.html").write_text("v1")
    (repo / "Dockerfile").write_text("FROM nginx:alpine\nCOPY index.html /usr/share/nginx/html/index.html\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "web")
    return {"web": {"image": image}}


def set_page(repo, text):
    (repo / "index.html").write_text(text)
    git(repo, "commit", "-qam", text)


@needs_docker
def test_docker_compose_real(p, repo):
    name = f"ap-test-{uuid.uuid4().hex[:8]}"
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    services = web_repo(repo, name)
    (repo / "compose.yaml").write_text(f"services:\n  web:\n    image: ${{AP_IMAGE_WEB}}\n    ports: ['127.0.0.1:{port}:80']\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "compose")
    p.ap("import", repo)
    p.tests("demo-app", "unit/test_calc.py", GOOD)
    p.config("demo-app", services=services, environments={"local": {
        "use": "docker", "project": name, "url": url, "production": True, "health": {"url": url, "contains": "v", "wait_s": 15}, "timeout_s": 60}})
    p.ap("trust", "demo-app", "--quote", "可以")
    page = lambda: httpx.get(url, trust_env=False).text.strip()  # noqa: E731

    def ship():
        r = p.ap("release", "demo-app", "local")["release"]
        assert p.ap("rel", r, "--wait")["status"] == "待批准"
        assert p.web("deploy", release=r).status_code == 200
        return r, p.ap("rel", r, "--wait")["status"]
    try:
        first, status = ship()
        assert status == "已上线" and page() == "v1", p.state()["runs"][0]
        set_page(repo, "v2")
        second, status = ship()
        assert status == "已上线" and page() == "v2"
        set_page(repo, "坏")  # 页面不含 v，健康检查不通过
        _, status = ship()
        assert status == "已回退" and page() == "v2"
        p.web("rollback", release=second, reason="回到 v1")
        assert p.ap("rel", second, "--wait")["status"] == "已回退" and page() == "v1"
        p.web("rollback", release=first, reason="停用")
        assert p.ap("rel", first, "--wait")["status"] == "已回退"
        assert docker("ps", "-q", "--filter", f"label=com.docker.compose.project={name}") == ""
    finally:
        ids = docker("ps", "-aq", "--filter", f"label=com.docker.compose.project={name}").split()
        if ids:
            docker("rm", "-f", *ids)
        docker("network", "rm", f"{name}_default", check=False)
        for ref in docker("images", name, "--format", "{{.Repository}}:{{.Tag}}").split():
            docker("rmi", ref, check=False)


@needs_docker
@pytest.mark.skipif(os.environ.get("AP_TEST_K8S") != "1", reason="设置 AP_TEST_K8S=1 后在 docker-desktop 集群的临时命名空间里运行")
def test_kubernetes_real(p, repo):
    name = f"ap-test-{uuid.uuid4().hex[:8]}"
    k = lambda *a: subprocess.run(["kubectl", "--context", "docker-desktop", *a], check=True, capture_output=True, text=True).stdout.strip()  # noqa: E731
    image = lambda: k("-n", name, "get", "deployment/web", "-o", "jsonpath={.spec.template.spec.containers[0].image}")  # noqa: E731
    page = lambda: k("-n", name, "exec", "deploy/web", "--", "cat", "/usr/share/nginx/html/index.html")  # noqa: E731
    env = lambda: json.loads(k("-n", name, "get", "deployment/web", "-o", "json"))["spec"]["template"]["spec"]["containers"][0].get("env", [])  # noqa: E731
    services = web_repo(repo, name)
    services["web"]["paths"] = ["index.html"]
    p.ap("import", repo)
    p.tests("demo-app", "unit/test_calc.py", GOOD)
    kubectl = ["kubectl", "--context", "docker-desktop", "-n", name]
    p.config("demo-app", services=services, environments={"k8s": {
        "use": "kubernetes", "context": "docker-desktop", "namespace": name, "workloads": {"web": ["deployment/web:nginx"]}, "production": True, "timeout_s": 60,
        "settings": {"deployment/web:nginx": {"AP_ON": "1", "AP_NEW": "2"}},
        "health": {"cmd": ["sh", "-c", f"{' '.join(kubectl)} exec deploy/web -- grep -q v /usr/share/nginx/html/index.html"], "wait_s": 5}}})
    p.ap("trust", "demo-app", "--quote", "可以")

    def ship():
        r = p.ap("release", "demo-app", "k8s")["release"]
        got = p.ap("rel", r, "--wait")
        assert got["status"] == "待批准", got
        assert got["rollback_to"] == image().rpartition(":")[2]
        assert p.web("deploy", release=r).status_code == 200
        return r, p.ap("rel", r, "--wait")["status"]
    try:
        k("create", "namespace", name)
        k("-n", name, "create", "deployment", "web", "--image=nginx:alpine")
        k("-n", name, "set", "env", "deployment/web", "AP_ON=0", "KEEP=yes")
        k("-n", name, "rollout", "status", "deployment/web", "--timeout=60s")
        r, status = ship()
        assert status == "已上线" and page() == "v1" and image().startswith(f"{name}:")
        on = {"AP_ON": "1", "KEEP": "yes", "AP_NEW": "2"}
        assert {x["name"]: x["value"] for x in env()} == on  # 没写明的设置保持原样
        assert "已经是最新" in p.ap("release", "demo-app", "k8s", code=2)["error"]  # 按镜像标签认出现网版本
        k("-n", name, "set", "env", "deployment/web", "AP_ON=0")  # 有人改了开关，也算需要部署
        k("-n", name, "rollout", "status", "deployment/web", "--timeout=60s")
        x = p.ap("release", "demo-app", "k8s")["release"]
        p.ap("rel", x, "--wait")
        p.web("release_cancel", release=x)
        k("-n", name, "set", "env", "deployment/web", "AP_ON=1")
        k("-n", name, "rollout", "status", "deployment/web", "--timeout=60s")
        good = image()
        set_page(repo, "坏")
        _, status = ship()
        assert status == "已回退" and image() == good and page() == "v1"
        # 准备之后有人改了现网，批准后也不会覆盖
        set_page(repo, "v3")
        x = p.ap("release", "demo-app", "k8s")["release"]
        p.ap("rel", x, "--wait")
        k("-n", name, "set", "image", "deployment/web", "nginx=nginx:alpine")
        k("-n", name, "rollout", "status", "deployment/web", "--timeout=60s")
        p.web("deploy", release=x)
        got = p.ap("rel", x, "--wait", code=1)
        assert got["status"] == "部署失败" and "现网在准备之后又变了" in json.dumps(got, ensure_ascii=False) and image() == "nginx:alpine"
        p.web("rollback", release=r, reason="回到平台部署之前")
        assert p.ap("rel", r, "--wait")["status"] == "已回退" and image() == "nginx:alpine"
        assert {x["name"]: x["value"] for x in env()} == {"AP_ON": "0", "KEEP": "yes"}
    finally:
        k("delete", "namespace", name, "--wait=false")
        node = "desktop-control-plane"
        for ref in docker("images", name, "--format", "{{.Repository}}:{{.Tag}}").split():
            docker("exec", node, "ctr", "-n", "k8s.io", "images", "rm", f"docker.io/library/{ref}", check=False)
            docker("rmi", ref, check=False)


@needs_docker
def test_compose_services_deploy_separately(p, repo):
    """两个服务分开部署：互不影响，可以在另一个更新之后单独退回。"""
    name = f"ap-test-{uuid.uuid4().hex[:8]}"
    a, b = free_port(), free_port()
    web_repo(repo, name)
    for x in ("a", "b"):
        (repo / x).mkdir()
        (repo / x / "index.html").write_text("v1")
        (repo / x / "Dockerfile").write_text("FROM nginx:alpine\nCOPY index.html /usr/share/nginx/html/index.html\n")
    (repo / "compose.yaml").write_text("services:\n" + "".join(f"  {x}:\n    image: ${{AP_IMAGE_{x.upper()}}}\n    ports: ['127.0.0.1:{port}:80']\n" for x, port in (("a", a), ("b", b))))
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "two")
    p.ap("import", repo)
    p.tests("demo-app", "unit/test_calc.py", GOOD)
    # 没有 baseline 的第一次部署看不出改了什么，配了 risk_high 就须用户批准；这里只测分开部署，不设高风险路径
    p.config("demo-app", risk_high=[], services={x: {"image": f"{name}-{x}", "context": x, "paths": [f"{x}/**"]} for x in ("a", "b")},
             environments={"local": {"use": "docker", "project": name, "production": True, "approve": "agent", "health": {"cmd": ["true"]}, "timeout_s": 60}})
    p.ap("trust", "demo-app", "--quote", "可以")

    def page(port):
        try:
            return httpx.get(f"http://127.0.0.1:{port}", trust_env=False).text.strip()
        except httpx.HTTPError:
            return None

    def ship(*svc):
        r = p.ap("release", "demo-app", "local", "--deploy", *[y for x in svc for y in ("--service", x)])["release"]
        assert p.ap("rel", r, "--wait")["status"] == "已上线"
        return r

    def edit(x, text):
        (repo / x / "index.html").write_text(text)
        git(repo, "commit", "-qam", text)
    try:
        r1 = ship("a")
        assert page(a) == "v1" and page(b) is None  # 没点的服务不会被启动
        r2 = ship("b")
        assert page(b) == "v1" and [rel(p, x)["status"] for x in (r1, r2)] == ["已上线", "已上线"]
        edit("a", "v2")
        assert p.ap("release", "demo-app", "local", "--service", "b")["not_included"] == ["a"]
        p.until(lambda: rel(p, "REL-3")["status"] == "待批准", 30)
        p.ap("cancel", "REL-3")
        r4 = ship()  # 自动只选 a
        assert rel(p, r4)["services"] == ["a"] and page(a) == "v2" and rel(p, r1)["status"] == "已取代"
        edit("b", "v3")
        r5 = ship("b")
        p.ap("rollback", r4, "--reason", "a 有问题")  # b 在它之后更新过，仍可单独退回 a
        assert p.ap("rel", r4, "--wait")["status"] == "已回退" and page(a) == "v1" and page(b) == "v3"
        assert [rel(p, x)["status"] for x in (r1, r2, r4, r5)] == ["已上线", "已取代", "已回退", "已上线"]
        rows = p.until(lambda: (x := {s["name"]: s for s in p.state()["environments"][0]["services"]})["a"]["behind"] == 1 and x)
        assert rows["a"]["need"] and not rows["b"]["need"] and rows["b"]["state"] == "正常"
        p.ap("rollback", r1, "--reason", "停用 a")
        assert p.ap("rel", r1, "--wait")["status"] == "已回退" and page(a) is None and page(b) == "v3"
    finally:
        for x in docker("ps", "-aq", "--filter", f"label=com.docker.compose.project={name}").split():
            docker("rm", "-f", x)
        docker("network", "rm", f"{name}_default", check=False)
        for x in ("a", "b"):
            for ref in docker("images", f"{name}-{x}", "--format", "{{.Repository}}:{{.Tag}}").split():
                docker("rmi", ref, check=False)


@needs_docker
@pytest.mark.skipif(os.environ.get("AP_TEST_K8S") != "1", reason="设置 AP_TEST_K8S=1 后在 docker-desktop 集群的临时命名空间里运行")
def test_kubernetes_services_deploy_separately(p, repo):
    name = f"ap-test-{uuid.uuid4().hex[:8]}"
    k = lambda *a: subprocess.run(["kubectl", "--context", "docker-desktop", "-n", name, *a], check=True, capture_output=True, text=True).stdout.strip()  # noqa: E731
    image = lambda x: k("get", f"deployment/{x}", "-o", "jsonpath={.spec.template.spec.containers[0].image}")  # noqa: E731
    web_repo(repo, name)
    p.ap("import", repo)
    p.tests("demo-app", "unit/test_calc.py", GOOD)
    p.config("demo-app", risk_high=[], services={x: {"image": f"{name}-{x}"} for x in ("a", "b")}, environments={"k8s": {
        "use": "kubernetes", "context": "docker-desktop", "namespace": name, "workloads": {x: [f"deployment/{x}:nginx"] for x in ("a", "b")}, "production": True, "approve": "agent",
        "timeout_s": 60, "health": {"cmd": ["true"]}}})
    try:
        subprocess.run(["kubectl", "--context", "docker-desktop", "create", "namespace", name], check=True, capture_output=True)
        for x in ("a", "b", "cache"):
            k("create", "deployment", x, "--image=nginx:alpine")
        for x in ("a", "b", "cache"):
            k("rollout", "status", f"deployment/{x}", "--timeout=60s")
        p.ap("trust", "demo-app", "--quote", "可以")
        # 同时启动两个服务的部署：排队执行，互不阻止；同一个服务不能重复启动
        r1, r2 = (p.ap("release", "demo-app", "k8s", "--deploy", "--service", x)["release"] for x in ("a", "b"))
        assert "已经包含 a" in p.ap("release", "demo-app", "k8s", "--service", "a", code=2)["missing"][0]
        assert [p.ap("rel", x, "--wait")["status"] for x in (r1, r2)] == ["已上线", "已上线"]
        assert image("a").startswith(f"{name}-a:") and image("b").startswith(f"{name}-b:")
        good = image("b")
        p.ap("rollback", r1, "--reason", "退回 a")
        assert p.ap("rel", r1, "--wait")["status"] == "已回退" and image("a") == "nginx:alpine" and image("b") == good
        rows = p.until(lambda: (x := {s["name"]: s for s in p.state()["environments"][0]["services"]}).get("a", {}).get("version") == "alpine" and x, 15)
        assert set(rows) == {"a", "b", "cache"} and not rows["cache"]["managed"] and rows["b"]["ready"] == "1/1" and rows["b"]["state"] == "正常"
        assert any("cache" in x for x in p.ap("services", "demo-app")["k8s"]["services"])
    finally:
        subprocess.run(["kubectl", "--context", "docker-desktop", "delete", "namespace", name, "--wait=false"], check=False, capture_output=True)
        for x in ("a", "b"):
            for ref in docker("images", f"{name}-{x}", "--format", "{{.Repository}}:{{.Tag}}").split():
                docker("exec", "desktop-control-plane", "ctr", "-n", "k8s.io", "images", "rm", f"docker.io/library/{ref}", check=False)
                docker("rmi", ref, check=False)
