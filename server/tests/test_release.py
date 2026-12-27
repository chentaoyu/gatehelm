"""发布正确：清单第 23 至 27 条。用例由主会话增减、另一家模型审查，见 docs/TESTING.md。"""
import json
import shutil
import subprocess
import sys
import uuid

import pytest
import yaml
from conftest import add, deliver, finish, formal, git, one, reach, reserve_port, settled, setup, tool, topic


def docker(*a, check=True):
    return subprocess.run(["docker", *a], check=check, capture_output=True, text=True).stdout.strip()


needs_docker = pytest.mark.skipif(not shutil.which("docker") or subprocess.run(["docker", "info"], check=False, capture_output=True).returncode != 0, reason="Docker 没有运行")


@pytest.fixture
def name():
    """临时的镜像和 Compose 项目名，结束后全部清掉。"""
    x = f"ap-test-{uuid.uuid4().hex[:8]}"
    yield x
    if ids := docker("ps", "-aq", "--filter", f"label=com.docker.compose.project={x}").split():
        docker("rm", "-f", *ids)
    docker("network", "rm", f"{x}_default", check=False)
    if refs := docker("images", "--filter", f"reference={x}*", "--format", "{{.Repository}}:{{.Tag}}").split():
        docker("rmi", *refs, check=False)


def commit(repo, **files):
    """直接向主线提交，文件名里的 __ 表示目录。"""
    for k, body in files.items():
        f = repo / k.replace("__", "/")
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(body)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "、".join(files))
    return git(repo, "rev-parse", "HEAD")


def mark(p, x, more="true"):
    return {"name": x, "cmd": ["sh", "-c", f"echo {x} >> {p.home}/marks; {more}"]}


def marks(p):
    f = p.home / "marks"
    return f.read_text().split() if f.exists() else []


def ship(p, env, *service, **more):
    """准备并直接部署，返回编号和结果。"""
    r = p.do("release", project="demo-app", env=env, service=list(service), auto=True, **more)
    return r, settled(p, r)


def view(p, r):
    return next(x for x in p.state()["releases"] if x["id"] == r["release"])


def land(p, files, risk="low", skip=None):
    """按正常流程做完、集成验证并合入主线。生产只接受这样合入的提交。skip 是跳过集成验证的原因。"""
    tid = topic(p, "改动", "--no-auto-deploy")
    t = p.do("task_add", project="demo-app", title="改动", goal="g", non_goals="n", scope=list(files), accept=["ok"], risk=risk, topic=tid)["task"]
    finish(p, t, files, risk)
    p.do("topic_integrate", topic=tid, **({"skip_verify": True, "reason": skip} if skip else {}))
    reach(p, tid)
    assert p.do("topic_merge", topic=tid)["status"] == "已合入"


def approve(p, r, **more):
    """主会话批准，返回部署结束时的状态。"""
    p.do("deploy", release=r["release"], **more)
    return p.until(lambda: (x := p.do("release_status", release=r["release"])["status"]) != "部署中" and x, 40)


