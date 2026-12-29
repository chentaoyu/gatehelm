"""冻结验证输入、复核步骤执行绑定并保留运行证据。沿用 Run、Step 和 GH-105。"""
import fcntl
import os
import platform
import re
import shutil
import sys
from pathlib import Path

from sqlalchemy import func, select

from . import change_scope as scope
from . import git as g
from .change_scope_git import git_full_tree, git_raw
from .change_scope_targets import strict_equal
from .config import DATA, TOOLKITS, Refused, digest
from .core import Actor, get, trusted_config
from .db import Integration, Project, Release, Run, Step, Task, read, tx
from .execution_reservation import ReservationStoreError, SQLiteExecutionReservation

CHECKS = {"run", "precheck", "build"}
IMAGE_BUILDS = {"precheck", "build"}
PASS = {"passed", "reused"}
MUTABLE = {"scope", "scope_attempts", "pending_ref"}


def target_rules(cfg: dict, service: str | None = None) -> dict:
    settings = cfg.get("verification_scope") or {}
    rules = settings.get("rules") or [{"pattern": "**", "targets": [],
                                      "emptyReason": "项目沿用通用验证，未声明独立业务目标"}]
    if service and service in settings.get("knownTargets", []):
        rules = [{**rule, "targets": [name for name in rule["targets"] if name == service],
                  **({"emptyReason": f"此路径不属于服务 {service}"} if rule["targets"] and service not in rule["targets"] else {})}
                 for rule in rules]
    return {"version": 1, "trusted": True, "source": "project.yaml/verification_scope",
            "knownTargets": settings.get("knownTargets", []), "rules": rules,
            "emptyDiffReason": "基线与候选提交无文件差异"}


def config_fingerprint(cfg: dict, phase: str) -> str:
    ignored = {"name"}
    if phase == "task" or phase == "integration" and not cfg.get("services"):
        ignored.add("environments")
    return scope.hash_check_definition({k: v for k, v in cfg.items() if k not in ignored})


def executor_inputs(spec: dict) -> dict:
    commands = [spec["cmd"]] if spec.get("cmd") else []
    commands.extend(x["cmd"] for x in (spec.get("config") or {}).get("prepare", []))
    files = {}
    for cmd in commands:
        files.update(command_inputs(cmd))
    inputs = {"external": files}
    if spec["do"] in IMAGE_BUILDS:
        path, fingerprint = _build_tool_input()
        inputs["buildTool"] = path
        if path is not None:
            files[path] = fingerprint
    return inputs


def command_inputs(cmd: list[str]) -> dict:
    program = Path(shutil.which(cmd[0]) or cmd[0])
    paths = [program]
    interpreter = re.match(r"^(?:python(?:[0-9.]+)?|node|ruby|perl|sh|bash|zsh)$", program.name)
    if interpreter and len(cmd) > 1 and os.path.isabs(cmd[1]):
        paths.append(Path(cmd[1]))
    return {str(path): digest(path.read_bytes()) if path.is_absolute() and path.is_file() else None for path in paths}


def _build_tool_input() -> tuple[str | None, str | None]:
    """在服务目录解析 PATH，固定实际文件及内容，不在检出目录重新查找。"""
    found = shutil.which("docker")
    if found is None:
        return None, None
    try:
        path = Path(found).resolve(strict=True)
        return str(path), digest(path.read_bytes())
    except OSError:
        return None, None


def check_build_tool(spec: dict, *, recovering: bool = False) -> str:
    path, fingerprint = _build_tool_input()
    frozen = spec.get("scope", {}).get("definition", {})
    # 旧记录可按原规则补清理，新记录始终核对实际构建工具。
    if recovering and "buildTool" not in frozen:
        frozen = {}
    if path is None or (frozen and (frozen.get("buildTool") != path or frozen["external"].get(path) != fingerprint)):
        raise scope.ScopePolicyError("input_mismatch", "Docker 不可用或在入队后变化，拒绝执行")
    return path


