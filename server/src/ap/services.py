"""服务清单：每个环境里有哪些服务、现在是什么版本、是否正常、落后多少。只读取，供看板和命令行显示。"""
import json
import subprocess
import threading
import traceback
from functools import lru_cache

from sqlalchemy import select

from . import git as g
from . import monitor_events, service_events
from .config import Refused
from .core import Actor, command, get, trusted_config
from .db import Project, bump, now, read
from .deploy import commit_of, compare, containers, holders, kube, query, service_names, sync, wanted

found: dict[tuple[str, str], dict] = {}
_stop = threading.Event()
_lifecycle = threading.Lock()
_thread: threading.Thread | None = None
_found_lock = threading.Lock()
_project_locks_guard = threading.Lock()
_project_locks: dict[str, threading.Lock] = {}
_explicit_flights_guard = threading.Lock()
_explicit_flights: dict[tuple[str | None, str | None], monitor_events.SingleFlight] = {}


def _project_lock(project: str) -> threading.Lock:
    with _project_locks_guard:
        lock = _project_locks.get(project)
        if lock is None:
            lock = _project_locks[project] = threading.Lock()
        return lock


def _explicit_flight(key: tuple[str | None, str | None]) -> monitor_events.SingleFlight:
    with _explicit_flights_guard:
        flight = _explicit_flights.get(key)
        if flight is None:
            flight = _explicit_flights[key] = monitor_events.SingleFlight()
        return flight


def wake(project: str | None = None, env: str | None = None, *, health: bool = False) -> None:
    """唤醒服务清单后台线程。优先定向通知项目或环境；未指定目标时兼容执行一次全量刷新。"""
    if project is None:
        service_events.notify_all(health=health)
    elif env is None:
        service_events.notify_project(project, health=health)
    else:
        service_events.notify_env(project, env, health=health)


@lru_cache(maxsize=2000)
def commits(project: str, since: str, sha: str, paths: tuple[str, ...]) -> int:
    return len(g.git(g.repo(project), "log", "--format=%h", f"{since}..{sha}", "--", *[f":(glob){x}" for x in paths]).splitlines())


def tag(image: str) -> str:
    return image.rsplit("/", 1)[-1].partition("@")[0].rpartition(":")[2] or image.rsplit("/", 1)[-1][:40]


def pod_state(d: dict) -> tuple[str, str]:
    """Deployment 或 StatefulSet 的状态和就绪数量。"""
    want, s = d["spec"].get("replicas", 1), d.get("status", {})
    ready = s.get("readyReplicas", 0)
    new = s.get("updatedReplicas", 0) >= want and s.get("observedGeneration", 0) >= d["metadata"].get("generation", 0)
    state = "已停止" if not want else "正常" if ready >= want and new else "更新中" if any(c["type"] == "Progressing" and c["status"] == "True" for c in s.get("conditions", [])) else "异常"
    return state, f"{ready}/{want}"


def docker_state(c: dict | None) -> str:
    if not c:
        return "未运行"
    s = c["State"]
    return "正常" if s["Status"] == "running" and (s.get("Health") or {}).get("Status", "healthy") == "healthy" else "更新中" if (s.get("Health") or {}).get("Status") == "starting" else "异常" if s["Status"] in ("running", "restarting", "dead") else "已停止"


def docker_inspect(ids: list[str]) -> list[dict]:
    return json.loads(query("docker", "inspect", *ids)) if ids else []


