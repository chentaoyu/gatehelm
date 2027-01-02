"""本机 HTTP 服务。命令行通过它读写，看板只读，是唯一的写入方。"""
import asyncio
import hmac
import json
import os
import secrets
import socket
import sys
from contextlib import asynccontextmanager
from urllib.parse import unquote

from fastapi import Body, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from sqlalchemy import text
from sse_starlette.sse import EventSourceResponse

from . import (  # noqa: F401
    clients,
    coordinator_usage,
    integration,
    lease,
    log_stream,
    models,
    monitor,
    onboarding,
    pipeline,
    pod_logs,
    recheck,
    report,
    routing,
    scorecard,
    services,
    state_cache,
    state_events,
    storage_schedule,
    timing,
    topics,
    updater,
    wait,
)
from .config import APP_NAME, APP_VERSION, DATA, PORT, REPO_URL, URL, WEB, WEBSITE_URL, Refused, install_mode
from .core import COMMANDS, Actor, blob, get, inbox, number, state
from .db import Artifact, last_seq, now, open_db, read
from .workers import check_worker, worker_actor

TOKEN_FILE = DATA / "token"
HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
TYPES = {".log": "text/plain; charset=utf-8", ".xml": "text/plain; charset=utf-8", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
         ".webm": "video/webm", ".mp4": "video/mp4"}


def token() -> str:
    if not TOKEN_FILE.exists():
        DATA.mkdir(parents=True, exist_ok=True)
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(32))
    return TOKEN_FILE.read_text()


@asynccontextmanager
async def lifespan(app):
    await asyncio.to_thread(timing.record_startup)
    try:
        yield
    finally:
        state_events.notify_shutdown()


app = FastAPI(title=APP_NAME, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


_posts = 0
_reads = 0


@app.middleware("http")
async def local_only(request: Request, call_next):
    # 核对 Host，防止外部网页借域名解析访问本机服务
    if request.headers.get("host") not in HOSTS:
        return JSONResponse({"error": "只接受本机访问"}, 403)
    if request.method == "POST" and is_dashboard(request):
        if request.url.path not in ("/api/do/run_status", "/api/do/release_preview"):
            return JSONResponse({"error": "看板只读，请由主会话执行操作"}, 403)
    # tasks、项目草案和主题时间线走 GET。带主会话身份时才记操作，普通看板轮询不登记。
    track = request.method == "GET" and request.headers.get("x-ap-session") and not request.headers.get("x-ap-worker")
    actor = who(request) if track else None
    if actor and actor.kind == "agent":
        client = unquote(request.headers.get("x-ap-client-session", ""))
        try:
            coordinator_usage.validate(client)
        except Refused as e:
            return refused(e)
        at = now()
    # 事件循环内登记正在处理的命令。下载结束后先关入口，再复查进行中的工作。
    global _posts, _reads
    post = request.method == "POST" and request.url.path != "/api/update-event"
    read_command = request.method == "GET" and request.url.path != "/api/update-ready" and "authorization" in request.headers
    if (post or read_command) and updater.frozen(DATA):
        return JSONResponse({"error": updater.FROZEN_ERROR}, 409)
    _posts += int(post)
    _reads += int(read_command)
    try:
        response = await call_next(request)
        if actor and actor.kind == "agent" and response.status_code == 200:
            params = request.path_params
            if request.url.path == "/api/state":
                params = {k: request.query_params.get(k) for k in ("project", "topic")}
            elif request.url.path.startswith("/api/topics/"):
                params = {"topic": params.get("id")}
            if params.get("project") or params.get("topic"):
                await asyncio.to_thread(coordinator_usage.record, actor.session, client, "", params, at)
    finally:
        _posts -= int(post)
        _reads -= int(read_command)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    return response


def is_dashboard(request: Request) -> bool:
    return request.headers.get("x-ap-web") == "1" and request.headers.get("origin") in {f"http://{h}" for h in HOSTS}


def who(request: Request) -> Actor | None:
    auth = request.headers.get("authorization", "")
    if request.headers.get("x-ap-worker") == "1" and auth.startswith("Bearer "):
        return worker_actor(auth[7:])
    if auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].encode(), token().encode()):
        return Actor(
            "agent",
            unquote(request.headers.get("x-ap-actor") or "主会话")[:40],
            session=unquote(request.headers.get("x-ap-session") or "")[:80],
        )
    if is_dashboard(request):
        return Actor("user")
    return None


