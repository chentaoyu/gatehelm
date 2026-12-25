"""只读 Pod / 容器实例列表与脱敏运行日志查询（支持受管的 K8s Deployment 与 Docker 容器）。"""
import json
import subprocess
from typing import Any

from . import deploy as dp
from . import pipeline as pl
from .config import Refused
from .core import get, trusted_config
from .db import Project, read
from .redact import redact

MAX_TAIL = 1000
MAX_LOG_BYTES = 120_000


def _run_readonly(cmd: list[str], timeout: int = 20) -> tuple[int, str]:
    """只读执行 kubectl/docker 查询，合并 stdout+stderr 供日志展示，不写状态。"""
    env = pl.safe_env() | dp.passed()
    try:
        p = subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Refused(f"无法执行 {cmd[0]}：{type(e).__name__}") from e
    return p.returncode, p.stdout or ""


def parse_k8s_pod(pod: dict[str, Any]) -> dict[str, Any]:
    """将 K8s Pod JSON 规整为前端统一字段，提炼 CrashLoopBackOff / OOMKilled 等排障信号。"""
    meta = pod.get("metadata") or {}
    spec = pod.get("spec") or {}
    status = pod.get("status") or {}
    cstatuses = status.get("containerStatuses") or []
    names = [c.get("name", "") for c in (spec.get("containers") or []) if c.get("name")]
    total = len(names) or len(cstatuses)
    ready_cnt = sum(1 for c in cstatuses if c.get("ready"))
    restarts = sum(int(c.get("restartCount") or 0) for c in cstatuses)

    reason = str(status.get("reason") or "")
    for cs in cstatuses:
        st = cs.get("state") or {}
        if w := (st.get("waiting") or {}).get("reason"):
            reason = w
            break
        if tr := (st.get("terminated") or {}).get("reason"):
            reason = tr
            break
        if not reason and (lt := ((cs.get("lastState") or {}).get("terminated") or {}).get("reason")):
            reason = f"上次:{lt}"

    return {
        "name": str(meta.get("name") or ""),
        "kind": "k8s",
        "phase": str(status.get("phase") or "Unknown"),
        "ready": f"{ready_cnt}/{total}" if total else "0/0",
        "restarts": restarts,
        "reason": reason,
        "node": str(spec.get("nodeName") or ""),
        "startedAt": str(status.get("startTime") or meta.get("creationTimestamp") or ""),
        "ip": str(status.get("podIP") or ""),
        "containers": names,
    }


def _docker_container_item(c: dict[str, Any], svc_label: str) -> dict[str, Any]:
    state = c.get("State") or {}
    raw_status = str(state.get("Status") or "unknown")
    health = str((state.get("Health") or {}).get("Status") or "")
    running = raw_status == "running"
    phase = "Running" if running else ("Restarting" if raw_status == "restarting" else raw_status.capitalize())
    reason = ""
    if state.get("OOMKilled"):
        reason = "OOMKilled"
    elif health and health != "healthy":
        reason = health
    elif not running and state.get("ExitCode"):
        reason = f"ExitCode:{state.get('ExitCode')}"
    return {
        "name": str(c.get("Name") or "").lstrip("/") or str(c.get("Id") or "")[:12],
        "kind": "docker",
        "phase": phase,
        "ready": "1/1" if (running and health in ("", "healthy")) else "0/1",
        "restarts": int(c.get("RestartCount") or 0),
        "reason": reason,
        "node": "docker",
        "startedAt": str(state.get("StartedAt") or ""),
        "ip": "",
        "containers": [svc_label],
    }


def _env_cfg(project: str, env_name: str) -> tuple[dict, dict]:
    with read() as s:
        p = get(s, Project, project, "项目")
        cfg = trusted_config(p)
    e = (cfg.get("environments") or {}).get(env_name)
    if not e:
        raise Refused(f"项目 {project} 没有配置环境 {env_name}")
    return cfg, e


def _k8s_selector_for_workload(e: dict, workload: str) -> str | None:
    raw = dp.query(*dp.kube(e), "get", workload, "-o", "json")
    obj = json.loads(raw)
    labels = ((obj.get("spec") or {}).get("selector") or {}).get("matchLabels") or {}
    if not labels:
        return None
    return ",".join(f"{k}={v}" for k, v in sorted(labels.items()))


def _managed_workloads(cfg: dict, e: dict, env_name: str, service: str) -> list[tuple[str, str]]:
    """信任配置 workloads 里为该服务声明的 (deployment/名称, 容器名)。未声明的组件一律不读。"""
    managed = dp.containers(e, cfg, service)
    if not managed:
        raise Refused(f"环境 {env_name} 的 workloads 没有声明服务 {service}，拒绝读取未纳管的组件")
    return managed


def _docker_inspect_filter(filters: list[str]) -> list[dict[str, Any]]:
    args = ["docker", "ps", "-aq", "--no-trunc"]
    for f in filters:
        args += ["--filter", f]
    ids = dp.query(*args).split()
    return json.loads(dp.query("docker", "inspect", *ids)) if ids else []