@needs_docker
def test_staging_first_same_build_and_automatic_rollback(p, repo, name):
    health = {"cmd": ["sh", "-c", f"! grep -qxFf {p.home}/bad-$AP_ENV {p.home}/live-$AP_ENV"], "wait_s": 1}  # 现网是写明的坏版本就不健康
    setup(p, repo, approve="user", prod={"after": "staging", "health": health}, extra={"staging": {"health": health}}, services={"web": {"image": name}})  # 写了 approve: user 也不用等用户
    land(p, {"Dockerfile": "FROM scratch\nCOPY calc.py /\n"})
    live = lambda: (p.home / "live-prod").read_text().strip()  # noqa: E731
    refused = lambda: p.no("release", project="demo-app", env="prod", service=["web"])  # noqa: E731
    assert "staging 环境部署成功" in refused()
    (p.home / "bad-staging").write_text("v1.0.0\n")
    assert ship(p, "staging", "web")[1] == "已回退" and "staging 环境部署成功" in refused()  # 部署过但没成功，不算
    (p.home / "bad-staging").unlink()
    tested, status = ship(p, "staging", "web")
    assert status == "已上线"

    r = p.do("release", project="demo-app", env="prod", service=["web"])
    assert settled(p, r) == "待批准" and not (p.home / "live-prod").exists()
    assert view(p, r)["images"] == view(p, tested)["images"]  # 就是测过的那一份，没有重新构建
    assert not [x for x in view(p, r)["checks"] if "构建" in x["name"]]
    p.config("demo-app", name="改过")
    p.do("trust", project="demo-app", reason="可以")
    assert "配置改过" in p.no("deploy", release=r["release"])  # 批准的内容必须和准备时一致
    p.do("release_cancel", release=r["release"])
    r = p.do("release", project="demo-app", env="prod", service=["web"])
    assert settled(p, r) == "待批准" and approve(p, r) == "已上线" and live() == r["version"]

    land(p, {"calc.py": "new\n"})
    newer, status = ship(p, "staging")
    bad = p.do("release", project="demo-app", env="prod")
    assert status == "已上线" and settled(p, bad) == "待批准"
    assert view(p, bad)["images"] == view(p, newer)["images"] != view(p, tested)["images"]  # 用的是这个提交测过的，不是更早那份
    (p.home / "bad-prod").write_text(bad["version"] + "\n")
    assert approve(p, bad) == "已回退" and live() == "old"  # 新版本不健康，自动退回
    assert "健康检查没有通过" in json.dumps(p.do("release_status", release=bad["release"])["failures"], ensure_ascii=False)
    assert view(p, r)["status"] == "已上线"  # 仍以上一个版本为准


def test_interrupted_deploy_resumes_and_migrations_are_safe(p, repo):
    home = p.home
    hold = f"while [ -e {home}/hold ]; do sleep 0.05; done; echo new > {home}/live-prod"
    setup(p, repo, prod={"migrate": {"paths": ["sql/*.sql"], "before": [mark(p, "backup", f"test ! -e {home}/full")], "run": [mark(p, "migrate")]},
                         "deploy": [mark(p, "deploy", hold)]})
    land(p, {"sql/001.sql": "select 1;"}, "medium")
    (home / "full").touch()
    r = p.do("release", project="demo-app", env="prod")
    assert r["migrations"] == ["sql/001.sql"] and settled(p, r) == "待批准"
    assert approve(p, r, migration_rollback="yes") == "部署失败" and marks(p) == ["backup"] and not (home / "live-prod").exists()  # 备份不成就停下
    assert any("现网没有改动" in x["text"] for x in p.state()["events"])

    (home / "full").unlink()
    (home / "marks").unlink()
    (home / "hold").touch()
    r = p.do("release", project="demo-app", env="prod")
    assert settled(p, r) == "待批准" and p.do("deploy", release=r["release"], migration_rollback="yes")
    p.until(lambda: "deploy" in marks(p), 20)
    p.kill()
    p.ap("up")
    p.until(lambda: marks(p).count("deploy") == 2, 20)
    (home / "hold").unlink()
    assert settled(p, r) == "已上线" and (home / "live-prod").read_text() == "new\n"
    assert marks(p) == ["backup", "migrate", "deploy", "deploy"]  # 备份和迁移都不重复


