"""安全合入：清单第 21、22 条。增减用例的规则见 docs/TESTING.md。"""
import json
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor

from conftest import add, ended, finish, git, integ, one, reach, setup, tool, topic, work

CLASH = [{"name": "互斥", "cmd": ["sh", "-c", "! { test -f a.txt && test -f b.txt; }"]}]  # 单独都通过，合在一起必然失败


def pair(p, tid):
    """两个并行任务，集成时必须真正合并。"""
    a, b = add(p, tid, "a.txt"), add(p, tid, "b.txt")
    finish(p, a, {"a.txt": "1\n"})
    finish(p, b, {"b.txt": "1\n"})
    return a, b


def ready(p, tid):
    r = p.do("topic_integrate", topic=tid)
    reach(p, tid)
    return r


def merge(p, tid):
    return p.post("topic_merge", topic=tid, auto_deploy=False)


def refused(p, tid):
    r = merge(p, tid)
    assert r.status_code == 409, r.text
    x = r.json()
    return "；".join([x["error"], *x.get("missing", [])])


def redeliver(p, t, delivery):
    p.sql("update task set delivery=? where id=?", json.dumps(delivery), t)


def pause_git(p):
    """平台读主线提交时停住，直到删除 hold。用来在计算途中改动任务。"""
    tool(p, "git", f"""#!/bin/sh
case "$*" in *"rev-parse --verify origin/main^"*) if [ -e {p.home}/hold ]; then touch {p.home}/seen; while [ -e {p.home}/hold ]; do sleep 0.05; done; fi;; esac
exec {shutil.which("git")} "$@"
""")


def test_only_the_verified_content_lands_on_main(p, repo):
    pause_git(p)
    setup(p, repo)
    tid, other = topic(p, "甲", "--no-auto-deploy"), topic(p, "乙", "--no-auto-deploy")
    first, _ = pair(p, tid)
    # 计算途中加入新任务：不能按旧的任务清单集成
    (p.home / "hold").touch()
    got = []
    job = threading.Thread(target=lambda: got.append(p.post("topic_integrate", topic=tid)))
    job.start()
    p.until(lambda: (p.home / "seen").exists())
    extra = add(p, tid, "c.txt")
    (p.home / "hold").unlink()
    job.join()
    assert got[0].status_code == 409 and extra in got[0].text and not integ(p, tid)
    p.do("task_edit", task=extra, topic=other)

    # 集成之后任务变了：新增、移走、重新提交，都要重新集成
    ready(p, tid)
    head = git(repo, "rev-parse", "HEAD")
    p.do("task_edit", task=extra, topic=tid)
    assert extra in refused(p, tid)
    p.do("task_edit", task=extra, topic=other)
    p.do("task_edit", task=first, topic=other)
    assert first in refused(p, tid)
    p.do("task_edit", task=first, topic=tid)
    old = json.loads(p.sql("select delivery from task where id=?", first)[0][0])
    (work(p, first) / "a.txt").write_text("2\n")
    git(work(p, first), "commit", "-qam", "再改")
    redeliver(p, first, old | {"commit": git(work(p, first), "rev-parse", "HEAD")})
    assert first in refused(p, tid)
    ready(p, tid)
    redeliver(p, first, old)  # 退回旧提交，也不能合入包含新提交的集成
    assert "已不是任何任务的交付" in refused(p, tid)
    ready(p, tid)

    # 原仓库在别的分支，或主线已经前进：拒绝，主线不动
    git(repo, "checkout", "-qb", "wip")
    assert "wip" in refused(p, tid)
    git(repo, "checkout", "-q", "main")
    assert git(repo, "rev-parse", "HEAD") == head
    git(repo, "commit", "-q", "--allow-empty", "-m", "主线前进")
    assert "已前进" in refused(p, tid)
    ready(p, tid)
    p.do("pause", project="demo-app")  # 用户说停：不再合入，也不再派工
    waiting = add(p, None, "z.txt")
    assert "已暂停" in refused(p, tid) and "已暂停" in p.no("dispatch", task=waiting, tool="Codex")
    p.do("pause", project="demo-app")
    assert merge(p, tid).json()["status"] == "已合入"
    assert (repo / "a.txt").read_text() == (repo / "b.txt").read_text() == "1\n"
    head = git(repo, "rev-parse", "HEAD")
    again = merge(p, tid).json()
    assert again["existing"] and again["status"] == "已合入" and git(repo, "rev-parse", "HEAD") == head

    # 单独都通过、合在一起失败：不能合入。跳过验证须写明原因，并一直留下记录
    p.config("demo-app", verify=CLASH)
    p.do("trust", project="demo-app", reason="可以")
    git(repo, "rm", "-q", "a.txt", "b.txt")
    git(repo, "commit", "-qm", "清掉")
    clash = topic(p, "冲突", "--no-auto-deploy")
    a, b = add(p, clash, "a.txt"), add(p, clash, "b.txt")
    finish(p, a, {"a.txt": "3\n"})
    finish(p, b, {"b.txt": "3\n"})
    p.do("topic_integrate", topic=clash)
    reach(p, clash, "验证失败")
    assert "待合入" in refused(p, clash)
    assert "写明原因" in p.no("topic_integrate", topic=clash, skip_verify=True, reason=" ")
    assert p.do("topic_integrate", topic=clash, skip_verify=True, reason="两边都已人工核对")["status"] == "待合入"
    assert "人工核对" in merge(p, clash).json()["warning"] and "跳过集成验证：两边都已人工核对" in integ(p, clash)["error"]


