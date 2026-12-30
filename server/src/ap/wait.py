"""按目标对象粒度等待运行、发布与集成状态变化。先订阅再读状态，不占数据库事务或同步请求线程。"""
import asyncio
import json
import logging
import math
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import httpx

from . import config, deploy, integration, pipeline, state_events, updater
from .config import Refused
from .core import Actor, get, number
from .db import Integration, Release, Run, read
from .workers import check_worker

VALID_KINDS = frozenset({"run", "release", "integration"})
PREFIX = {"run": "RUN", "release": "REL", "integration": "INT"}
MAX_WAIT_SECONDS = 86400.0
ACTIVE_RUN_STATUSES = frozenset({"运行中", "准备中", "部署中", "退回中"})
ACTIVE_RELEASE_STATUSES = frozenset({"准备中", "部署中", "退回中"})
ACTIVE_INTEGRATION_STATUSES = frozenset({"合并中"})
_RECONNECT_BACKOFFS = (0.1, 0.2, 0.4, 0.8, 1.0)
_logger = logging.getLogger(__name__)


class WaitParamError(ValueError):
    """等待接口参数无效（映射为 HTTP 422）。"""


class WaitForbiddenError(PermissionError):
    """调用方无权等待该对象（映射为 HTTP 403）。"""


@dataclass(frozen=True)
class WaitTarget:
    kind: str
    n: int
    target: str
    keys: frozenset[str]
    steady_keys: frozenset[str]


def parse_params(kind: str, target: str, timeout_raw: str) -> tuple[str, int, str, float]:
    """校验等待接口路径与查询参数。"""
    if kind not in VALID_KINDS:
        raise WaitParamError("参数不正确：kind 须为 run、release 或 integration")
    try:
        timeout = float(timeout_raw)
    except (TypeError, ValueError) as exc:
        raise WaitParamError("参数不正确：timeout 须为数字") from exc
    if not math.isfinite(timeout) or not 0.0 <= timeout <= MAX_WAIT_SECONDS:
        raise WaitParamError(f"参数不正确：timeout 须在 0 到 {int(MAX_WAIT_SECONDS)} 秒之间")
    cleaned = target.strip()
    try:
        n = number(cleaned, PREFIX[kind])
    except Refused as exc:
        raise WaitParamError(exc.message) from exc
    return kind, n, cleaned, timeout


def prepare(actor: Actor, kind: str, n: int, target: str) -> WaitTarget:
    """校验权限与目标存在性，并返回需要订阅的对象粒度键集合。"""
    if actor.kind == "user":
        raise WaitForbiddenError("只有命令行会话可以等待对象状态")
    if actor.kind == "worker":
        if kind != "run":
            raise WaitForbiddenError("Worker 不能执行这个操作")
        try:
            check_worker(actor, "run_status", {"run": target})
        except Refused as exc:
            if exc.message.startswith("没有这个"):
                raise
            raise WaitForbiddenError(exc.message) from exc

    with read() as s:
        if kind == "run":
            r = get(s, Run, n, "运行")
            steady = frozenset({f"run:{n}"})
            keys = frozenset({f"run:{n}", f"queue:{r.project}", "queue_config"}) if r.release is None else steady
            return WaitTarget(kind, n, target, keys, steady)
        if kind == "release":
            get(s, Release, n, "部署")
            keys = frozenset({f"release:{n}"})
            return WaitTarget(kind, n, target, keys, keys)
        item = get(s, Integration, n, "集成")
        keys = frozenset({f"integration:{n}", f"topic_integration:{item.topic}"})
        return WaitTarget(kind, n, target, keys, keys)


def read_receipt(actor: Actor, spec: WaitTarget) -> dict:
    """复用现有只读状态回执；每次读取独立短事务，等待期间不占连接或线程。"""
    if spec.kind == "run":
        return pipeline.run_status(actor, run=spec.target)
    if spec.kind == "release":
        return deploy.release_status(actor, release=spec.target)
    with read() as s:
        return integration.integration_view(get(s, Integration, spec.n, "集成"))


def is_active(kind: str, receipt: dict) -> bool:
    status = receipt.get("status")
    if kind == "run":
        return status in ACTIVE_RUN_STATUSES
    if kind == "release":
        return status in ACTIVE_RELEASE_STATUSES
    return status in ACTIVE_INTEGRATION_STATUSES