def list_service_pods(project: str, env_name: str, service: str) -> dict[str, Any]:
    """只读列出指定环境内某服务的全部 Pod / 容器实例。严格限定在项目信任配置声明的范围内。"""
    cfg, e = _env_cfg(project, env_name)
    also = e.get("also") or {}
    if service in also:
        cname = str(also[service])
        items = [_docker_container_item(c, service) for c in _docker_inspect_filter([f"name=^/{cname}$"])]
        return {"project": project, "env": env_name, "service": service, "pods": items, "unsupported": None}

    if e["use"] == "kubernetes":
        seen: dict[str, dict[str, Any]] = {}
        for wname, _ in _managed_workloads(cfg, e, env_name, service):
            sel = _k8s_selector_for_workload(e, wname)
            if not sel:
                continue
            pod_list = json.loads(dp.query(*dp.kube(e), "get", "pods", "-l", sel, "-o", "json")).get("items") or []
            for pod in pod_list:
                parsed = parse_k8s_pod(pod)
                if parsed["name"]:
                    seen[parsed["name"]] = parsed
        pods = sorted(seen.values(), key=lambda x: (x["phase"] != "Running", x["name"]))
        return {"project": project, "env": env_name, "service": service, "pods": pods, "unsupported": None}

    if e["use"] == "docker":
        comp_proj = e.get("project") or f"ap-{project}-{env_name}"
        containers = _docker_inspect_filter([f"label=com.docker.compose.project={comp_proj}", f"label=com.docker.compose.service={service}"])
        pods = [_docker_container_item(c, service) for c in containers]
        return {"project": project, "env": env_name, "service": service, "pods": pods, "unsupported": None}

    return {"project": project, "env": env_name, "service": service, "pods": [], "unsupported": "该环境使用自定义命令部署，无容器/Pod 运行实例"}


def _clip_and_redact(raw: str) -> tuple[str, bool, int]:
    """截断超大日志并强制经过 redact() 密钥脱敏。"""
    encoded = raw.encode("utf-8", errors="replace")
    truncated = len(encoded) > MAX_LOG_BYTES
    if truncated:
        encoded = encoded[-MAX_LOG_BYTES:]
        _, _, rest = encoded.partition(b"\n")
        encoded = rest or encoded
    clean = redact(encoded.decode("utf-8", errors="replace"))
    lines = len(clean.splitlines()) if clean else 0
    return clean, truncated, lines


def read_pod_logs(project: str, env_name: str, service: str, pod: str = "", container: str = "",
                  tail: int = 200, previous: bool = False) -> dict[str, Any]:
    """只读拉取单个 Pod/容器末尾 N 行日志。先按白名单复核 pod/container 归属，严防参数注入并强制脱敏。"""
    cfg, e = _env_cfg(project, env_name)
    listed = list_service_pods(project, env_name, service)
    # Docker 日志没有 --previous：如实返回 false，不照抄请求参数
    docker = e["use"] == "docker" or service in (e.get("also") or {})
    no_previous = {"previous": False, "previousSupported": False}
    kept = no_previous if docker else {"previous": previous}
    if listed.get("unsupported"):
        return {"pod": "", "container": "", **no_previous, "tail": tail, "lines": 0,
                "truncated": False, "text": "", "unsupported": listed["unsupported"]}
    pods = listed["pods"]
    if not pods:
        return {"pod": "", "container": "", **kept, "tail": tail, "lines": 0,
                "truncated": False, "text": "", "error": f"服务 {service} 当前没有运行中的 Pod 或容器"}

    target = next((x for x in pods if x["name"] == pod), None) if pod else pods[0]
    if not target:
        raise Refused(f"Pod/容器 {pod} 不属于服务 {service}，拒绝读取")

    n_tail = max(1, min(int(tail or 200), MAX_TAIL))
    chosen_container = ""
    if target["kind"] == "k8s":
        allowed_c = target.get("containers") or []
        if container:
            if container not in allowed_c:
                raise Refused(f"容器 {container} 不属于 Pod {target['name']}")
            chosen_container = container
        elif allowed_c:
            # 优先取 workloads 写明的容器名（含边车时业务容器未必排第一），其次 workload/服务同名，最后第一个
            managed = _managed_workloads(cfg, e, env_name, service)
            wanted = [box for _, box in managed] + [w.split("/")[-1] for w, _ in managed] + [service]
            chosen_container = next((c for c in wanted if c in allowed_c), allowed_c[0])
        cmd = [*dp.kube(e), "logs", f"--tail={n_tail}", "--timestamps"]
        if previous:
            cmd.append("--previous")
        if chosen_container:
            cmd += ["-c", chosen_container]
        cmd += ["--", target["name"]]
        code, raw = _run_readonly(cmd, timeout=20)
        if code != 0:
            clean_err = redact(raw.strip())[-400:]
            if previous and "previous terminated container" in clean_err.lower():
                return {"pod": target["name"], "container": chosen_container, "previous": True, "tail": n_tail,
                        "lines": 0, "truncated": False, "text": "", "notice": "该容器尚未发生过崩溃重启，没有上次崩溃前日志（--previous）"}
            return {"pod": target["name"], "container": chosen_container, "previous": previous, "tail": n_tail,
                    "lines": 0, "truncated": False, "text": "", "error": clean_err or f"kubectl logs 退出码 {code}"}
    else:
        chosen_container = target["containers"][0] if target.get("containers") else service
        cmd = ["docker", "logs", "--tail", str(n_tail), "--timestamps", target["name"]]
        code, raw = _run_readonly(cmd, timeout=20)
        if code != 0:
            return {"pod": target["name"], "container": chosen_container, **no_previous, "tail": n_tail,
                    "lines": 0, "truncated": False, "text": "", "error": redact(raw.strip())[-400:] or f"docker logs 退出码 {code}"}

    text, truncated, lines = _clip_and_redact(raw)
    return {"pod": target["name"], "container": chosen_container, **kept, "tail": n_tail,
            "lines": lines, "truncated": truncated, "text": text}