def test_conflicts_and_crashes_leave_the_repository_intact(p, repo):
    setup(p, repo)
    (repo / ".git/info/exclude").write_text("local.env\n")
    (repo / "local.env").write_text("本机密钥\n")
    head = git(repo, "rev-parse", "HEAD")

    def leftover():
        folder = p.home / "data/integrations"
        left = [x.name for x in folder.glob("INT-*")] if folder.exists() else []
        return left + [x for x in git(p.home / "repos/demo-app", "worktree", "list").splitlines() if "/integrations/" in x]

    # 内容冲突：列出全部冲突文件，不留临时目录，主线不动
    tid = topic(p, "冲突", "--no-auto-deploy")
    both = {"scope": ["calc.py", "deploy/run.sh"]}
    a, b = (p.do("task_add", project="demo-app", title=x, goal="g", non_goals="n", accept=["ok"], risk="medium", topic=tid, **both)["task"] for x in "ab")
    for t in (a, b):
        finish(p, t, {"calc.py": f"{t}\n", "deploy/run.sh": f"{t}\n"}, "medium")
    got = p.do("topic_integrate", topic=tid)
    assert got["status"] == "合并冲突" and set(got["conflicts"]) == {"calc.py", "deploy/run.sh"} and not leftover()
    assert "待合入" in refused(p, tid)

    # 合并到一半出错或服务被杀：记为失败，可以直接重来
    tid = topic(p, "中断", "--no-auto-deploy")
    pair(p, tid)
    folder = p.home / "data/integrations"
    folder.mkdir(exist_ok=True)
    folder.chmod(0o500)
    try:
        assert p.do("topic_integrate", topic=tid)["status"] == "合入失败"
    finally:
        folder.chmod(0o700)
    ready(p, tid)
    p.kill()
    p.sql("update integration set status='合并中', `commit`=null, run=null where n=(select max(n) from integration)")
    p.ap("up")
    assert integ(p, tid)["status"] == "合入失败" and "中断" in integ(p, tid)["error"]
    ready(p, tid)
    assert not leftover() and git(repo, "rev-parse", "HEAD") == head

    # 用户没提交的改动、被忽略的本地文件，都不会被覆盖
    (repo / "calc.py").write_text("还没写完\n")
    assert "未提交改动" in refused(p, tid) and (repo / "calc.py").read_text() == "还没写完\n"
    git(repo, "checkout", "-q", "calc.py")
    local = topic(p, "本地文件", "--no-auto-deploy")
    one(p, local, "local.env")
    ready(p, local)
    assert "local.env" in refused(p, local) and integ(p, local)["status"] == "待合入"
    assert (repo / "local.env").read_text() == "本机密钥\n" and git(repo, "rev-parse", "HEAD") == head
    assert git(repo, "status", "--porcelain") == ""
    with ThreadPoolExecutor(4) as pool:  # 同时合入四次，只写入一次
        got = list(pool.map(lambda _: merge(p, tid), range(4)))
    assert [x.json().get("status") for x in got] == ["已合入"] * 4 and sum(not x.json().get("existing") for x in got) == 1 and (repo / "a.txt").exists()