def runtime() -> dict:
    from .pipeline import safe_env
    names = ("python/pyproject.toml", "python/uv.lock", "web/package.json", "web/pnpm-lock.yaml", "web/playwright.config.ts")
    paths = [TOOLKITS / name for name in names]
    version = Path(__file__).resolve().parents[3] / "VERSION"
    executors = [Path(__file__).with_name(name) for name in ("pipeline.py", "precheck.py", "deploy.py", "hygiene.py",
                                                        "verification_scope.py", "verification_plan.py", "change_scope.py")]
    return {"runtime": [platform.system(), platform.machine(), sys.executable, sys.version],
            "platform": [digest(p.read_bytes()) if p.is_file() else None for p in [version, *executors]],
            "toolkits": {name: digest(p.read_bytes()) if p.is_file() else None for name, p in zip(names, paths, strict=True)},
            "environment": {k: digest(v.encode()) for k, v in safe_env().items()},
            "deploymentTools": {k: digest(os.environ[k].encode()) for k in
                                ("KUBECONFIG", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG") if k in os.environ}}


def definition(spec: dict) -> dict:
    return {k: v for k, v in spec.items() if k not in MUTABLE}


def tests_fingerprint(project: str, cfg: dict, commit: str) -> str:
    if cfg["tests"] == "platform":
        return g.tests_hash(project, cfg, commit) or "no-test-source"
    root = g.repo(project)
    empty = "4b825dc642cb6eb9a060e54bf8d69288fbee4904" if len(commit) == 40 else digest(b"tree 0\0")
    files = set(git_raw(root, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", empty, commit,
                        "--", *(f":(glob){pattern}" for pattern in cfg["test_files"])).split(b"\0"))
    tree = git_raw(root, "ls-tree", "-r", "-z", commit)
    matched = [entry for entry in tree.split(b"\0") if entry and entry.partition(b"\t")[2] in files]
    return digest(b"\0".join(matched)) if matched else "no-test-source"


def params(run: Run, i: int, attempt: int, inputs: dict) -> dict:
    return dict(inputs["binding"], project=run.project, run_id=f"RUN-{run.n}", step_id=f"step-{i}", attempt=attempt,
                commit=run.commit, config_hash=inputs["configHash"], tests_hash=inputs["testsHash"],
                target_rules=inputs["targetRules"], check_definition=inputs["definition"])


def selection(project, cfg, base, commit, steps, service=None):
    rules = target_rules(cfg, service)
    files = sorted(g.changed_between(project, base, commit)) if base is not None else git_full_tree(project, commit, None)
    targets = scope.resolve_targets(files, rules)["targets"]
    actual = [x for x in steps if not x.get("target") or x["target"] in targets]
    missing = set(targets) - {x["target"] for x in actual if x.get("target")}
    if missing:
        raise Refused("选定验证档位缺少目标检查", sorted(missing))
    return actual


def freeze(run: Run, steps: list[dict], cfg: dict, *, base: str | None, phase: str,
           purpose: str, risk: str, profile: str, reason: str, integration=None, release=None,
           production=False, initial=False, history=None, context=None) -> None:
    """以业务行及入队计划为输入，为每个实际步骤固定一份独立执行计划与清单。"""
    runtime_input = runtime()
    config = config_fingerprint(cfg, phase)
    tests = tests_fingerprint(run.project, cfg, run.commit)
    bindings = []
    for i, spec in enumerate(steps):
        if spec["do"] not in CHECKS:
            continue
        baseline = spec.get("scope_base", base)
        env, svc = spec.get("scope_env"), spec.get("scope_service")
        first = phase == "release_prepare" and baseline is None
        initial_step = spec.get("scope_initial", initial) or first
        protected = production or initial_step
        binding = {"base": baseline, "phase": phase, "purpose": spec.get("scope_purpose", purpose), "risk": risk,
                   "profile": "default" if protected else spec.get("scope_profile", profile),
                   "profile_reason": spec.get("scope_reason", reason), "task_id": run.task,
                   "integration_id": integration, "release_id": release, "env": env, "service": svc,
                   "production": production, "initial_release": initial_step,
                   "no_base_policy": "full_tree" if first else "reject"}
        bindings.append((i, spec, binding))
    checks = [definition(x) for x in steps if x["do"] in CHECKS or x["do"] == "toolkit"]
    for i, spec, binding in bindings:
        command = definition(spec)
        inputs = {"binding": binding, "configHash": config, "testsHash": tests,
                  "targetRules": target_rules(cfg, binding["service"]),
                  "definition": {"step": command, "checks": checks, "runtime": runtime_input, **executor_inputs(spec), "context": context or {}}}
        args = params(run, i, 1, inputs)
        spec["scope"] = inputs | {"plan": scope.build_execution_plan(**args), "manifest": scope.build_scope(**args)}
    steps[0]["verification_parallel"] = (cfg.get("verification_scope") or {}).get("max_parallel", 8)
    steps[0]["verification"] = {"version": 2, "phase": phase, "purpose": purpose, "base": base,
                                "candidate": run.commit, "configHash": config, "checks": [i for i, _, _ in bindings],
                                **(history or {})}


def steps_for(s, n: int) -> list[Step]:
    return list(s.scalars(select(Step).where(Step.run == n).order_by(Step.i)))


def keys(steps) -> tuple[str, ...]:
    """只有每个预计执行的检查都有覆盖键，才可比较。"""
    specs = [x.spec if isinstance(x, Step) else x for x in steps]
    checks = [x for x in specs if x["do"] in CHECKS]
    if not checks or any("scope" not in x for x in checks):
        return ()
    return tuple(x["scope"]["manifest"]["coverageKey"] for x in checks)


def coverage_source(s, run: Run, wanted: tuple, *, pending=False, only_running=False, after=0, run_n=None, same_task=False) -> Run | None:
    if not wanted or unresolved_unknown(s, run, wanted) is not None:
        return None
    statuses = ("运行中",) if only_running else ("通过", "运行中") if pending else ("通过",)
    q = select(Run).where(Run.project == run.project, Run.commit == run.commit, Run.tests_hash == run.tests_hash,
                          Run.trial.is_(run.trial), Run.phase == run.phase, Run.status.in_(statuses),
                          Run.n > after, Run.n != run.n)
    if same_task:
        q = q.where(Run.task == run.task)
    if run_n is not None:
        q = q.where(Run.n == run_n)
    for candidate in s.scalars(q.order_by(Run.n.desc())):
        rows = steps_for(s, candidate.n)
        if keys(rows) == wanted and (candidate.status == "运行中" or confirmed(s, rows)):
            return candidate
    return None


def confirmed(s, rows: list[Step]) -> bool:
    """绿灯须落到具体实际执行过且覆盖键相同的来源。复用直接引用源步骤。"""
    if not keys(rows):
        return False
    return all(step_confirmed(s, x) for x in rows if x.spec.get("scope"))


def attempt_identity(x: Step, attempt: dict) -> tuple[dict, dict]:
    """用步骤自己的冻结计划和本次尝试号核对记录里的身份。"""
    inputs = x.spec["scope"]
    key = inputs["manifest"]["coverageKey"]
    plan = inputs["plan"] | {"attempt": x.attempts}
    expected = scope.execution_identity(plan | {"scopeId": scope.compute_scope_id(plan, key)}) | {"coverageKey": key}
    expected.update({field: plan[field] for field in ("base", "commit", "configHash", "testsHash",
                                                      "targetRulesHash", "checkDefinitionHash")})
    manifest = attempt.get("manifest") or {}
    actual = {field: manifest[field] for field in expected if field in manifest and field != "executionKey"}
    try:
        actual["executionKey"] = scope.execution_key(manifest)
    except Refused:
        pass
    differences = {field: {"expected": value, "actual": actual.get(field, "<missing>")}
                   for field, value in expected.items() if field not in actual or not strict_equal(value, actual[field])}
    if not strict_equal(attempt.get("attempt"), x.attempts):
        differences["recordedAttempt"] = {"expected": x.attempts, "actual": attempt.get("attempt")}
    return actual, differences


def source_confirmed(s, source: dict, key: str) -> bool:
    if not isinstance(source, dict) or type(source.get("run")) is not int or type(source.get("step")) is not int:
        return False
    origin = s.get(Step, (source["run"], source["step"]))
    origin_run = s.get(Run, source["run"])
    if not origin_run or origin_run.status != "通过" or not origin or origin.state != "pass" or not origin.spec.get("scope"):
        return False
    result = (origin.spec.get("scope_attempts") or [{}])[-1]
    return (result.get("status") == "passed" and strict_equal(result.get("exitCode"), 0)
            and result.get("manifest", {}).get("coverageKey") == key and bool(result.get("manifestFileSha256"))
            and not attempt_identity(origin, result)[1] and strict_equal(source, origin_ref(origin, result)))


def step_confirmed(s, x: Step) -> bool:
    inputs = x.spec.get("scope")
    if not inputs:
        return x.state == "pass"
    final = (x.spec.get("scope_attempts") or [{}])[-1]
    key = inputs["manifest"]["coverageKey"]
    if (x.state != "pass" or final.get("status") not in PASS or not strict_equal(final.get("exitCode"), 0)
            or attempt_identity(x, final)[1]):
        return False
    if final.get("status") == "reused":
        return bool((source := final.get("source")) and source_confirmed(s, source, key))
    return bool(final.get("manifestFileSha256"))


def workflow_result(s, r: Run, ok: bool) -> bool:
    if not ok:
        return False
    rows = steps_for(s, r.n)
    if rows and rows[0].spec.get("verification") and not confirmed(s, rows):
        r.failures = [*r.failures, {"name": "验证结果", "message": "验证结果缺少已确认的执行来源", "category": "unknown"}]
        return False
    return ok


def unresolved_unknown(s, run: Run, wanted: tuple) -> Step | None:
    """同一覆盖输入的未决尝试会阻断新请求，也会使此前的通过失效。"""
    if not wanted:
        return None
    q = select(Step).join(Run, Run.n == Step.run).where(
        Run.project == run.project, Run.commit == run.commit, Run.phase == run.phase,
        Run.trial.is_(run.trial), Run.n != run.n,
        func.json_extract(Step.spec, "$.scope_attempts[#-1].status") == "unknown",
        Step.spec["scope"]["manifest"]["coverageKey"].as_string().in_(wanted),
    ).order_by(Run.n.desc(), Step.i).limit(1)
    return s.scalar(q)


def refuse_unknown(s, run: Run, steps) -> None:
    if unknown := unresolved_unknown(s, run, keys(steps)):
        raise Refused(f"RUN-{unknown.run} 第 {unknown.i} 步结果仍未知，同一验证输入保持阻断")


def origin_ref(x: Step, attempt: dict) -> dict:
    return {"run": x.run, "step": x.i, "attempt": attempt["attempt"], **scope.execution_identity(attempt["manifest"]),
            "coverageKey": attempt["manifest"]["coverageKey"]}


def reuse_step(run: Run, i: int) -> dict | None:
    with read() as s:
        rows = steps_for(s, run.n)
        found = coverage_source(s, run, keys(rows))
        if not found:
            return None
        other = s.get(Step, (found.n, i))
        if not other or not other.spec.get("scope"):
            return None
        final = other.spec["scope_attempts"][-1]
        if final["manifest"]["coverageKey"] != rows[i].spec["scope"]["manifest"]["coverageKey"]:
            return None
        return final.get("source") or origin_ref(other, final)


def _root() -> Path:
    return DATA.resolve() / "verification"


def initialize() -> None:
    """首次独占初始化。标记先落盘，初始化中断后保留现场供核实。"""
    root = _root()
    root.mkdir(mode=0o700, exist_ok=True)
    with (DATA / ".verification-initialize").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        mark, path = DATA / ".verification-initialized", root / "execution.sqlite"
        if mark.exists():
            if not path.is_file():
                raise Refused("验证占用库缺失，须核对历史占用")
            return
        with mark.open("xb") as f:
            f.flush()
            os.fsync(f.fileno())
        fd = os.open(DATA, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        SQLiteExecutionReservation.initialize(path)


def reservation() -> SQLiteExecutionReservation:
    return SQLiteExecutionReservation(_root() / "execution.sqlite")


def bound(s, run: Run, i: int, spec: dict, attempt: int) -> tuple[dict, dict]:
    """独立用运行、当前配置和步骤定义复建计划，比较入队时冻结的版本。"""
    inputs = spec["scope"]
    p = s.get(Project, run.project)
    cfg = trusted_config(p)
    args = params(run, i, attempt, inputs)
    binding = inputs["binding"]
    it = s.get(Integration, int(binding["integration_id"][4:])) if binding["integration_id"] else None
    rel = s.get(Release, run.release) if run.release else None
    task = s.get(Task, run.task) if run.task else None
    checkout = s.get(Step, (run.n, 0)).spec["verification"]
    actual_phase = {"集成": "integration", "准备": "release_prepare", None: "task"}.get(run.phase)
    if (binding["phase"] != actual_phase or binding["purpose"] != spec.get("scope_purpose", checkout["purpose"])
            or binding["base"] != spec.get("scope_base", checkout["base"]) or binding["task_id"] != run.task
            or binding["env"] != spec.get("scope_env") or binding["service"] != spec.get("scope_service")
            or (actual_phase == "integration" and (not it or it.run != run.n or it.commit != run.commit or it.base_commit != checkout["base"]))
            or (actual_phase == "release_prepare" and (not rel or binding["release_id"] != f"REL-{rel.n}"
                                                     or binding["env"] != rel.env or rel.commit != run.commit
                                                     or binding["service"] not in (rel.services or [None])
                                                     or inputs["definition"]["context"] != {"version": rel.version, "topics": rel.topics}))
            or (actual_phase == "task" and binding["purpose"] != ("trial" if run.trial else "formal"))
            or (task and (task.base != checkout["base"] or task.risk != binding["risk"] or (not run.trial and (task.delivery or {}).get("commit") != run.commit)))):
        raise scope.ScopePolicyError("binding_mismatch", "验证阶段、目标、基线或单据与入队时不符")
    if rel:
        from .deploy_gates import holders, live
        service = binding["service"]
        deployed = holders(s, run.project, rel.env).get(service) if service else live(s, run.project, rel.env)
        environment = cfg["environments"][rel.env]
        current_base = deployed.commit if deployed else environment.get("baseline")
        if binding["base"] != current_base or binding["initial_release"] != (deployed is None) or binding["production"] != bool(environment.get("production")):
            raise scope.ScopePolicyError("baseline_mismatch", "发布环境或服务基线已变化，须重新准备")
    if (inputs["configHash"] != config_fingerprint(cfg, binding["phase"])
            or inputs["testsHash"] != tests_fingerprint(run.project, cfg, run.commit)
            or not strict_equal(inputs["targetRules"], target_rules(cfg, binding["service"]))
            or not strict_equal(inputs["definition"]["step"], definition(spec))
            or any(not strict_equal(inputs["definition"].get(k), v) for k, v in executor_inputs(spec).items())
            or not strict_equal(inputs["definition"]["runtime"], runtime())):
        raise scope.ScopePolicyError("input_mismatch", "配置、测试、步骤、目标映射或执行环境在入队后变化")
    plan = scope.build_execution_plan(**args)
    original = scope.build_execution_plan(**(args | {"attempt": 1}))
    if not strict_equal(inputs["plan"], original):
        raise scope.ScopePolicyError("plan_mismatch", "入队执行计划与当前步骤不一致")
    manifest = inputs["manifest"] if attempt == 1 else scope.build_scope(**args)
    return manifest, plan


def record(x: Step, changes: dict) -> None:
    history = x.spec.get("scope_attempts", [])
    previous = history[-1] if history and history[-1]["attempt"] == x.attempts else {}
    x.spec = x.spec | {"scope_attempts": [*(history[:-1] if previous else history),
                                           previous | {"attempt": x.attempts} | changes]}


def verify_checkout(run: Run, cfg: dict, cwd: Path) -> None:
    if (cwd.resolve() != cwd.parent.resolve() / cwd.name
            or Path(g.git(cwd, "rev-parse", "--show-toplevel")).resolve() != cwd.resolve()
            or Path(g.git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
            != (g.repo(run.project) / ".git").resolve()):
        raise scope.ScopePolicyError("checkout_mismatch", "实际工作目录不是本次运行的受管检出")
    if cfg["tests"] == "platform" and run.tests_hash and g.hash_dir(cwd.parent / "tests") != run.tests_hash:
        raise scope.ScopePolicyError("tests_mismatch", "检出的测试夹具与入队时不符")


def verify_reuse(run: Run, i: int, spec: dict, attempt: int, cwd: Path) -> tuple[dict, dict]:
    with read() as s:
        manifest, plan = bound(s, run, i, spec, attempt)
        verify_checkout(run, trusted_config(s.get(Project, run.project)), cwd)
    scope.validate_scope(manifest, execution_plan=plan, target_rules=spec["scope"]["targetRules"], checkout_dir=cwd)
    return manifest, plan


def prepare(run: Run, i: int, spec: dict, attempt: int, cwd: Path) -> tuple[dict, dict, dict]:
    with read() as s:
        manifest, plan = bound(s, run, i, spec, attempt)
        cfg = trusted_config(s.get(Project, run.project))
    verify_checkout(run, cfg, cwd)
    try:
        initialize()
    except (OSError, ReservationStoreError, Refused) as exc:
        raise scope.ScopePolicyError("reservation_failed", "验证占用库无法打开，须核对历史执行") from exc
    delivery = _root() / "manifests"
    delivery.mkdir(mode=0o700, exist_ok=True)
    env = scope.provide_manifest(manifest, delivery)
    path = env["AP_CHANGE_MANIFEST"]
    with Path(path).open("rb") as stream:
        os.fsync(stream.fileno())
    fd = os.open(delivery, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    with tx() as s:
        x = s.get(Step, (run.n, i))
        if x.state != "running" or x.attempts != attempt or any(
                a["attempt"] == attempt for a in x.spec.get("scope_attempts", [])):
            raise scope.ScopePolicyError("replay_denied", "步骤尝试已有交付记录，保留原记录")
        record(x, {"manifest": manifest, "plan": plan, "path": path, "status": "prepared"})
    return env, manifest, plan


def authorize(run: Run, i: int, spec: dict, cwd: Path, env: dict, manifest: dict, plan: dict) -> dict:
    with read() as s:
        x = s.get(Step, (run.n, i))
        attempt = x.spec["scope_attempts"][-1]
        if x.state != "running" or attempt["attempt"] != plan["attempt"]:
            raise scope.ScopePolicyError("execution_mismatch", "运行步骤已改变，未启动")
    gate = scope.authorize_execution(manifest, execution_plan=plan, target_rules=spec["scope"]["targetRules"],
                                     checkout_dir=cwd, env_vars=env, expected_manifest_path=attempt["path"],
                                     reserve_execution=reservation())
    with tx() as s:
        record(s.get(Step, (run.n, i)), {"status": "reserved", "manifestFileSha256": gate["manifestFileSha256"]})
    return gate


def fresh(s, run: Run, rows: list[Step], *, passed: bool = True) -> bool:
    wanted = keys(rows)
    if (not wanted or unresolved_unknown(s, run, wanted) is not None
            or (passed and (run.status != "通过" or not confirmed(s, rows)))):
        return False
    try:
        for row in rows:
            if row.spec.get("scope"):
                inputs = row.spec["scope"]
                manifest, plan = bound(s, run, row.i, row.spec, 1)
                scope.validate_scope(manifest, execution_plan=plan, target_rules=inputs["targetRules"])
    except (Refused, OSError, KeyError, TypeError, ValueError):
        return False
    return True


def reconcile(x: Step) -> str:
    attempt = (x.spec.get("scope_attempts") or [{}])[-1]
    manifest = attempt.get("manifest")
    if not manifest:
        return "no-delivery"
    try:
        return reservation().reconcile(scope_id=manifest["scopeId"], execution_key=scope.execution_key(manifest)).value
    except (OSError, ReservationStoreError, ValueError):
        return "unknown"


def target_execution(s, x: Step) -> dict:
    attempt = (x.spec.get("scope_attempts") or [{}])[-1]
    status = attempt.get("status", "skipped" if x.state == "skipped" else "notExecuted")
    result = {"step": x.i, "status": status}
    if "exitCode" in attempt:
        result["exitCode"] = attempt["exitCode"]
    if attempt.get("manifest") or status in PASS:
        actual, mismatches = attempt_identity(x, attempt)
        result.update(actual)
        if mismatches:
            result["identityMismatches"] = mismatches
    if source := attempt.get("source"):
        result["source"] = source
    if status == "reused" and not (source and source_confirmed(s, source, x.spec["scope"]["manifest"]["coverageKey"])):
        result.setdefault("identityMismatches", {})["source"] = {"expected": "与冻结计划匹配的实跑来源", "actual": source}
    if status in PASS:
        result["confirmed"] = step_confirmed(s, x)
    return result


def summarize_target(item: dict, executions: list[dict], report: dict) -> None:
    if not executions:
        return
    target = item["target"]
    mismatched = set()
    bad_exit = False
    failures = []
    for result in executions:
        fields = result.get("identityMismatches", {})
        status, code = result["status"], result.get("exitCode")
        if fields:
            mismatched.update(fields)
            report["identityMismatches"].append({"target": target, "step": result["step"],
                                                 "mismatchedFields": list(fields), "fieldDiffs": fields})
        if status in PASS and not strict_equal(code, 0) or "exitCode" in result and type(code) is not int:
            bad_exit = True
            report["exitCodeErrors"].append({"target": target, "step": result["step"], "status": status, "exitCode": code,
                                             "reason": "通过状态须有原始退出码 0" if status in PASS else "退出码须为整数"})
        if not result.get("confirmed"):
            failures.append(result)
    representative = next((r for r in failures if r.get("exitCode") not in (None, 0)), None)
    representative = representative or next(iter(failures), executions[0])
    has_exit = "exitCode" in representative
    status = "passed" if not failures else "failed" if has_exit or any(r["status"] in PASS for r in failures) else "skipped"
    reasons = [f"第 {r['step']} 步结果未通过对账（{r['status']}）" for r in failures]
    item.update(status=status, ok=not failures, identityMatched=not mismatched, mismatchedFields=sorted(mismatched),
                exitCodeValid=not bad_exit, failureReasons=reasons)
    if has_exit:
        item["exitCode"] = representative["exitCode"]


def target_reports(s, rows: list[Step]) -> list[dict]:
    groups = {}
    for x in rows:
        inputs = x.spec.get("scope")
        if inputs and x.spec["do"] == "run":
            manifest = inputs["manifest"]
            binding = tuple(manifest[k] for k in ("phase", "purpose", "base", "env", "service"))
            groups.setdefault(binding, []).append(x)
    reports = []
    for checks in groups.values():
        inputs = checks[0].spec["scope"]
        manifest, rules = inputs["manifest"], inputs["targetRules"]
        # 组清单只提供预期目标；执行结果按各自的步骤计划对账。
        report = scope.reconcile_targets(manifest, [], target_rules=rules, execution_plan=inputs["plan"])
        executions = {target: [] for target in report["expectedTargets"]}
        for x in checks:
            if (target := x.spec.get("target")) in executions:
                executions[target].append(target_execution(s, x))
        if executions:
            report["reasons"] = []
            report["missingTargets"] = []
            for item in report["perTarget"]:
                target = item["target"]
                summarize_target(item, executions[target], report)
                report[f"{item['status']}Targets"].append(target)
                report["reasons"].extend(f"{target}：{reason}" for reason in item["failureReasons"])
            report["ok"] = not report["reasons"]
            report["status"] = "passed" if report["ok"] else "failed"
        reports.append({"base": manifest["base"], "env": manifest["env"], "service": manifest["service"],
                        "purpose": manifest["purpose"], "executions": executions, "reconciliation": report})
    return reports


def describe(s, run: Run, rows: list[Step], *, preview: bool, step: int | None, attempt: int | None,
             expected: dict | None) -> dict:
    from .pipeline import run_dir
    header = rows[0].spec.get("verification") if rows else None
    if not header:
        return {"run": f"RUN-{run.n}", "status": run.status, "history": "legacy", "executionPermitted": False,
                "manifest": rows[0].spec.get("manifest") if rows else None, "failures": run.failures}
    if expected and step is None:
        raise Refused("指定期望字段时须绑定 step")
    fields = {"phase", "purpose", "base", "commit", "config_hash", "scope_id", "execution_key", "manifest_path"}
    if expected and (wrong := set(expected) - fields):
        raise Refused("预演期望字段不受支持", sorted(wrong))
    details = []
    for x in rows:
        inputs = x.spec.get("scope")
        if not inputs or (step is not None and x.i != step):
            continue
        history = x.spec.get("scope_attempts", [])
        selected = [a for a in history if attempt is None or a["attempt"] == attempt]
        if attempt is not None and not selected and attempt != 1:
            raise Refused(f"第 {x.i} 步没有第 {attempt} 次尝试")
        last = selected[-1] if selected else {}
        manifest = last.get("manifest", inputs["manifest"])
        plan = last.get("plan", inputs["plan"])
        value = {"step": x.i, "name": x.name, "target": x.spec.get("target"), "status": x.state,
                 "manifest": manifest, "plan": plan, "attempts": selected, "firstFailure": next((
                     a for a in history if a.get("status") not in PASS | {"prepared", "reserved"}), None)}
        if preview:
            if run.n and run.status == "运行中":
                bound(s, run, x.i, x.spec, manifest["attempt"])
            path = last.get("path")
            if expected and "manifest_path" in expected and path != expected["manifest_path"]:
                raise Refused("交付路径与期望不符")
            if expected and "execution_key" in expected and scope.execution_key(manifest) != expected["execution_key"]:
                raise Refused("执行槽位与期望不符")
            if expected and "scope_id" in expected and manifest["scopeId"] != expected["scope_id"]:
                raise Refused("执行范围标识与期望不符")
            validated = {f"expected_{k}": v for k, v in (expected or {}).items()
                         if k not in {"manifest_path", "execution_key", "scope_id"}}
            cwd = run_dir(run.n) / "src"
            value["validation"] = scope.validate_scope(
                manifest, execution_plan=plan, target_rules=inputs["targetRules"],
                checkout_dir=cwd if run.n and cwd.is_dir() else None,
                env_vars=scope.manifest_env(manifest, path) if path else None, expected_manifest_path=path, **validated,
            )
        details.append(value)
    if step is not None and not details:
        raise Refused(f"第 {step} 步没有范围清单")
    return {"run": f"RUN-{run.n}" if run.n else None, "status": run.status, "inputs": header, "steps": details,
            "targets": target_reports(s, rows), "failures": run.failures, "executionPermitted": False}


def run_scope(actor: Actor, reference: str, preview: bool = False, step: int | None = None,
              attempt: int | None = None, expected: dict | None = None) -> dict:
    """检查已冻结验证计划和历史，或预演当前任务候选。只读取已存在的对象。"""
    from . import pipeline as pl

    if actor.kind == "user":
        raise Refused("验证范围只对主会话及拥有对应任务的有效 Worker 开放")
    if not reference:
        raise Refused("须提供 task、RUN、INT 或 REL 编号")
    if (step is not None and step < 1) or (attempt is not None and attempt < 1):
        raise Refused("step 与 attempt 须为正整数")
    if not preview and expected is not None:
        raise Refused("仅预演支持期望字段")
    with read() as s:
        if m := re.fullmatch(r"(RUN|INT|REL)-(\d+)", reference):
            kind, value = m[1], int(m[2])
            if kind == "RUN":
                run = get(s, Run, value, "运行")
            elif kind == "INT":
                i = get(s, Integration, value, "集成")
                run = s.get(Run, i.run) if i.run else None
            else:
                get(s, Release, value, "发布")
                run = s.scalar(select(Run).where(Run.release == value, Run.phase == "准备").order_by(Run.n.desc()))
            if not run:
                raise Refused("该单据没有验证运行")
            return describe(s, run, steps_for(s, run.n), preview=preview, step=step, attempt=attempt, expected=expected)
        t = get(s, Task, reference, "任务")
        if not preview:
            run = s.scalar(select(Run).where(Run.task == t.id).order_by(Run.n.desc()))
            if not run:
                raise Refused("任务没有验证运行，请使用 --preview 预演候选")
            return describe(s, run, steps_for(s, run.n), preview=False, step=step, attempt=attempt, expected=expected)
        p = s.get(Project, t.project)
        cfg = trusted_config(p)
        working = t.status == "running"
        commit = g.git(g.worktree(t.id), "rev-parse", "HEAD") if working else (t.delivery or {}).get("commit")
        if not commit:
            raise Refused("任务没有已提交候选")
        files = g.changed_between(p.id, t.base, commit)
        tests = g.tests_hash(p.id, cfg, commit)
        if not tests:
            raise Refused("任务没有测试代码")
        profile, selected, reason = pl.select_profile(cfg, t.risk, files, trial=working)
        steps = pl.plan(cfg, selection(p.id, cfg, t.base, commit, selected), base=t.base)
        run = Run(n=0, project=p.id, task=t.id, commit=commit, tests_hash=tests, trial=working, status="预演", failures=[])
        freeze(run, steps, cfg, base=t.base, phase="task", purpose="trial" if working else "formal",
                  risk=t.risk, profile=profile, reason=reason)
        rows = [Step(i=i, spec=x, name=x["name"], state="pending") for i, x in enumerate(steps)]
        return describe(s, run, rows, preview=True, step=step, attempt=attempt, expected=expected)