@app.post("/api/do/{name}")
def do(name: str, request: Request, args: dict = Body(default={})):
    actor = who(request)
    if not actor:
        return JSONResponse({"error": "身份无效。Worker 的令牌在派工结束后失效"}, 401)
    f = COMMANDS.get(name)
    if not f:
        return JSONResponse({"error": f"没有这个操作：{name}"}, 404)
    try:
        if actor.kind == "worker":
            check_worker(actor, name, args)
        elif actor.kind == "agent":
            client = unquote(request.headers.get("x-ap-client-session", ""))
            coordinator_usage.validate(client)
            at = now()
            lease.enforce_write_lease(actor, name, args)
        result = f(actor, **{k: v for k, v in args.items() if k != "actor"})
        if name == "queue_config":
            state_events.notify_targets(("queue_config",))
        if actor.kind == "agent" and not (name == "cleanup" and result["preview"]):
            target = {"project": result["project"]} if name == "project_add" else args
            coordinator_usage.record(actor.session, client, name, target, at)
        return result
    except Refused as e:
        return refused(e)
    except ValidationError as e:
        return JSONResponse({"error": "参数不正确", "missing": [f"{'.'.join(map(str, x['loc']))}：{x['msg']}" for x in e.errors()[:5]]}, 422)


def refused(e: Refused) -> JSONResponse:
    return JSONResponse({k: v for k, v in {"error": e.message, "missing": e.missing, "next": e.next}.items() if v}, 409)


def reader(request: Request) -> Actor | None:
    """只读接口的身份。浏览器同源 GET 不带 Origin，改认脚本无法伪造的 Sec-Fetch-Site。"""
    if actor := who(request):
        return actor
    if request.headers.get("x-ap-web") == "1" and request.headers.get("sec-fetch-site") == "same-origin":
        return Actor("user")
    return None


def project_read(actor: Actor | None, fn):
    """接入类只读接口：须有身份，Worker 不可用。"""
    if not actor:
        return JSONResponse({"error": "身份无效"}, 401)
    if actor.kind == "worker":
        return JSONResponse({"error": "Worker 不能执行这个操作"}, 403)
    try:
        return fn()
    except Refused as e:
        return refused(e)


@app.post("/api/projects/probe")
def probe_project(request: Request, args: dict = Body(default={})):
    """导入前预览项目的技术栈、交付形态和配置草案。只读，不写库也不克隆。"""
    path, mode = args.get("path"), args.get("deliveryMode") or args.get("delivery_mode")
    actor = who(request)
    if actor and not (isinstance(path, str) and path and (mode is None or isinstance(mode, str))):
        return JSONResponse({"error": "参数不正确：path 须为字符串"}, 422)
    return project_read(actor, lambda: onboarding.probe(path, mode))


@app.get("/api/projects/{project}/scaffold")
def project_scaffold(project: str, request: Request, mode: str = "", notes: str = ""):
    """起草配置用的提示词、命令和本机可调用的 Agent。只读。"""
    return project_read(reader(request), lambda: onboarding.scaffold(project, mode or None, notes))


@app.get("/api/health")
def health():
    with read() as s:
        s.execute(text("select 1"))
    return {"ok": True, "version": APP_VERSION, "home": str(DATA.parent), "pid": os.getpid(), "seq": last_seq()}


@app.get("/api/meta")
def meta():
    """产品信息和全局命令的安装情况。"""
    cli = clients.shim_status()
    return {"name": APP_NAME, "version": APP_VERSION, "installMode": install_mode(), "repoUrl": REPO_URL, "websiteUrl": WEBSITE_URL, "home": str(DATA.parent),
            "cliInstalled": cli["installed"], "cliInPath": cli["inPath"], "cliBinDir": cli["binDir"]}


@app.get("/api/clients")
def get_clients():
    """只读探测本机的 Agent 客户端和基础工具。"""
    return clients.clients_overview()


@app.get("/api/update-status")
def update_status():
    return updater.status(DATA)


@app.get("/api/update-ready")
def update_ready(request: Request, auto: bool = False):
    actor = who(request)
    if not actor or actor.kind != "agent" or not actor.session:
        return JSONResponse({"error": "只有主会话能检查更新条件"}, 403)
    try:
        if _posts or (auto and _reads):
            raise Refused("其他命令正在执行，请稍后更新")
        return updater.ready(actor.session, auto)
    except Refused as e:
        return JSONResponse({"error": e.message, "busy": True}, 409) if auto else refused(e)


@app.get("/api/update-check")
def update_check(force: bool = False):
    """查询有没有新版本。查询失败写在 error 里，不报错。"""
    result = clients.check_latest_version(force=force)
    if force and result.get("hasUpdate") and install_mode() == "installed":
        state_events.notify_update("check", target=result.get("latest"))
    return result


UPDATE_EVENT_REASONS = frozenset({"check", "release", "running", "waiting", "success", "failed", "manual"})


