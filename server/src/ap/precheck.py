"""集成验证：按目标环境补齐测试，构建受影响服务，不访问部署目标。"""
import logging
import os
import re
import subprocess
import time
from uuid import uuid4

from sqlalchemy import select

from . import pipeline as pl
from . import verification_scope as vs
from .config import Refused
from .db import Run, Step, read, tx
from .deploy_gates import holders, live, service_names, touched, verify_needed

RETRY_S = 10
# 只认镜像仓库的网络问题，代码或依赖错误不重试
NETWORK = re.compile(r"(?m)^#\d+ ERROR: .*(failed to authorize|failed to do request|DeadlineExceeded|i/o timeout|TLS handshake timeout|connection reset)")


def external_failure(rd, i: int) -> bool:
    path = rd / "out" / f"step-{i}.log"
    return path.is_file() and bool(NETWORK.search(path.read_text(errors="replace")))


def build_image(n: int, i: int, x: dict, ref: str, env: dict, docker_env: dict, spec: dict) -> int:
    """发布与集成共用准备命令、构建参数和网络重试。"""
    src = pl.run_dir(n) / "src"
    scoped = {k: env[k] for k in ("AP_CHANGE_MANIFEST", "AP_BASE_COMMIT", "AP_COMMIT") if k in env}
    for p in x.get("prepare") or []:
        if code := pl.execute(n, i, p["cmd"], src, env, int(p.get("timeout_s", 600)), append=True):
            return code
    context = src / x.get("context", ".")
    args = ["build", "-f", str(src / x["file"]) if x.get("file") else str(context / "Dockerfile"), "-t", ref,
           "--label", f"ap.commit={env['AP_COMMIT']}", "--label", f"ap.version={env['AP_VERSION']}", *(["--target", x["target"]] if x.get("target") else [])]
    for k, v in (x.get("args") or {}).items():
        args += ["--build-arg", f"{k}={v}"]
    out = pl.run_dir(n) / "out" / f"step-{i}.log"
    for left in ((0,) if "AP_CHANGE_MANIFEST" in env else (2, 1, 0)):
        start = out.stat().st_size if out.exists() else 0
        docker = vs.check_build_tool(spec)
        code = pl.execute(n, i, [docker, *args, str(context)], src, docker_env | scoped | {"DOCKER_BUILDKIT": "1"}, int(x.get("timeout_s", 1800)), append=True)
        if not code:
            return 0
        with out.open("rb") as f:
            f.seek(start)
            text = f.read().decode(errors="replace")
        if not left or not NETWORK.search(text):
            return code
        with out.open("a") as f:
            f.write(f"镜像仓库的网络超时，{RETRY_S} 秒后重试，还可重试 {left} 次\n")
        time.sleep(RETRY_S)


def _requirements(project: str, cfg: dict, env: str, base: str, sha: str) -> tuple[str | None, list[dict]]:
    """只用平台记录和 Git 判断迁移。服务可能单独发布过，迁移镜像有自己的基线。"""
    e = cfg["environments"][env]
    with read() as s:
        migrations = False
        if (m := e.get("migrate")) and not e.get("production"):
            old = live(s, project, env)
            since = old.commit if old else e.get("baseline")
            if m.get("image"):
                owner = holders(s, project, env).get(m["image"])
                since = owner.commit if owner else e.get("baseline") or since
            migrations = any(touched(project, b, sha, m["paths"]) for b in {base, since})
        return verify_needed(s, project, env, cfg, sha, migrations)


def checks(project: str, cfg: dict, env: str | None, base: str, sha: str, picked: list[dict]) -> tuple[list[dict], list[dict]]:
    """保留集成原选档，按发布要求补步。卫生检查的基线也是测试定义的一部分。"""
    def at(step, baseline):
        return step | {"base": baseline} if baseline and step.get("use") == "hygiene" else step

    original = [at(x, base) for x in picked]
    if not env or not cfg.get("services"):
        return original, []
    builds = []
    for svc in dict.fromkeys(service_names(cfg, cfg["environments"][env])):
        service = cfg["services"][svc]
        if touched(project, base, sha, service.get("paths") or ["**"]):
            builds.append({"name": f"构建 {svc}", "do": "precheck", "service": svc, "config": service, "env": env,
                           "scope_env": env, "scope_service": svc, "scope_purpose": "precheck", "retry_once": True})
    if not builds:
        return original, []
    try:
        since, required = _requirements(project, cfg, env, base, sha)
    except Refused:  # 发布基线无效，留给发布时报错，仍保留原检查并运行全量
        since, required = base, pl._default_steps(cfg)
    selected = []
    for x in cfg["verify"]:
        if x in picked:
            selected.append(at(x, base))
        if x in required and (needed := at(x, since)) not in selected and not x.get("target"):
            selected.append(needed | {"scope_base": since or base, "scope_env": env, "scope_purpose": "precheck"})
    return selected, builds


def _docker_env() -> dict:
    return {k: os.environ[k] for k in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG") if k in os.environ}


def _remove(n: int, i: int, *, recovering: bool = False) -> None:
    """只删本步骤的标签。取消后不能用 execute，它会拒绝启动已跳过的步骤。"""
    with pl._worktree_lock(n):
        with read() as s:
            spec = s.get(Step, (n, i)).spec
            ref = spec.get("pending_ref")
        if not ref:
            return
        prefix = f"{spec['config']['image']}:ap-check-{n}-{i}-"
        if not ref.startswith(prefix) or not re.fullmatch("[0-9a-f]{32}", ref[len(prefix):]):
            raise Refused("临时标签与运行记录不符，拒绝删除")
        docker = vs.check_build_tool(spec, recovering=recovering)
        try:
            result = subprocess.run([docker, "image", "rm", "--no-prune", ref], env=pl.safe_env() | _docker_env(),
                                    capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Refused(f"删除临时标签 {ref} 失败：{type(exc).__name__}") from exc
        if result.returncode and "no such image" not in result.stderr.lower():
            raise Refused(f"删除临时标签 {ref} 失败：{pl.redact(result.stderr)[-200:]}")
        with tx() as s:
            step = s.get(Step, (n, i))
            step.spec = {k: v for k, v in step.spec.items() if k != "pending_ref"}


def cleanup_pending(n: int | None = None) -> None:
    """启动或取消时，先终止遗留进程，再补做中断的清理。失败保留标记，下次启动重试。"""
    with read() as s:
        q = select(Step.run, Step.i).join(Run).where(
            Run.phase == "集成", Run.release.is_(None), Step.spec["do"].as_string() == "precheck",
            Step.spec["pending_ref"].as_string().is_not(None),
        )
        pending = s.execute(q.where(Step.run == n) if n is not None else q).all()
    for run, i in pending:
        try:
            _remove(run, i, recovering=True)
        except Refused:
            logging.exception("RUN-%s 第 %s 步临时标签清理失败", run, i)


def build(r: Run, i: int, spec: dict, guard) -> int:
    """先持久化标签再启动构建。中断重放沿用未清理的标签，不会丢掉清理依据。"""
    x = spec["config"]
    env = guard({"AP_COMMIT": r.commit, "AP_VERSION": r.commit[:7], "AP_ENV": spec["env"], "AP_RELEASE": ""})
    with tx() as s:
        step = s.get(Step, (r.n, i))
        if step.state != "running":
            return 125
        ref = step.spec.get("pending_ref") or f"{x['image']}:ap-check-{r.n}-{i}-{uuid4().hex}"
        step.spec = step.spec | {"pending_ref": ref}
    try:
        return build_image(r.n, i, x, ref, env, _docker_env(), spec)
    finally:
        _remove(r.n, i)