def format_sse(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


async def stream_events(actor: Actor, spec: WaitTarget, timeout: float) -> AsyncIterator[str]:
    """先订阅目标键再读状态；静止期零查询、零周期心跳；按一次性截止、变更或断开退出。"""
    deadline = time.monotonic() + timeout
    last_queue = None
    with state_events.subscribe_targets(spec.keys) as sub:
        try:
            while True:
                sub.arm()
                receipt = await asyncio.to_thread(read_receipt, actor, spec)
                if not is_active(spec.kind, receipt):
                    yield format_sse("done", receipt)
                    return
                if spec.kind == "run":
                    queue = receipt.get("queue")
                    if queue:
                        if timeout > 0 and queue != last_queue:
                            last_queue = queue
                            yield format_sse("queue", receipt)
                    else:
                        sub.set_keys(spec.steady_keys)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    yield format_sse("timeout", receipt)
                    return
                outcome = await sub.wait(remaining)
                if outcome == "shutdown":
                    return
                if outcome == "timeout":
                    final_receipt = await asyncio.to_thread(read_receipt, actor, spec)
                    event_name = "done" if not is_active(spec.kind, final_receipt) else "timeout"
                    yield format_sse(event_name, final_receipt)
                    return
        except Refused as exc:
            body = {k: v for k, v in {"error": exc.message, "missing": exc.missing, "next": exc.next}.items() if v}
            yield format_sse("error", body)
        except Exception:
            _logger.exception("等待 %s 状态时发生内部错误", spec.target)
            yield format_sse(
                "error",
                {
                    "error": "服务出错 500",
                    "status": 500,
                    "next": f"看 {config.DATA / 'server.log'}",
                },
            )


def _connection_refused(error: BaseException | None) -> bool:
    while error:
        if isinstance(error, ConnectionRefusedError):
            return True
        error = error.__cause__ or error.__context__
    return False


def _raise_disconnect(stream_error: BaseException | None, fail: Callable[[dict, int], None]) -> None:
    if isinstance(stream_error, httpx.ConnectError):
        fail({"error": "平台服务没有运行", "next": "ap up"}, 3)
        raise RuntimeError("unreachable")
    if stream_error is not None:
        raise stream_error
    raise httpx.RemoteProtocolError("等待连接已断开")


def wait_target(
    kind: str,
    target: str,
    seconds: float,
    *,
    url: str,
    data_dir: Path,
    headers_fn: Callable[[], dict[str, str]],
    fail: Callable[[dict, int], None],
    on_queue: Callable[[dict], None] | None = None,
) -> dict:
    """CLI 客户端按事件等待：单次长连覆盖截止时间，断线后保留总截止时间重连不重复执行。"""
    end = time.monotonic() + max(0.0, float(seconds))
    connected_once = False
    reconnect_failures = 0
    final_read_pending = False
    path = f"/api/wait/{kind}/{quote(target, safe='')}"

    while True:
        remaining = max(0.0, end - time.monotonic())
        is_final_read = final_read_pending or remaining <= 0.0
        if is_final_read:
            remaining = 0.0
            final_read_pending = False
        final_slice = remaining <= MAX_WAIT_SECONDS
        req_timeout = remaining if final_slice else MAX_WAIT_SECONDS
        try:
            headers = headers_fn()
        except FileNotFoundError as exc:
            fail({"error": "平台服务没有运行", "next": "ap up"}, 3)
            raise RuntimeError("unreachable") from exc

        started = time.time_ns()
        http_timeout = httpx.Timeout(connect=10.0, write=10.0, pool=10.0, read=max(15.0, req_timeout + 15.0))
        sliced_timeout = False
        stream_error: BaseException | None = None
        try:
            with httpx.Client(trust_env=False, timeout=http_timeout) as client:
                with client.stream("GET", f"{url}{path}", params={"timeout": f"{req_timeout:.3f}"}, headers=headers) as r:
                    if r.status_code >= 400:
                        raw = r.read()
                        ct = r.headers.get("content-type", "")
                        body = json.loads(raw) if "json" in ct and raw else {
                            "error": f"服务出错 {r.status_code}",
                            "next": f"看 {data_dir / 'server.log'}",
                        }
                        if r.status_code == 409 and body.get("error") == updater.FROZEN_ERROR and updater.wait_for_retry(data_dir, started):
                            reconnect_failures = 0
                            final_read_pending = False
                            continue
                        fail(body, 2 if r.status_code < 500 else 1)
                        raise RuntimeError("unreachable")
                    connected_once = True
                    event_name: str | None = None
                    data_lines: list[str] = []
                    for line in r.iter_lines():
                        if line == "":
                            if event_name is not None and data_lines:
                                payload = json.loads("\n".join(data_lines))
                                if event_name == "queue":
                                    if on_queue:
                                        on_queue(payload)
                                elif event_name == "done":
                                    return payload
                                elif event_name == "timeout":
                                    if final_slice:
                                        return payload
                                    sliced_timeout = True
                                    break
                                elif event_name == "error":
                                    status = payload.pop("status", None)
                                    code = 1 if isinstance(status, int) and status >= 500 else 2
                                    if code == 1 and "next" not in payload:
                                        payload["next"] = f"看 {data_dir / 'server.log'}"
                                    fail(payload, code)
                                    raise RuntimeError("unreachable")
                            event_name = None
                            data_lines = []
                        elif line.startswith("event:"):
                            event_name = line[6:].strip()
                        elif line.startswith("data:"):
                            data_lines.append(line[5:].lstrip())
            if sliced_timeout:
                reconnect_failures = 0
                final_read_pending = False
                continue
        except (httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError, httpx.ReadTimeout) as exc:
            stream_error = exc

        # 更新冻结或服务重启期间等待解冻后立即重连（安装版既有 updater.wait_unfrozen 逻辑）
        if (stream_error is None or _connection_refused(stream_error) or isinstance(stream_error, (httpx.ReadError, httpx.RemoteProtocolError))) and updater.wait_for_retry(data_dir, started):
            reconnect_failures = 0
            final_read_pending = False
            continue

        if isinstance(stream_error, httpx.ConnectError) and not connected_once:
            fail({"error": "平台服务没有运行", "next": "ap up"}, 3)
            raise RuntimeError("unreachable")

        if is_final_read:
            _raise_disconnect(stream_error, fail)

        reconnect_failures += 1
        if reconnect_failures > len(_RECONNECT_BACKOFFS):
            _raise_disconnect(stream_error, fail)

        delay = _RECONNECT_BACKOFFS[reconnect_failures - 1]
        left = end - time.monotonic()
        if left <= delay:
            final_read_pending = True
        if left > 0:
            time.sleep(min(delay, left))