@app.post("/api/update-event")
def update_event(request: Request, args: dict = Body(default={})):
    """接收更新器或主会话发出的更新事件，经由现有 SSE 通知桌面端与看板。"""
    actor = who(request)
    if not actor:
        return JSONResponse({"error": "身份无效"}, 401)
    if actor.kind != "agent":
        return JSONResponse({"error": "只有主会话或更新器能发送更新事件"}, 403)
    reason = args.get("reason")
    status = args.get("status")
    target = args.get("target")
    frozen = args.get("frozen")
    if not isinstance(reason, str) or reason not in UPDATE_EVENT_REASONS:
        return JSONResponse({"error": "参数不正确：reason 须为受支持的更新事件类型"}, 422)
    if (status is not None and not isinstance(status, str)) or (target is not None and not isinstance(target, str)) or (
            frozen is not None and not isinstance(frozen, bool)):
        return JSONResponse({"error": "参数不正确：字段类型无效"}, 422)
    ev = state_events.notify_update(reason, status=status, target=target, frozen=frozen)
    return {"ok": True, "event": ev}


@app.get("/api/topics/{id}/timing")
def get_timing(id: str, summary: bool = False):
    try:
        result = timing.topic_timing(id)
        return result["summary"] if summary else result
    except Refused as e:
        return JSONResponse({"error": e.message[:140]}, 404)


@app.get("/api/state")
def get_state():
    data = state(monitor.health)
    data["events"] = [e for e in data["events"] if not (
        e["project"] == "_platform" and e["category"] == "系统" and e["text"].startswith(timing.START))]
    for e in data["environments"]:
        got = services.found.get(tuple(e["id"].split("/", 1)))
        e["services"], e["servicesAt"], e["servicesError"], e["head"] = (got["items"], got["at"], got["error"], got["head"]) if got else (None, 0, None, "")
    quota = monitor.quota
    with read() as s:
        doc = lease.doctor_snapshot(s, Actor("user"), quota_pools=quota.get("pools") or [])
        leases = [{k: v for k, v in row.items() if k != "mine"} for row in doc["leases"]]
        score = scorecard.dashboard(s, data["tasks"])
        catalog = models.snapshot(s)
    return {**data, "quota": quota, "poolPolicies": doc["pools"], "leases": leases,
            "doctorChecks": doc["checks"], "scorecard": score, "models": catalog, "seq": last_seq()}


@app.get("/api/inbox")
def get_inbox():
    return {"items": inbox()}


@app.get("/api/stream")
async def stream():
    async def gen():
        # 先记录事件代次再首读版本，避免首读与订阅窗口之间漏通知。
        snap = state_events.snapshot()
        seen_state_rev, seen_update_rev = snap.state_rev, snap.update_rev
        seen = await state_cache.initial_version()
        yield {"event": "change", "data": seen}
        while True:
            snap = await state_events.wait_after(seen_state_rev, seen_update_rev)
            if snap.state_rev != seen_state_rev:
                seen_state_rev = snap.state_rev
                seq = state_cache.cached_version()
                if seq != seen:
                    seen = seq
                    yield {"event": "change", "data": seq}
            if snap.update_rev != seen_update_rev:
                seen_update_rev = snap.update_rev
                if snap.update_event:
                    yield {"event": "update", "data": json.dumps(snap.update_event, ensure_ascii=False)}
    return EventSourceResponse(gen(), ping=15)


