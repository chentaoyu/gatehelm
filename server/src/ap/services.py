"""服务清单：每个环境里有哪些服务、现在是什么版本、是否正常、落后多少。只读取，供看板和命令行显示。"""
import json
import subprocess
import threading
import traceback
from functools import lru_cache

from sqlalchemy import select

from . import git as g
from . import monitor_events
from .config import Refused
from .core import Actor, command, get, trusted_config
from .db import Project, Release, bump, now, read
from .deploy import commit_of, compare, containers, holders, kube, query, service_names, sync, wanted

EVERY, BUSY_EVERY = 60, 3  # 秒。仅在部署或退回进行中按 BUSY_EVERY 轮询，空闲时等待唤醒
found: dict[tuple[str, str], dict] = {}
_wake, _stop, _one = threading.Event(), threading.Event(), threading.Lock()
_refresh_flight = monitor_events.SingleFlight()


def wake() -> None:
    _wake.set()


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


def refresh() -> bool:
    """刷新全部清单，返回是否有部署正在进行。并发请求合并到同一次读取，读取失败保留上次结果。"""
    return _refresh_flight.run(_refresh_locked)


def _refresh_locked() -> bool:
    with _one:
        return _refresh()


def _refresh() -> bool:
    with read() as s:
        ps = []
        for p in s.scalars(select(Project).where(Project.config.is_not(None))):
            try:
                ps.append((p.id, p.branch, trusted_config(p)))
            except Refused:
                continue
        busy = bool(s.scalar(select(Release.n).where(Release.status.in_(("部署中", "退回中")))))
    keep = set()
    for pid, branch, cfg in ps:
        envs = cfg.get("environments") or {}
        if not envs:
            continue
        try:
            sync(pid)
            sha = g.git(g.repo(pid), "rev-parse", f"origin/{branch}")
        except Refused as x:
            print(f"{pid} 读取最新提交失败：{x.message}", flush=True)
            continue
        for env, e in envs.items():
            key = (pid, env)
            keep.add(key)
            before = found.get(key) or {}
            try:
                got = {"items": look(pid, cfg, env, e, sha), "head": sha[:7], "error": None}
            except (Refused, subprocess.TimeoutExpired, KeyError, ValueError) as x:
                got = {"items": before.get("items", []), "head": sha[:7], "error": str(getattr(x, "message", "") or type(x).__name__)[:200]}
            if {k: v for k, v in before.items() if k != "at"} != got:
                bump()
            found[key] = {**got, "at": now()}
    for gone in set(found) - keep:
        del found[gone]
    return busy


def _loop() -> None:
    startup = True
    while not _stop.is_set():
        _wake.clear()
        busy = False
        try:
            busy = refresh()
        except Exception:  # 清单读取失败不能影响平台本身
            traceback.print_exc()
        if _stop.is_set():
            return
        if not startup and not busy:
            monitor_events.health_needed()
        startup = False
        if busy:
            _wake.wait(BUSY_EVERY)
        else:
            _wake.wait()


def start() -> None:
    _stop.clear()
    _wake.clear()
    threading.Thread(target=_loop, name="services", daemon=True).start()


def stop() -> None:
    _stop.set()
    _wake.set()


@command
def services(actor: Actor, project: str) -> dict:
    """各环境的服务、版本和是否需要更新。"""
    from . import monitor

    with read() as s:
        get(s, Project, project, "项目")
    refresh()
    try:
        monitor.check_health({project})
    except Exception:
        traceback.print_exc()
    out = {}
    for (pid, env), x in found.items():
        if pid == project:
            out[env] = {**({"error": x["error"]} if x["error"] else {}),
                        "services": [f"{y['name']} {y['version'] or '—'} {y['state']}" + ("" if not y["managed"] or "need" not in y else " 最新" if not y["need"] else " 开关不一致" if y["drift"] and not y["behind"]
                                                                                        else f" 落后 {y['behind']} 个提交" if y["behind"] is not None else " 看不出版本") for y in x["items"]]}
    if not out:
        raise Refused("这个项目还没有配置部署环境", next="按 docs/DEPLOY.md 填写 environments")
    return out
