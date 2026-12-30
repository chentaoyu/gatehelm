"""主会话按平台回执推进一项任务。只有服务端保存进度、判定证据能否复用。"""
import sys
import time
from functools import partial

import httpx

from . import cli, limits
from .config import Refused
from .db import Integration
from .integration import ACTIVE_INT, _todo


def _refuse(data: dict, code: int):
    """保留接口的缺项和下一步，等补上当前进度后统一输出。"""
    raise Refused(data.get("error") or f"请求失败（{code}）", data.get("missing"), data.get("next"))


call = partial(cli.call, fail=_refuse)


def _snapshot(task: str) -> tuple[dict, dict]:
    state = cli.request("GET", "/api/state", fail=_refuse)
    row = next((t for t in state["tasks"] if t["id"] == task), None)
    if not row:
        raise Refused(f"没有任务 {task}", next="ap tasks")
    return row, state


def _notes(values: list[str], count: int) -> dict[int, str]:
    notes = {}
    for value in values:
        key, _, text = value.partition("=")
        key, text = key.strip(), text.strip()
        try:
            item = int(key) if key.isdecimal() else 0
        except ValueError:  # 超过 Python 的整数转换长度上限
            item = 0
        if not 1 <= item <= count:
            raise Refused(f"--note 须写 序号=依据，序号范围为 1 到 {count}")
        if item in notes:
            raise Refused(f"--note 第 {item} 条重复")
        if not text:
            raise Refused(f"--note 第 {item} 条依据为空")
        limits.check((f"--note 第 {item} 条", text, limits.REASON))
        notes[item] = text
    return notes


def _wait(result: dict, run: str, deadline: float):
    stage = result["stage"]
    print(stage, run, file=sys.stderr, flush=True)
    receipt = cli.wait_for(run, max(0, deadline - time.monotonic()), fail=_refuse)
    if receipt["status"] == "运行中":
        raise Refused(f"{stage}等待超时，{run} 仍在运行", next=f"ap run {run} --wait，或重试原命令")
    if receipt["status"] != "通过":
        if stage == "集成验证":
            result["integrationStatus"] = "验证失败"
        reasons = [f"{x['name']}：{x['message']}" for x in receipt.get("failures", [])]
        raise Refused(f"{stage}{receipt['status']}", reasons, receipt.get("excerpt") or f"ap run {run}")


def _close(result: dict, row: dict, notes: dict[int, str], risk: str, deadline: float) -> dict | None:
    task = row["id"]
    if row["status"] != "accept" or not row.get("testReview"):
        action = f"ap dispatch {task} --review --auto" if row["status"] == "review" else f"ap show {task}"
        raise Refused("任务尚未通过审查，不能验收", next=action)

    result["stage"] = "正式测试"
    # test 本身按任务、修订、提交、测试和配置复用运行中或通过的正式运行。
    test = call("test", task=task)
    result.update(run=test["run"], reused=test.get("reused", False))
    _wait(result, test["run"], deadline)

    # 等待期间可能已有人登记依据，或主会话修订了标准。不能把原序号套到新标准上。
    result["stage"] = "验收"
    fresh, _ = _snapshot(task)
    if (any(fresh.get(k) != row.get(k) for k in ("status", "milestone", "delivery", "testReview"))
            or [c["text"] for c in fresh["criteria"]] != [c["text"] for c in row["criteria"]]):
        raise Refused("等待期间任务已变化，请重新核对")
    result["accepted"] = []
    for i, criterion in enumerate(fresh["criteria"], 1):
        if criterion["state"] == "pass":
            continue
        proof = {"note": notes[i]} if i in notes else {"run": test["run"]}
        call("accept", task=task, item=i, **proof)
        result["accepted"].append(i)
    result["stage"] = "关闭"
    auto = call("close", task=task, risk_left=risk).get("integration")
    result["status"] = "已关闭"
    if auto and "status" not in auto:
        result["stage"] = "集成"
        raise Refused(auto["error"], next=f"ap topic integrate {result['topic']}")
    return auto


def _record(result: dict, current: dict):
    result.update(integration=current.get("id") or current.get("integration"),
                  integrationRun=current.get("run"), integrationStatus=current.get("status"), commit=current.get("commit"))


def _landed(result: dict, merged: dict):
    result.update(stage="合入", status="已合入", integrationStatus="已合入")
    for key in ("integration", "commit", "branch", "release", "version", "policy", "warning", "releaseSkipped", "followUpFailed"):
        if merged.get(key):
            result[key] = merged[key]
    result["next"] = merged.get("next") or (f"ap rel {merged['release']}" if merged.get("release") else f"ap report {result['project']}")


def _waiting(result: dict, state: dict) -> bool:
    waiting = [t["id"] for t in state["tasks"] if t.get("milestone") == result["topic"]
               and t["status"] not in ("done", "archived", "cancelled")]
    if waiting:
        result.update(status="已关闭，等待同主题任务", waiting=waiting, next=f"ap topic show {result['topic']}")
    return bool(waiting)