def test_wrong_target_and_unfinished_work_never_reach_production(p, repo):
    live = setup(p, repo, extra={"staging": {}}, prod={"migrate": {"paths": ["sql/*"], "run": [mark(p, "migrate")]}})
    head = git(repo, "rev-parse", "HEAD")
    # 环境名写错：立项、修改、合入、发布都拒绝，不会换成别的环境
    wrong = p.no("topic_add", project="demo-app", name="错", goal="g", target_env="stagin")
    assert "stagin" in wrong and "staging" in wrong
    tid = topic(p, "环境", "--target-env", "staging")
    assert "prdo" in p.no("topic_edit", topic=tid, target_env="prdo")
    assert "没有配置环境 prdo" in p.no("release", project="demo-app", env="prdo", auto=True)
    one(p, tid)
    reach(p, tid)
    envs = yaml.safe_load((p.home / "projects/demo-app/project.yaml").read_text())["environments"]
    p.config("demo-app", environments={"pre": envs["staging"], "prod": envs["prod"]})  # 立项之后环境改名
    p.do("trust", project="demo-app", reason="可以")
    assert "staging" in p.no("topic_merge", topic=tid) and git(repo, "rev-parse", "HEAD") == head
    p.do("topic_edit", topic=tid, target_env="pre")
    assert settled(p, p.do("topic_merge", topic=tid)) == "已上线"
    assert p.sql("select env from release") == [("pre",)] and not live()

    # 没做完的任务、没合入主线的提交，都不能发布到生产
    t = add(p, None, "calc.py")
    deliver(p, t, {"calc.py": "x\n"})
    side = git(p.home / "data/worktrees" / t, "rev-parse", "HEAD")
    assert "还没有合入 main" in p.no("release", project="demo-app", env="prod", commit=side)
    git(repo, "pull", "-q", "--no-rebase", "--no-edit", str(p.home / "repos/demo-app"), f"ap/{t}")
    assert f"未完成的任务 {t}" in p.no("release", project="demo-app", env="prod")
    p.do("review", task=t, verdict="pass", exempt="单行改动")
    p.do("accept", task=t, item=1, run=formal(p, t)["run"])
    p.do("close", task=t, risk_left="无")

    # 证据不齐的，要求自动部署也会停下，主会话不能批准
    def stopped(**more):
        r = p.do("release", project="demo-app", env="prod", auto=True)
        assert settled(p, r) == "待批准"
        why = p.no("deploy", release=r["release"], **more)
        assert not live() and not marks(p)
        p.do("release_cancel", release=r["release"])
        return why
    assert "未通过集成验证" in stopped()  # 直接推到主线的提交
    land(p, {"calc.py": "y\n"}, skip="赶时间")
    assert "未通过集成验证" in stopped()  # 跳过验证合入的提交
    land(p, {"sql/001": "drop table a;"})
    assert "sql/001" in stopped(migration_rollback="yes")  # 迁移没有另一家模型审查
    land(p, {"sql/001": "drop table b;"}, "medium")
    assert "写明迁移能否退回" in stopped()
    assert "先在会话里问用户" in stopped(migration_rollback="destructive")  # 会丢数据又退不回去
    r = p.do("release", project="demo-app", env="prod", auto=True)
    assert r["backup"] == "没有备份" and settled(p, r) == "待批准"  # 默认不备份，也不因此拒绝
    p.do("pause", project="demo-app")  # 用户说停：证据齐全也不部署，不能准备新的发布
    assert "已暂停" in p.no("deploy", release=r["release"], migration_rollback="destructive", backup_discussed=True)
    assert "已暂停" in p.no("release", project="demo-app", env="prod") and not live() and not marks(p)
    p.do("pause", project="demo-app")
    assert approve(p, r, migration_rollback="destructive", backup_discussed=True) == "已上线" and marks(p) == ["migrate"]
    p.config("demo-app", environments={"prod": {k: v for k, v in envs["prod"].items() if k != "baseline"}, "new": {k: v for k, v in envs["prod"].items() if k != "baseline"}})
    p.do("trust", project="demo-app", reason="可以")
    assert "没有可回退版本" in p.no("release", project="demo-app", env="new")


