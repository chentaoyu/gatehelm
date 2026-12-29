"""执行可靠：清单第 17 至 20 条。增减用例的规则见 docs/TESTING.md。"""
import os
import sqlite3
import subprocess
import time
from contextlib import closing

from conftest import add, deliver, ended, git, setup, work, write

from ap import pipeline


def alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    return True


def script(name, text, **more):
    return {"name": name, "cmd": ["sh", "-c", text], **more}


def engine(p, q, *a):
    """改执行引擎自己的记录，还原断电留下的状态。"""
    with closing(sqlite3.connect(p.home / "data/pipeline.sqlite", timeout=10)) as c, c:
        assert c.execute(q, a).rowcount > 0


def held(p, name):
    """登记自己的进程号和一个后台子进程，然后一直等到放行。"""
    return f"echo {name} >> {p.home}/marks; sleep 60 & echo $$ $! > {p.home}/pids; while [ ! -e {p.home}/go ]; do sleep 0.05; done; echo {name}-end >> {p.home}/marks"


def pids(p):
    return p.until(lambda: (p.home / "pids").exists() and len(x := (p.home / "pids").read_text().split()) == 2 and x, 15)


def trial(p, t):
    return p.do("test", task=t, trial=True, rerun=True)["run"]


def test_killed_service_resumes_without_repeating_finished_work(p, repo):
    marks = p.home / "marks"
    setup(p, repo, verify=[script("先完成", f"echo first >> {marks}"), script("中断", held(p, "slow")), script("最后", f"echo last >> {marks}")])
    t = add(p, None, "a.txt")
    p.do("dispatch", task=t, tool="Codex")
    write(p, t, {"a.txt": "1\n"})
    run = trial(p, t)
    old = pids(p)
    p.kill()
    (p.home / "pids").unlink()
    p.ap("up")
    assert not any(map(alive, old))
    (p.home / "go").touch()
    got = ended(p, run)
    # 未确认的占用不重放，独立检查照常收集，整次验证不能通过。
    assert got["status"] == "失败" and "结果未知" in got["failures"][0]["message"]
    assert marks.read_text().split() == ["first", "slow", "last"]

    # 声明不能重复的步骤：中断后停下等人处理
    marks.unlink()
    (p.home / "go").unlink()
    p.config("demo-app", verify=[script("只能一次", held(p, "once"), repeatable=False)])
    p.do("trust", project="demo-app", reason="可以")
    run = trial(p, t)
    pids(p)
    p.kill()
    p.ap("up")
    (p.home / "go").touch()
    got = ended(p, run)
    assert got["status"] == "失败" and "停止重放" in got["failures"][0]["message"]
    assert marks.read_text().split() == ["once"]

    # 每一步都已写进业务库、引擎还没记下结果时断电：不重做，也不改结论
    marks.unlink()
    p.config("demo-app", verify=[script("记一次", f"echo x >> {marks}"), script("等", held(p, "wait"))])
    p.do("trust", project="demo-app", reason="可以")
    (p.home / "go").unlink()
    (p.home / "pids").unlink()
    run = trial(p, t)
    pids(p)
    p.kill()
    engine(p, "delete from operation_outputs where workflow_uuid=?", run)
    (p.home / "go").touch()
    p.until(lambda: "wait-end" in marks.read_text())  # 命令已经做完，只差引擎的记录
    # 模拟业务库已提交的成功回执，保留该次执行的真实清单与文件摘要。
    p.sql("""update step set state='pass', exit_code=0, process=null,
             spec=json_set(spec, '$.scope_attempts[#-1].status', 'passed', '$.scope_attempts[#-1].exitCode', 0)
             where run=? and state='running'""", int(run[4:]))
    p.ap("up")
    assert ended(p, run)["status"] == "通过" and marks.read_text().split() == ["x", "wait", "wait-end"]