DOCKER = """#!/bin/sh
echo "$@" >> "{home}/docker.log"
if [ "$1" = ps ]; then exit 0; fi
for last; do :; done
if [ "$1" = build ]; then
  [ -s "$last/ready" ] || {{ echo "没有先执行准备命令"; exit 1; }}
  [ ! -e "$last/broken" ] || {{ echo "构建出错"; exit 1; }}
fi
echo sha256:1
"""


def test_images_are_built_before_the_change_reaches_main(p, repo):
    tool(p, "docker", DOCKER.format(home=p.home))
    ready_file = lambda x: [{"name": "准备", "cmd": ["sh", "-c", f'echo "$AP_COMMIT" | grep . > {x}/ready']}]  # noqa: E731
    setup(p, repo, risk_high=[], verify=[{"name": "单测", "cmd": ["true"]}, {"name": "全量", "cmd": ["true"]}],
          verify_profiles={"light": {"match": ["web/**"], "steps": ["单测"]}},
          services={x: {"image": f"demo-{x}", "context": x, "paths": [f"{x}/**"], "prepare": ready_file(x)} for x in ("web", "api")},
          environments={"prod": {"use": "docker", "project": "demo", "production": True, "approve": "agent", "baseline": git(repo, "rev-parse", "HEAD"), "health": {"cmd": ["true"]}}})

    def calls():
        """返回构建过的服务目录、构建出的标签、删除过的标签，并清空记录。"""
        path = p.home / "docker.log"
        rows = [x.split() for x in path.read_text().splitlines()] if path.exists() else []
        path.unlink(missing_ok=True)
        made = [x for x in rows if x[0] == "build"]
        return [x[-1].rsplit("/", 1)[-1] for x in made], {x[x.index("-t") + 1] for x in made}, {y for x in rows if x[0] == "rmi" or x[:2] == ["image", "rm"] for y in x}

    def integrated(name, file, status="待合入"):
        tid = topic(p, name)
        one(p, tid, file)
        p.until(lambda: integ(p, tid).get("status") == status, 25)
        run = integ(p, tid)["run"]
        return tid, run, dict(p.sql("select name, state from step where run=?", int(run.removeprefix("RUN-"))))

    def executed(run, phase):
        checks = p.do("run_status", reference=run)["steps"]
        return {x["name"] for x in checks
                if x["manifest"]["phase"] == phase and x["attempts"][-1]["status"] == "passed"}

    # 构建失败：停在合入之前，主线不动，写明是哪个服务
    main = git(repo, "rev-parse", "HEAD")
    tid, _, steps = integrated("坏", "web/broken", "验证失败")
    assert steps["构建 web"] == "fail" and "构建 api" not in steps
    assert "构建 web" in integ(p, tid)["error"] and merge(p, tid).status_code == 409 and git(repo, "rev-parse", "HEAD") == main
    calls()

    # 不涉及服务：集成检查通过，不构建
    tid, _, steps = integrated("文档", "doc.md")
    assert steps["单测"] == "pass" and calls()[0] == []
    assert merge(p, tid).status_code == 200

    # 正式测试覆盖全部步骤，集成仍须独立验证，只构建受影响的服务并删除临时标签
    tid, run, steps = integrated("接口", "api/a")
    assert steps["单测"] == steps["全量"] == steps["构建 api"] == "pass" and "构建 web" not in steps
    assert executed(run, "integration") >= {"单测", "全量"}
    built, made, gone = calls()
    assert built == ["api"] and made and made <= gone
    assert merge(p, tid).status_code == 200

    # 正式测试只跑了精简档，集成和生产准备各自完成全量检查
    tid, run, steps = integrated("页面", "web/a")
    assert steps["全量"] == steps["构建 web"] == "pass" and "构建 api" not in steps
    assert merge(p, tid).status_code == 200
    release = p.do("release", project="demo-app", env="prod")
    assert release["tests_reused"] is None and release["run"] != run
    assert ended(p, release["run"])["status"] == "通过"
    assert executed(release["run"], "release_prepare") >= {"单测", "全量"}