KUBECTL = """#!/bin/sh
'''exec' '{py}' "$0" "$@"
' '''
import fcntl, json, sys
if sys.argv[1:5] != ["--context", "fake", "-n", "n"]:
    sys.exit("操作了没有登记的集群或命名空间：" + " ".join(sys.argv[1:5]))
a, f = sys.argv[5:], open("{home}/kube.json", "r+")
fcntl.flock(f, fcntl.LOCK_EX)
items = json.load(f)
if a[0] == "get":
    print(json.dumps(items[a[1]] if "/" in a[1] else {{"items": list(items.values())}}))
elif a[0] == "patch":
    new = json.loads(a[a.index("-p") + 1])["spec"]["template"]["spec"]["containers"][0]
    box = next(c for c in items[a[1]]["spec"]["template"]["spec"]["containers"] if c["name"] == new["name"])
    box["image"] = new["image"]
    f.seek(0), f.truncate(), json.dump(items, f)
    open("{home}/kube.log", "a").write(a[1] + "\\n")
"""


@needs_docker
def test_only_changed_registered_services_are_updated(p, repo, name):
    page = "FROM nginx:alpine\nCOPY index.html /usr/share/nginx/html/index.html\n"
    commit(repo, a__Dockerfile=page, b__Dockerfile=page, a__index="v1", b__index="v1")
    for x in "ab":
        git(repo, "mv", f"{x}/index", f"{x}/index.html")
    with reserve_port() as port:
        commit(repo, compose="services:\n" + "".join(f"  {x}:\n    image: ${{AP_IMAGE_{x.upper()}}}\n    stop_grace_period: 0s\n" for x in "ab")
               + f"  cache:\n    image: nginx:alpine\n    stop_grace_period: 0s\n    ports: ['127.0.0.1:{port}:80']\n")
        git(repo, "mv", "compose", "compose.yaml")
        git(repo, "commit", "-qm", "compose")
        kube, log = p.home / "kube.json", p.home / "kube.log"
        pod = lambda x: {"kind": "Deployment", "metadata": {"name": x}, "status": {"readyReplicas": 1, "updatedReplicas": 1},  # noqa: E731
                         "spec": {"replicas": 1, "template": {"spec": {"containers": [{"name": "app", "image": f"{x}:1"}]}}}}
        kube.write_text(json.dumps({f"deployment/{x}": pod(x) for x in ("a", "b", "cache")}))
        tool(p, "kubectl", KUBECTL.format(py=sys.executable, home=p.home))
        image = lambda x: json.loads(kube.read_text())[f"deployment/{x}"]["spec"]["template"]["spec"]["containers"][0]["image"]  # noqa: E731
        full = {"verify": [{"name": "单测", "cmd": ["true"]}, {"name": "单项", "cmd": ["false"]}], "verify_profiles": {"full": {"match": ["**"], "steps": ["单测"]}}}  # 全量档位以外的步骤不影响上线
        setup(p, repo, risk_high=[], **full, services={x: {"image": f"{name}-{x}", "context": x, "paths": [f"{x}/**"]} for x in "ab"}, environments={
            "local": {"use": "docker", "project": name, "production": True, "approve": "agent", "health": {"cmd": ["true"]}, "timeout_s": 60},
            "k8s": {"use": "kubernetes", "context": "fake", "namespace": "n", "workloads": {x: [f"deployment/{x}:app"] for x in "ab"}, "production": True, "approve": "agent",
                    "health": {"cmd": ["true"]}, "timeout_s": 60}})
        land(p, {"README.md": "x\n"})

        def boxes():
            rows = docker("ps", "--no-trunc", "--filter", f"label=com.docker.compose.project={name}", "--format", '{{.Label "com.docker.compose.service"}} {{.ID}}')
            return dict(x.split() for x in rows.splitlines())
        content = lambda x: docker("exec", boxes()[x], "cat", "/usr/share/nginx/html/index.html")  # noqa: E731

        assert ship(p, "local")[1] == ship(p, "k8s")[1] == "已上线"
        old, was = boxes(), {x: image(x) for x in ("a", "b", "cache")}
        assert set(old) == {"a", "b", "cache"} and was["cache"] == "cache:1" and was["a"].startswith(f"{name}-a:")
        land(p, {"a/index.html": "v2"})
        log.unlink()
        for env in ("local", "k8s"):
            assert "没有服务 cache" in p.no("release", project="demo-app", env=env, service=["cache"])
        (mine, one_), (pods, two) = ship(p, "local"), ship(p, "k8s")
        assert one_ == two == "已上线" and mine["services"] == pods["services"] == ["a"]
        now = boxes()
        assert content("a") == "v2" and now["a"] != old["a"] and {x: now[x] for x in ("b", "cache")} == {x: old[x] for x in ("b", "cache")}
        assert log.read_text().split() == ["deployment/a"] and image("a") != was["a"]

        # 单独退回 a，其他服务不动
        for r in (mine, pods):
            p.do("rollback", release=r["release"], reason="有问题")
            assert p.until(lambda r=r: (x := view(p, r)["status"]) != "退回中" and x, 40) == "已回退"
        assert content("a") == "v1" and {x: image(x) for x in was} == was and set(log.read_text().split()) == {"deployment/a"}
        assert {x: boxes()[x] for x in ("b", "cache")} == {x: old[x] for x in ("b", "cache")}

        # 准备之后有人改了现网：不覆盖
        r = p.do("release", project="demo-app", env="k8s")
        assert settled(p, r) == "待批准"
        kube.write_text(kube.read_text().replace(was["a"], "hotfix:9"))
        p.do("deploy", release=r["release"])
        assert p.until(lambda: (x := view(p, r)["status"]) != "部署中" and x, 20) == "部署失败" and image("a") == "hotfix:9"