@app.get("/api/wait/{kind}/{target}")
async def wait_target_stream(kind: str, target: str, request: Request, timeout: str = "0"):
    """按对象粒度等待运行、发布或集成状态变化。先订阅再读状态，等待不占数据库事务或同步请求线程。"""
    actor = who(request)
    if not actor:
        return JSONResponse({"error": "身份无效。Worker 的令牌在派工结束后失效"}, 401)
    if actor.kind == "user":
        return JSONResponse({"error": "只有命令行会话可以等待对象状态"}, 403)
    try:
        parsed_kind, n, norm_target, seconds = wait.parse_params(kind, target, timeout)
        spec = await asyncio.to_thread(wait.prepare, actor, parsed_kind, n, norm_target)
    except wait.WaitParamError as e:
        return JSONResponse({"error": str(e)}, 422)
    except wait.WaitForbiddenError as e:
        return JSONResponse({"error": str(e)}, 403)
    except Refused as e:
        return refused(e)
    return StreamingResponse(
        wait.stream_events(actor, spec, seconds),
        media_type="text/event-stream; charset=utf-8",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/artifacts/{id}")
def artifact(id: str):
    try:
        with read() as s:
            a = get(s, Artifact, number(id, "A"), "文件")
            sha, suffix = a.sha, a.suffix
    except Refused as e:
        return JSONResponse({"error": e.message}, 404)
    if not blob(sha).exists():
        return JSONResponse({"error": "文件已到期清理"}, 410)
    # 项目产生的内容不可信，按沙箱处理，不能以看板身份操作
    return FileResponse(blob(sha), media_type=TYPES.get(suffix, "application/octet-stream"),
                        headers={"Content-Security-Policy": "sandbox; default-src 'none'; img-src 'self'; media-src 'self'"})


LOG_TAIL = log_stream.LOG_TAIL


@app.get("/api/runs/{id}/log")
def live_log(id: str, step: int | None = None):
    """运行期间某一步的日志末尾，默认是正在执行的那一步，只供看板查看。运行结束后改看保存的文件。"""
    try:
        cur = log_stream.read_run_log_state(number(id, "RUN"), step)
    except Refused as e:
        return JSONResponse({"error": e.message}, 404)
    return log_stream.read_step_log(log_stream.step_log_path(cur.run_n, cur.step_i), cur.step_name)


@app.get("/api/runs/{id}/log/stream")
async def live_log_stream(id: str, request: Request, step: int | None = None):
    """以 SSE 推送运行步骤的实时日志。先订阅原生文件变更与状态事件再首读，空闲期零轮询。"""
    actor = reader(request)
    if not actor:
        return JSONResponse({"error": "身份无效"}, 401)
    if actor.kind == "worker":
        return JSONResponse({"error": "Worker 不能执行这个操作"}, 403)
    try:
        return await asyncio.to_thread(log_stream.prepare_and_stream, id, step)
    except log_stream.LogStreamParamError as e:
        return JSONResponse({"error": str(e)}, 422)
    except log_stream.LogStreamUnsupportedError as e:
        return JSONResponse({"error": str(e)}, 501)
    except Refused as e:
        return JSONResponse({"error": e.message}, 404)


@app.get("/api/services/{project}/{env}/{service:path}/pods")
def service_pods(project: str, env: str, service: str):
    """只读列出环境内某服务的全部 Pod / 容器实例（仅返回信任配置范围内服务）。"""
    try:
        return pod_logs.list_service_pods(project, env, unquote(service))
    except Refused as e:
        return JSONResponse({"error": e.message}, 409)


@app.get("/api/services/{project}/{env}/{service:path}/logs")
def service_pod_logs(project: str, env: str, service: str, pod: str = "", container: str = "", tail: int = 200, previous: bool = False):
    """只读拉取单个 Pod / 容器末尾 N 行日志，经过强白名单复核与密钥脱敏。"""
    try:
        return pod_logs.read_pod_logs(project, env, unquote(service), pod=pod, container=container, tail=tail, previous=previous)
    except Refused as e:
        return JSONResponse({"error": e.message}, 409)


@app.get("/api/services/{project}/{env}/{service:path}/logs/stream")
async def service_pod_logs_stream(
    project: str,
    env: str,
    service: str,
    request: Request,
    pod: str = "",
    container: str = "",
    tail: int = 200,
    previous: bool = False,
):
    """仅在订阅期间启动只读跟随进程并经 SSE 推送脱敏容器日志，断开即终止进程。"""
    actor = reader(request)
    if not actor:
        return JSONResponse({"error": "身份无效"}, 401)
    if actor.kind == "worker":
        return JSONResponse({"error": "Worker 不能执行这个操作"}, 403)
    try:
        return await asyncio.to_thread(
            pod_logs.prepare_and_stream,
            project,
            env,
            unquote(service),
            pod=pod,
            container=container,
            tail=tail,
            previous=previous,
        )
    except pod_logs.PodLogParamError as e:
        return JSONResponse({"error": str(e)}, 422)
    except Refused as e:
        return JSONResponse({"error": e.message}, 409)


if WEB.is_dir():
    app.mount("/", StaticFiles(directory=WEB, html=True))


def serve():
    import uvicorn
    # 先占住端口，避免两个服务同时打开数据库
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", PORT))
    if sys.platform == "darwin" and install_mode() == "installed":
        DATA.mkdir(parents=True, exist_ok=True)
        _service_lock = updater.service_guard(DATA)
    open_db()
    token()
    pipeline.start_engine()
    pipeline.relaunch_missing()
    pipeline.clean_expired()
    monitor.start()
    services.start()
    storage_schedule.start()
    print(f"{APP_NAME} 已启动：{URL}", flush=True)
    try:
        uvicorn.Server(uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=3)).run([sock])
    finally:
        storage_schedule.stop()
        log_stream.close_all()
        pod_logs.close_all()
        monitor.stop()
        services.stop()
        pipeline.stop_engine()