def test_cancel_and_timeout_stop_every_child_and_nothing_else(p, repo):
    setup(p, repo, verify=[script("长", held(p, "x"))])
    t = add(p, None, "a.txt")
    p.do("dispatch", task=t, tool="Codex")
    write(p, t, {"a.txt": "1\n"})
    run = trial(p, t)
    got = pids(p)
    assert p.do("run_cancel", run=run)["status"] == "已取消"
    p.until(lambda: not any(map(alive, got)))
    assert not (p.home / "data/runs" / run / "src").exists()

    for limit, go, status in ((1, False, "失败"), (60, True, "通过")):  # 超时，以及正常结束但留下后台子进程
        (p.home / "pids").unlink()
        if go:
            (p.home / "go").touch()
        p.config("demo-app", verify=[script("长", held(p, "x"), timeout_s=limit)])
        p.do("trust", project="demo-app", reason="可以")
        assert ended(p, trial(p, t))["status"] == status
        got = pids(p)
        p.until(lambda got=got: not any(map(alive, got)))

    # 进程号已经被别的程序占用时，启动时间对不上，不能结束它
    with subprocess.Popen(["cat"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True) as other:
        try:
            pipeline.stop_group(f"{other.pid} Thu Jan  1 00:00:00 1970")
            other.stdin.write(b"ok\n")
            other.stdin.flush()
            assert other.stdout.readline() == b"ok\n"  # 还能应答，说明没有收到结束信号
        finally:
            other.kill()


def test_queue_limits_priority_and_released_slots(p, repo):
    setup(p, repo, verify=[script("等", f"echo ${{AP_RUN_DIR##*/}} >> {p.home}/order; while [ ! -e {p.home}/open ] && [ ! -e {p.home}/${{AP_RUN_DIR##*/}} ]; do sleep 0.05; done")])
    order = lambda: (p.home / "order").read_text().split() if (p.home / "order").exists() else []  # noqa: E731
    p.do("queue_config", total=3, project="demo-app", limit=1)
    ts = [add(p, None, f"{x}.txt") for x in "abcd"]
    for x, t in zip("abc", ts, strict=False):
        p.do("dispatch", task=t, tool="Codex")
        write(p, t, {f"{x}.txt": "1\n"})
    deliver(p, ts[3], {"d.txt": "1\n"})
    p.do("review", task=ts[3], verdict="pass", exempt="单行")
    first = trial(p, ts[0])
    p.until(lambda: order() == [first])
    second, stale = trial(p, ts[1]), trial(p, ts[2])
    formal = p.do("test", task=ts[3])["run"]
    write(p, ts[2], {"c.txt": "2\n"})
    newer = trial(p, ts[2])
    assert p.do("run_status", run=stale)["status"] == "已取消"
    rows = p.do("queue_status")
    assert [x["run"] for x in rows["执行中"]] == [first] and [x["run"] for x in rows["排队中"]] == [formal, second, newer]
    time.sleep(1.2)  # 要证明没有多放行，只能等调度器核对完一轮，它每秒一轮
    assert order() == [first]
    p.do("queue_config", project="demo-app", limit=2)
    p.until(lambda: order() == [first, formal])
    p.do("queue_config", total=2, project="demo-app", limit=3)  # 项目上限放开后，总上限仍然有效
    time.sleep(1.2)
    assert order() == [first, formal]
    (p.home / formal).touch()
    p.until(lambda: order() == [first, formal, second])

    # 流程自身异常终止：引擎已报错、业务库仍写着运行中，也要让出名额
    p.kill()
    p.sql("update step set state='pending', attempts=0, process=null, started_at=null where run=?", int(first[4:]))
    engine(p, "update workflow_status set status='ERROR' where workflow_uuid=?", first)
    (p.home / "open").touch()
    p.ap("up")
    got = ended(p, first)
    assert got["status"] == "失败" and "ERROR" in got["failures"][0]["message"]
    # second 在停机前已经启动，newer 还在排队。前者不重放，后者正常接手空位。
    interrupted = ended(p, second)
    assert interrupted["status"] == "失败" and "结果未知" in interrupted["failures"][0]["message"]
    assert ended(p, newer)["status"] == "通过"
    assert order() == [first, formal, second, newer]


def test_failed_or_lost_workers_are_reported_once_and_never_duplicated(p, repo):
    setup(p, repo)
    t = add(p, None, "a.txt")
    status = lambda: p.do("show", task=t)["status"]  # noqa: E731
    row = lambda d: next(x for x in p.state()["tasks"][0]["dispatches"] if x["id"] == d)  # noqa: E731

    p.launch(t, code=1, fail='{"ok":false,"error":{"message":"agent missing","failedStage":"agent_readiness"}}')
    assert status() == "就绪"  # 确认没启动才退回
    told = lambda words: sum(words in e["text"] for e in p.state()["events"])  # noqa: E731
    assert told("启动失败") == 1
    d = p.launch(t, fail='{"ok":false,"result":{"dispatchId":"orca-2","state":"outcome_unknown"}}')["dispatch"]
    assert status() == "执行中"
    assert p.launch(t)["existing"] is True and "已经启动" in p.no("prepare_worker", dispatch=d)
    p.show(liveness="exited", state="stopped")
    p.do("worker_ended", dispatch=d, reason="已停止")

    p.show(liveness="live", state="running")
    before = (p.home / "orca.log").read_text().count("worker-start")
    d = p.launch(t)["dispatch"]
    p.until(lambda: row(d)["state"] == "running")
    assert "还在运行" in p.no("worker_ended", dispatch=d, reason="停了")
    p.show(liveness="exited", state="stopped")
    p.until(lambda: row(d)["state"] == "lost")
    looks = lambda: (p.home / "orca.log").read_text().count("worker-show")  # noqa: E731
    seen = looks()
    p.until(lambda: looks() >= seen + 3)  # 监控又完整核对了两轮，也不能重复报告
    assert len([e for e in p.state()["events"] if e["text"].startswith(f"{d} ") and "需要核实" in e["text"]]) == 1
    assert told("启动失败") == told("启动结果不明，需要核实") == 1
    assert (p.home / "orca.log").read_text().count("worker-start") == before + 1 and status() == "执行中"
    assert git(work(p, t), "status", "--porcelain") == ""

    # Orca 明确说任务没有送达：清掉残留会话，自动重试一次；还不行就报错，不再继续
    log = lambda word: (p.home / "orca.log").read_text().count(word)  # noqa: E731
    busy = '{"ok":false,"result":{"dispatchId":"orca-9","state":"failed","failedStage":"dispatch_input","lastError":"稍后再试"}}'
    t, starts = add(p, None, "b.txt"), log("worker-start")
    p.show(liveness="live", state="running")  # 上面留下的“已退出”会让监控把新的 Worker 也报成失联
    p.env["FAKE_FAIL_UNTIL"] = str(starts + 1)
    d = p.launch(t, fail=busy)["dispatch"]
    ds = next(x for x in p.state()["tasks"] if x["id"] == t)["dispatches"]
    assert status() == "执行中" and [x["id"] for x in ds if x["state"] == "running"] == [d] and len(ds) == 2
    assert log("worker-start") == starts + 2 and log("worker-release --dispatch orca-9") == 1
    t, starts = add(p, None, "c.txt"), log("worker-start")
    p.env["FAKE_FAIL_UNTIL"] = "999"
    assert "没有启动" in str(p.launch(t, code=1, fail=busy)) and status() == "就绪" and log("worker-start") == starts + 2