def test_versions_are_unique_and_unused_ones_return(p, repo):
    broken = p.home / "broken"
    setup(p, repo, verify=[{"name": "检查", "cmd": ["sh", "-c", f"! test -e {broken}"]}])
    prepare = lambda **more: p.do("release", project="demo-app", env="prod", **more)  # noqa: E731
    first = prepare()
    assert first["version"] == "v1.0.0" and settled(p, first) == "待批准"
    p.do("release_cancel", release=first["release"])
    commit(repo, calc__py="2\n")
    broken.touch()
    second = prepare()
    assert second["version"] == "v1.0.0" and settled(p, second) == "准备失败"  # 取消的号回收
    broken.unlink()
    land(p, {"calc.py": "3\n"})
    third, status = ship(p, "prod")
    assert third["version"] == "v1.0.0" and status == "已上线"  # 准备失败的号也回收
    taken = p.no("release", project="demo-app", env="prod", version="1.0.0")
    assert third["release"] in taken and "已上线" in taken
    p.do("rollback", release=third["release"], reason="有问题")
    p.until(lambda: view(p, third)["status"] == "已回退", 20)
    again = prepare(version="v1.0.0")  # 明确指定时，同一提交可以用原来的号重发
    assert again["version"] == "v1.0.0" and settled(p, again) == "待批准"
    assert again["release"] in p.no("release", project="demo-app", env="prod", version="v1.0.0")
    p.do("release_cancel", release=again["release"])
    for more, want in (({}, "v1.0.1"), ({"bump": "minor"}, "v1.1.0"), ({"bump": "major"}, "v2.0.0"), ({"version": "3.4.5"}, "v3.4.5")):
        r = prepare(**more)  # 退回的号不会自动再用
        assert r["version"] == want and settled(p, r) == "待批准"
        p.do("release_cancel", release=r["release"])
    for more in ({"version": "v1.2"}, {"bump": "huge"}, {"version": "v3.0.0", "bump": "major"}):
        p.no("release", project="demo-app", env="prod", **more)
    land(p, {"calc.py": "4\n"})
    assert third["release"] in p.no("release", project="demo-app", env="prod", version="v1.0.0")  # 换了提交就不是同一个版本