def _merge(result: dict, current: dict | None, no_deploy: bool, deadline: float):
    topic = result["topic"]
    integrate = f"ap topic integrate {topic}"
    merge = f"ap topic merge {topic}" + (" --no-deploy" if no_deploy else "")
    retried = False
    while True:
        result["stage"] = "集成"
        if not current:
            current = call("topic_integrate", topic=topic)
        _record(result, current)
        status = current["status"]
        if status in ("合并中", "验证中"):
            if status == "合并中":
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Refused("等待合并超时，请重试原命令", next=f"ap topic show {topic}")
                waited = cli.wait_integration(result["integration"], remaining, fail=_refuse)
                if waited["status"] == "合并中":
                    raise Refused("等待合并超时，请重试原命令", next=f"ap topic show {topic}")
            else:
                result["stage"] = "集成验证"
                _wait(result, current["run"], deadline)
            # 等待期间可能增加任务或更换集成，重新读结构化状态。
            row, state = _snapshot(result["task"])
            latest = next(t["integration"] for t in state["milestones"] if t["id"] == topic)
            if row.get("milestone") != topic or not latest or latest["id"] != result["integration"]:
                raise Refused("等待期间集成已变化，请重新核对", next=f"ap topic show {topic}")
            if latest["status"] == "待合入" and _waiting(result, state):
                _record(result, latest)
                return
            current = latest
            continue
        if status == "已合入":
            if current.get("existing") and current.get("next"):
                raise Refused("上一批合入后还有待办，本次尚未集成", next=current["next"])
            if not _todo(Integration(error=current.get("error"))):
                return _landed(result, current)
            # 最新集成已写入主线，合入接口只会接着做同步和发布。
            result["status"] = "已合入"
        elif status != "待合入":
            raise Refused(f"{status}：{current.get('error') or '请检查集成记录'}", current.get("conflicts"), integrate)
        result["stage"] = "合入"
        try:
            merged = call("topic_merge", topic=topic, auto_deploy=not no_deploy)
        except Refused as exc:
            # 合入门禁仅在主题任务变化时同时返回重新集成命令和具体缺项。
            if status == "待合入" and not retried and exc.next == integrate and exc.missing:
                retried = True
                current = None
                continue
            if "ap " not in (exc.next or ""):
                exc.next = f"{exc.next or '处理后重试'}：{merge}"
            raise
        _landed(result, merged)
        if why := merged.get("followUpFailed"):
            raise Refused(f"已合入，后续处理失败：{why}", next=merge)
        return


def _topic(result: dict, row: dict, state: dict, no_deploy: bool, deadline: float, auto: dict | None):
    topic, project = result["topic"], result["project"]
    view = next(t for t in state["milestones"] if t["id"] == topic)
    current = view["integration"]
    landed = next((x for x in view["integrations"] if x["status"] == "已合入" and row["id"] in x["tasks"]), {})
    if landed or row.get("delivery", {}).get("merged"):
        if landed and current and landed["id"] == current["id"]:
            return _merge(result, landed, no_deploy, deadline)
        _record(result, landed)
        return _landed(result, landed)
    if _waiting(result, state):
        return
    result["stage"] = "集成"
    if next(p for p in state["projects"] if p["id"] == project)["paused"]:
        if current and current["status"] != "已合入":
            _record(result, current)
        raise Refused(f"项目 {project} 已暂停，未合入", next=f"确认继续后用 ap pause {project} 恢复，再重试原命令")
    # 旧记录只复用在途集成。本次关闭触发的集成即使已失败，也要原样报告，等下次再试。
    if auto and (not current or current["id"] != auto["integration"]):
        raise Refused("关闭后集成已变化，请重新核对", next=f"ap topic show {topic}")
    if current and current["status"] not in ACTIVE_INT:
        current = None
    _merge(result, auto or current, no_deploy, deadline)


def finish_task(task: str, risk: str | None, values: list[str], no_deploy: bool, seconds: int) -> dict:
    result = {"task": task, "stage": "预检"}
    deadline = time.monotonic() + seconds
    try:
        if not risk or not risk.strip():
            raise Refused("请用 --risk-left 写明剩余风险", next=f"ap finish {task} --risk-left 剩余风险")
        if seconds < 0:
            raise Refused("--seconds 不能为负数")
        row, state = _snapshot(task)
        result.update(project=row["project"], topic=row.get("milestone"), taskCommit=row.get("delivery", {}).get("commit"))
        notes = _notes(values, len(row["criteria"]))
        if blocking := [f["text"] for f in row["findings"] if f["blocking"] and not f.get("resolution")]:
            raise Refused("还有阻断问题未处理", blocking)
        auto = None
        if row["status"] not in ("done", "archived"):
            auto = _close(result, row, notes, risk, deadline)
            if result["topic"]:
                row, state = _snapshot(task)
                if row.get("milestone") != result["topic"]:
                    raise Refused("任务所属主题已变化，请重新核对")
        else:
            result.update(stage="关闭", status="已关闭", run=row.get("verified", {}).get("run"))
        if result["topic"]:
            _topic(result, row, state, no_deploy, deadline, auto)
        else:
            result["next"] = f"ap report {result['project']}"
    except Refused as exc:
        result.update(error=exc.message, missing=exc.missing, next=exc.next or f"ap show {task}")
    except httpx.HTTPError as exc:
        result.update(error=f"平台请求中断（{type(exc).__name__}），请核对后重试原命令", next=f"ap show {task}")
    return result