def look(project: str, cfg: dict, env: str, e: dict, sha: str) -> list[dict]:
    known = service_names(cfg, e)
    with read() as s:
        have = holders(s, project, env)
        s.expunge_all()
    rows: dict[str, dict] = {x: {"name": x, "managed": True, "state": "未知", "version": "", "commit": "", "image": ""} for x in known}
    others: list[dict] = []
    now_ = None
    if e["use"] == "kubernetes":
        items = {f"{'deployment' if d['kind'] == 'Deployment' else 'statefulset'}/{d['metadata']['name']}": d
                 for d in json.loads(query(*kube(e), "get", "deployment,statefulset", "-o", "json"))["items"]}
        now_, used = {"workloads": {}, "settings": {}}, set()
        for svc in known:
            states, counts = [], []
            for name, box in containers(e, cfg, svc):
                used.add(name)
                d = items.get(name)
                c = next((c for c in d["spec"]["template"]["spec"]["containers"] if c["name"] == box), None) if d else None
                if not c:
                    raise Refused(f"集群里没有 {name} 或容器 {box}")
                env_ = {x["name"]: x.get("value", "") for x in c.get("env") or []}
                now_["workloads"][f"{name}:{box}"] = c["image"]
                now_["settings"][f"{name}:{box}"] = {k: env_.get(k) for k in wanted(e, name, box)}
                state, count = pod_state(d)
                states.append(state)
                counts.append(count)
                rows[svc] |= {"image": c["image"], "version": tag(c["image"]), "commit": (commit_of(project, c["image"]) or "")[:7]}
            rows[svc] |= {"state": next((x for x in ("异常", "更新中", "已停止") if x in states), "正常"), "ready": "，".join(counts)}
        for name, d in items.items():
            if name not in used:
                state, count = pod_state(d)
                image = d["spec"]["template"]["spec"]["containers"][0]["image"]
                others.append({"name": name.split("/")[1], "managed": False, "state": state, "ready": count, "image": image, "version": tag(image), "commit": ""})
    elif e["use"] == "docker":
        ids = query("docker", "ps", "-aq", "--no-trunc", "--filter", f"label=com.docker.compose.project={e.get('project') or f'ap-{project}-{env}'}").split()
        running = {c["Config"]["Labels"].get("com.docker.compose.service", ""): c for c in docker_inspect(ids)}
        for svc in known:
            c = running.pop(svc, None)
            image = c["Config"]["Image"] if c else ""
            rows[svc] |= {"state": docker_state(c), "image": image, "version": tag(image) if c else "", "commit": have[svc].commit[:7] if svc in have else ""}
        others += [{"name": k, "managed": False, "state": docker_state(c), "image": c["Config"]["Image"], "version": tag(c["Config"]["Image"]), "commit": ""} for k, c in running.items()]
    else:
        for svc in known:
            rows[svc] |= {"commit": have[svc].commit[:7] if svc in have else "", "version": have[svc].commit[:7] if svc in have else ""}
        if not known:  # 环境整体作为一个服务部署
            old = have.get("*")
            at = old.commit if old else e.get("baseline")
            rows["*"] = {"name": e.get("name") or env, "whole": True, "managed": True, "state": "未知", "version": at[:7] if at else "", "commit": at[:7] if at else "", "image": ""}
    for svc, d in compare(project, cfg, e, known, sha, have, now_).items():
        paths = tuple(cfg["services"][svc].get("paths") or ["**"])
        at = [x for x in d["at"] if x]
        rows[svc] |= {"need": d["need"], "behind": max((commits(project, x, sha, paths) for x in set(at)), default=0) if at else None, "drift": sorted(d["drift"]),
                      "avoid": sorted({*(e.get("avoid") or []), *(cfg["services"][svc].get("avoid") or [])})}
    for label, name in (e.get("also") or {}).items():
        ids = query("docker", "ps", "-aq", "--no-trunc", "--filter", f"name=^/{name}$").split()
        c = next(iter(docker_inspect(ids)), None)
        others.append({"name": label, "managed": False, "state": docker_state(c), "image": c["Config"]["Image"] if c else "", "version": tag(c["Config"]["Image"]) if c else "", "commit": ""})
    return [*rows.values(), *sorted(others, key=lambda x: x["name"])]


def _error_message(exc: Exception) -> str:
    msg = getattr(exc, "message", "")
    if msg:
        return str(msg)[:200]
    if isinstance(exc, subprocess.TimeoutExpired) and exc.timeout is not None:
        return f"{type(exc).__name__}（{exc.timeout}s）"[:200]
    return type(exc).__name__[:200]


def _set_env_error(pid: str, env: str, error: str, *, head: str | None = None) -> None:
    key = (pid, env)
    with _found_lock:
        before = dict(found.get(key) or {})
        got = {
            "items": before.get("items", []),
            "head": before.get("head", "") if head is None else head,
            "error": error,
        }
        changed = {k: v for k, v in before.items() if k != "at"} != got
        found[key] = {**got, "at": now()}
    if changed:
        bump()


def _update_env(pid: str, cfg: dict, env: str, e: dict, sha: str) -> None:
    key = (pid, env)
    try:
        items = look(pid, cfg, env, e, sha)
    except (Refused, subprocess.TimeoutExpired, KeyError, ValueError, OSError) as x:
        _set_env_error(pid, env, _error_message(x), head=sha[:7])
        return
    except Exception as x:
        traceback.print_exc()
        _set_env_error(pid, env, _error_message(x), head=sha[:7])
        return
    got = {"items": items, "head": sha[:7], "error": None}
    with _found_lock:
        before = dict(found.get(key) or {})
        changed = {k: v for k, v in before.items() if k != "at"} != got
        found[key] = {**got, "at": now()}
    if changed:
        bump()


def _load_project(pid: str) -> tuple[str | None, dict | None]:
    with read() as s:
        p = s.get(Project, pid)
        if p is None or p.config is None:
            return None, None
        try:
            return p.branch, trusted_config(p)
        except Refused:
            return None, None


def _refresh_one_project(
    pid: str,
    target_envs: set[str] | None,
    *,
    stop_event: threading.Event | None = None,
) -> set[tuple[str, str]]:
    with _project_lock(pid):
        branch, cfg = _load_project(pid)
        envs = (cfg.get("environments") or {}) if cfg else {}
        if target_envs is None:
            keep = {(pid, env) for env in envs}
            removed = False
            with _found_lock:
                for gone in [k for k in found if k[0] == pid and k not in keep]:
                    del found[gone]
                    removed = True
            if removed:
                bump()
            if not envs or not branch:
                return keep
            selected = list(envs.items())
            result_keys = keep
        else:
            selected = [(env, envs[env]) for env in target_envs if env in envs]
            gone = [(pid, env) for env in target_envs if env not in envs]
            if gone:
                removed = False
                with _found_lock:
                    for key in gone:
                        if key in found:
                            del found[key]
                            removed = True
                if removed:
                    bump()
            if not selected or not branch:
                return set()
            result_keys = {(pid, env) for env, _ in selected}

        try:
            sync(pid)
            sha = g.git(g.repo(pid), "rev-parse", f"origin/{branch}")
        except (Refused, subprocess.TimeoutExpired, OSError) as x:
            err = _error_message(x)
            print(f"{pid} 读取最新提交失败：{err}", flush=True)
            for env, _ in selected:
                _set_env_error(pid, env, err)
            return result_keys
        except Exception as x:
            traceback.print_exc()
            err = _error_message(x)
            for env, _ in selected:
                _set_env_error(pid, env, err)
            return result_keys

        for env, e in selected:
            if stop_event and stop_event.is_set():
                return result_keys
            _update_env(pid, cfg, env, e, sha)
        return result_keys


def _refresh_all(*, stop_event: threading.Event | None = None) -> bool:
    with read() as s:
        project_ids = list(s.scalars(select(Project.id).where(Project.config.is_not(None))))
    keep: set[tuple[str, str]] = set()
    failed_pids: set[str] = set()
    for pid in project_ids:
        if stop_event and stop_event.is_set():
            return False
        try:
            keep |= _refresh_one_project(pid, None, stop_event=stop_event)
        except Exception:
            traceback.print_exc()
            failed_pids.add(pid)
    if stop_event and stop_event.is_set():
        return False
    removed = False
    with _found_lock:
        for gone in [k for k in found if k not in keep and k[0] not in failed_pids]:
            del found[gone]
            removed = True
    if removed:
        bump()
    return False


def _refresh_targets(targets: dict[str, set[str] | None], *, stop_event: threading.Event | None = None) -> bool:
    if not targets:
        return False
    for pid, target_envs in targets.items():
        if stop_event and stop_event.is_set():
            return False
        try:
            _refresh_one_project(pid, target_envs, stop_event=stop_event)
        except Exception:
            traceback.print_exc()
    return False


def _apply_batch(batch: service_events.ServiceBatch, *, stop_event: threading.Event | None = None) -> None:
    if batch.full:
        _refresh_all(stop_event=stop_event)
    else:
        _refresh_targets(batch.targets_by_project(), stop_event=stop_event)


def refresh(project: str | None = None, env: str | None = None) -> bool:
    """刷新全部或指定项目/环境的服务清单。同目标并发请求合并到同一次读取，读取失败保留上次结果。"""
    key = (project, env if project is not None else None)
    if project is None:
        return _explicit_flight(key).run(_refresh_all)
    target_envs = {env} if env else None
    return _explicit_flight(key).run(lambda: _refresh_targets({project: target_envs}))


def _loop() -> None:
    while not _stop.is_set():
        batch = service_events.wait_and_drain(_stop)
        if batch is None or _stop.is_set():
            return
        try:
            _apply_batch(batch, stop_event=_stop)
        except Exception:  # 清单读取失败不能影响平台本身
            traceback.print_exc()
        if _stop.is_set():
            return
        if batch.health_all:
            monitor_events.health_needed()
        else:
            for pid in batch.health_projects:
                monitor_events.health_needed(pid)


def start() -> None:
    global _thread
    with _lifecycle:
        if _thread is not None and _thread.is_alive():
            return
        _stop.clear()
        service_events.notify_all(health=False)
        t = threading.Thread(target=_loop, name="services", daemon=True)
        _thread = t
        t.start()


def stop() -> None:
    global _thread
    with _lifecycle:
        _stop.set()
        service_events.notify_stop()
        t = _thread
    if t is not None and t is not threading.current_thread():
        t.join(timeout=2.0)
    with _lifecycle:
        if _thread is t and (t is None or not t.is_alive()):
            _thread = None


@command
def services(actor: Actor, project: str) -> dict:
    """各环境的服务、版本和是否需要更新。"""
    from . import monitor

    with read() as s:
        get(s, Project, project, "项目")
    refresh(project=project)
    try:
        monitor.check_health({project})
    except Exception:
        traceback.print_exc()
    out = {}
    with _found_lock:
        snapshot = [(env, x) for (pid, env), x in found.items() if pid == project]
    for env, x in snapshot:
        out[env] = {**({"error": x["error"]} if x["error"] else {}),
                    "services": [f"{y['name']} {y['version'] or '—'} {y['state']}" + ("" if not y["managed"] or "need" not in y else " 最新" if not y["need"] else " 开关不一致" if y["drift"] and not y["behind"]
                                                                                    else f" 落后 {y['behind']} 个提交" if y["behind"] is not None else " 看不出版本") for y in x["items"]]}
    if not out:
        raise Refused("这个项目还没有配置部署环境", next="按 docs/DEPLOY.md 填写 environments")
    return out
