"""验证范围 v2 的独立受信执行计划、严格期望校验与 AP_CHANGE_MANIFEST 交付文件绑定。

纯模块：不执行任何项目命令、测试脚本或 Git Hook。
受信执行计划须由调用方基于平台配置独立构造，禁止从待校验清单抄写。
"""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .change_scope_diagnostics import diagnostic_text, diagnostic_value, safe_diagnostic_repr
from .change_scope_git import check_full_sha
from .change_scope_targets import (
    ScopeArgumentError,
    ScopePolicyError,
    check_json_integer,
    execution_key,
    hash_target_rules,
    is_nonempty_str,
    sha256_json,
    strict_equal,
)

SCHEMA_VERSION = 2
PHASES = ("task", "integration", "release_prepare")
PHASE_PURPOSES: dict[str, frozenset[str]] = {
    "task": frozenset({"trial", "formal"}),
    "integration": frozenset({"integration", "precheck"}),
    "release_prepare": frozenset({"release_prepare", "supplemental", "precheck"}),
}
RISKS = ("low", "medium", "high")
_RISK_ORDER: dict[str, int] = {"low": 0, "medium": 1, "high": 2}
NO_BASE_POLICIES = ("reject", "full_tree")
BASE_POLICIES = ("diff", "full_tree")
SCOPE_KINDS = ("diff", "empty_diff", "full_tree")

ENV_BASE_COMMIT = "AP_BASE_COMMIT"
ENV_COMMIT = "AP_COMMIT"
ENV_CHANGE_MANIFEST = "AP_CHANGE_MANIFEST"

PLAN_KIND = "execution_plan"
_MANIFEST_DERIVED_KEYS = (
    "scopeId", "coverageKey", "files", "fileCount", "filesHash", "scopeKind", "emptyDiff",
)
_PLAN_MANIFEST_FIELDS = (
    "production",
    "initialRelease",
    "risk",
    "profile",
    "profileReason",
    "project",
    "phase",
    "purpose",
    "runId",
    "stepId",
    "attempt",
    "taskId",
    "integrationId",
    "releaseId",
    "env",
    "service",
    "base",
    "basePolicy",
    "commit",
    "configHash",
    "testsHash",
    "targetRulesHash",
    "checkDefinitionHash",
    "schemaVersion",
)
MANIFEST_REQUIRED_KEYS = (*_PLAN_MANIFEST_FIELDS, *_MANIFEST_DERIVED_KEYS)
_PLAN_REQUIRED_KEYS = ("kind", "trusted", "source", *_PLAN_MANIFEST_FIELDS)
_PLAN_ALLOWED_KEYS = frozenset((*_PLAN_REQUIRED_KEYS, "manifestPath", "planId", "executionKey"))
_PLAN_CORE_KEYS = (*_PLAN_MANIFEST_FIELDS, "manifestPath")


class _UnsetType:
    """区分参数“未传入”与显式传入 None（如明确不绑定服务 service=None）。"""

    def __repr__(self) -> str:
        return "UNSET"


UNSET = _UnsetType()


def check_attempt(value: Any, label: str = "attempt") -> int:
    if type(value) is not int or value < 1:
        raise ScopeArgumentError("invalid_attempt", f"{label} 须为大于等于 1 的正整数")
    return check_json_integer(value, label, "invalid_attempt")


def check_bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise ScopeArgumentError("invalid_type", f"{label} 须为布尔值")
    return value


def require_fields(obj: Mapping[str, Any], fields: tuple[str, ...], label: str, code: str) -> None:
    missing = sorted(field for field in fields if field not in obj)
    if missing:
        raise ScopeArgumentError(code, f"{label} 缺少必需字段：{', '.join(missing)}", missing=missing)


def check_required_str(value: Any, label: str, code: str = "missing_field") -> str:
    if not is_nonempty_str(value):
        raise ScopeArgumentError(code, f"{label} 须为首尾无空白的非空字符串")
    return value


def check_optional_str(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if not is_nonempty_str(value):
        raise ScopeArgumentError("invalid_field", f"{label} 若填写须为首尾无空白的非空字符串")
    return value


def check_file_path_str(value: Any, label: str) -> Path:
    if isinstance(value, Path):
        raw = str(value)
    elif isinstance(value, str):
        raw = value
    else:
        raise ScopeArgumentError("invalid_path", f"{label} 须为非空路径字符串或 Path")
    if not raw or not raw.strip() or "\0" in raw:
        raise ScopeArgumentError("invalid_path", f"{label} 须为非空且不含 NUL 的有效路径")
    return Path(raw)


def check_manifest_path(value: Any, label: str) -> str:
    path = check_file_path_str(value, label)
    raw = str(value)
    if not path.is_absolute() or raw != str(path) or ".." in path.parts:
        raise ScopeArgumentError("invalid_path", f"{label} 须为可直接打开的规范绝对路径")
    return raw


def hash_check_definition(check_definition: Mapping[str, Any]) -> str:
    """对检查定义（命令数组、工具类型、目录、参数、环境变量、报告路径等）计算确定性摘要。"""
    if not isinstance(check_definition, Mapping) or not check_definition:
        raise ScopeArgumentError("invalid_check_definition", "check_definition 须为非空映射对象")
    try:
        return sha256_json(dict(check_definition))
    except (TypeError, ValueError, RecursionError) as exc:
        raise ScopeArgumentError(
            "invalid_check_definition", f"check_definition 不可 JSON 序列化：{diagnostic_text(str(exc))}"
        ) from exc


def validate_phase_bindings(
    *,
    phase: str,
    purpose: str,
    task_id: str | None,
    integration_id: str | None,
    release_id: str | None,
    env: str | None,
    service: str | None,
    production: bool,
    initial_release: bool,
    risk: str,
    profile: str,
) -> None:
    phase = check_required_str(phase, "phase", code="invalid_phase")
    purpose = check_required_str(purpose, "purpose", code="invalid_purpose")
    risk = check_required_str(risk, "risk", code="invalid_risk")
    if phase not in PHASES:
        raise ScopeArgumentError(
            "invalid_phase",
            f"不支持的验证阶段 phase：{safe_diagnostic_repr(phase)}，须为 {', '.join(PHASES)}",
        )
    if purpose not in PHASE_PURPOSES[phase]:
        raise ScopeArgumentError(
            "invalid_purpose",
            f"阶段 {phase} 不允许使用目的 {safe_diagnostic_repr(purpose)}（允许：{', '.join(sorted(PHASE_PURPOSES[phase]))}）",
        )
    if risk not in RISKS:
        raise ScopeArgumentError("invalid_risk", f"risk 须为 {', '.join(RISKS)} 之一")
    if phase == "task":
        if not task_id:
            raise ScopeArgumentError("missing_binding", "task 阶段缺少必需绑定 taskId")
        if any(x is not None for x in (integration_id, release_id, env, service)):
            raise ScopePolicyError("identity_mismatch", "task 阶段禁止绑定 integrationId、releaseId、env 或 service")
        if production or initial_release:
            raise ScopePolicyError("invalid_phase_flag", "task 阶段禁止设置 production 或 initialRelease")
    elif phase == "integration":
        if not integration_id:
            raise ScopeArgumentError("missing_binding", "integration 阶段缺少必需绑定 integrationId")
        if task_id is not None or release_id is not None:
            raise ScopePolicyError("identity_mismatch", "integration 阶段禁止绑定 taskId 或 releaseId")
        if (env is not None or service is not None) and purpose != "precheck":
            raise ScopePolicyError("identity_mismatch", "integration 阶段仅 precheck 目的允许附带 env/service")
        if service is not None and env is None:
            raise ScopeArgumentError("missing_binding", "绑定 service 时须同时绑定 env")
        if production or initial_release:
            raise ScopePolicyError("invalid_phase_flag", "integration 阶段禁止设置 production 或 initialRelease")
    else:  # release_prepare
        if not release_id:
            raise ScopeArgumentError("missing_binding", "release_prepare 阶段缺少必需绑定 releaseId")
        if not env:
            raise ScopeArgumentError("missing_binding", "release_prepare 阶段缺少必需绑定 env")
        if task_id is not None or integration_id is not None:
            raise ScopePolicyError("identity_mismatch", "release_prepare 阶段禁止绑定 taskId 或 integrationId")

    if risk == "high" and profile != "default":
        raise ScopePolicyError(
            "protection_weakened",
            f"高风险验证禁止降档为 {safe_diagnostic_repr(profile)}，须保持 default 全量档位",
            next="将 profile 设为 default",
        )
    if production and profile != "default":
        raise ScopePolicyError(
            "protection_weakened",
            f"生产发布保护不可弱化：禁止降档为 {safe_diagnostic_repr(profile)}，须保持 default 全量档位",
            next="将 profile 设为 default",
        )
    if initial_release and profile != "default":
        raise ScopePolicyError(
            "protection_weakened",
            f"首次发布保护不可弱化：禁止降档为 {safe_diagnostic_repr(profile)}，须保持 default 全量档位",
            next="将 profile 设为 default",
        )


def resolve_base_policy(
    *, phase: str, base: str | None, initial_release: bool, no_base_policy: str
) -> str:
    if no_base_policy not in NO_BASE_POLICIES:
        raise ScopeArgumentError("invalid_base_policy", f"no_base_policy 须为 {', '.join(NO_BASE_POLICIES)}")
    if base is None:
        if phase != "release_prepare":
            raise ScopePolicyError("missing_base_commit", f"{phase} 阶段必须提供完整的基线提交 SHA，禁止无基线")
        if no_base_policy != "full_tree":
            raise ScopePolicyError(
                "missing_base_commit",
                "首次发布无基线时仅允许显式声明 no_base_policy='full_tree' 枚举整树，否则拒绝",
                next="提供基线提交 base，或显式设置 no_base_policy='full_tree' 与 initial_release=True",
            )
        if not initial_release:
            raise ScopePolicyError(
                "protection_weakened",
                "无基线 full_tree 策略仅适用于首次发布，须显式设置 initial_release=True",
                next="设置 initial_release=True 并使用 profile='default'",
            )
        return "full_tree"
    if no_base_policy == "full_tree":
        raise ScopeArgumentError("conflicting_base_policy", "已提供基线提交 base 时，不能同时指定 no_base_policy='full_tree'")
    check_full_sha(base, "验证基线 base")
    return "diff"


def _compute_plan_id(plan: Mapping[str, Any]) -> str:
    core = {k: plan.get(k) for k in _PLAN_CORE_KEYS}
    return f"plan:{sha256_json(core)[:32]}"


def build_execution_plan(
    *,
    project: str,
    phase: str,
    purpose: str,
    run_id: str,
    step_id: str,
    attempt: int,
    base: str | None,
    commit: str,
    risk: str,
    profile: str,
    profile_reason: str,
    config_hash: str,
    tests_hash: str,
    target_rules: Mapping[str, Any] | None = None,
    target_rules_hash: str | None = None,
    check_definition: Mapping[str, Any] | None = None,
    check_definition_hash: str | None = None,
    task_id: str | None = None,
    integration_id: str | None = None,
    release_id: str | None = None,
    env: str | None = None,
    service: str | None = None,
    production: bool = False,
    initial_release: bool = False,
    no_base_policy: str = "reject",
    manifest_path: Path | str | None = None,
    source: str = "platform_plan",
) -> dict[str, Any]:
    """基于平台独立受信输入构造执行前校验计划（不得抄自待校验清单）。"""
    project = check_required_str(project, "project")
    run_id = check_required_str(run_id, "runId")
    step_id = check_required_str(step_id, "stepId")
    attempt = check_attempt(attempt)
    profile = check_required_str(profile, "profile")
    profile_reason = check_required_str(profile_reason, "profileReason")
    config_hash = check_required_str(config_hash, "configHash")
    tests_hash = check_required_str(tests_hash, "testsHash")
    source = check_required_str(source, "source")
    task_id = check_optional_str(task_id, "taskId")
    integration_id = check_optional_str(integration_id, "integrationId")
    release_id = check_optional_str(release_id, "releaseId")
    env = check_optional_str(env, "env")
    service = check_optional_str(service, "service")
    production = check_bool(production, "production")
    initial_release = check_bool(initial_release, "initialRelease")
    check_full_sha(commit, "候选提交 commit")

    if target_rules is not None:
        computed_rules_hash = hash_target_rules(target_rules)
        if target_rules_hash is not None and target_rules_hash != computed_rules_hash:
            raise ScopePolicyError("target_rules_hash_mismatch", "传入的 target_rules_hash 与受信映射计算结果不一致")
        resolved_rules_hash = computed_rules_hash
    elif target_rules_hash is not None:
        resolved_rules_hash = check_required_str(target_rules_hash, "targetRulesHash")
    else:
        raise ScopeArgumentError("missing_target_rules", "执行计划须提供受信 target_rules 或 target_rules_hash")

    if check_definition is not None:
        computed_check_hash = hash_check_definition(check_definition)
        if check_definition_hash is not None and check_definition_hash != computed_check_hash:
            raise ScopePolicyError("check_definition_hash_mismatch", "传入的 check_definition_hash 与检查定义不一致")
        resolved_check_hash = computed_check_hash
    elif check_definition_hash is not None:
        resolved_check_hash = check_required_str(check_definition_hash, "checkDefinitionHash")
    else:
        raise ScopeArgumentError("missing_check_definition", "执行计划须提供 check_definition 或 check_definition_hash")

    base_policy = resolve_base_policy(
        phase=phase, base=base, initial_release=initial_release, no_base_policy=no_base_policy
    )
    validate_phase_bindings(
        phase=phase,
        purpose=purpose,
        task_id=task_id,
        integration_id=integration_id,
        release_id=release_id,
        env=env,
        service=service,
        production=production,
        initial_release=initial_release,
        risk=risk,
        profile=profile,
    )

    checked_manifest_path = check_manifest_path(manifest_path, "manifest_path") if manifest_path is not None else None

    plan: dict[str, Any] = {
        "kind": PLAN_KIND,
        "schemaVersion": SCHEMA_VERSION,
        "trusted": True,
        "source": source,
        "project": project,
        "phase": phase,
        "purpose": purpose,
        "runId": run_id,
        "stepId": step_id,
        "attempt": attempt,
        "base": base,
        "basePolicy": base_policy,
        "commit": commit,
        "risk": risk,
        "profile": profile,
        "profileReason": profile_reason,
        "configHash": config_hash,
        "testsHash": tests_hash,
        "targetRulesHash": resolved_rules_hash,
        "checkDefinitionHash": resolved_check_hash,
        "taskId": task_id,
        "integrationId": integration_id,
        "releaseId": release_id,
        "env": env,
        "service": service,
        "production": production,
        "initialRelease": initial_release,
        "manifestPath": checked_manifest_path,
    }
    plan["executionKey"] = execution_key(plan)
    plan["planId"] = _compute_plan_id(plan)
    return plan


def validate_execution_plan(plan: Any, *, manifest: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """严格校验独立受信执行计划，拒绝非受信输入或将待校验清单冒充执行计划。"""
    if not isinstance(plan, Mapping):
        raise ScopeArgumentError("invalid_execution_plan", "execution_plan 须为对象（dict）")
    if manifest is not None and plan is manifest:
        raise ScopePolicyError(
            "untrusted_execution_plan",
            "禁止将待校验清单直接作为受信执行计划传入",
            next="由平台独立配置通过 build_execution_plan 构造受信计划",
        )
    derived_overlap = sorted(plan.keys() & set(_MANIFEST_DERIVED_KEYS))
    if derived_overlap:
        raise ScopePolicyError(
            "untrusted_execution_plan",
            f"执行计划包含清单派生字段（{', '.join(derived_overlap)}），受信输入不能抄自待校验清单",
            details={"forbiddenFields": derived_overlap},
        )
    if plan.get("kind") != PLAN_KIND:
        raise ScopePolicyError("untrusted_execution_plan", f"执行计划 kind 须为 {PLAN_KIND!r}")
    if plan.get("trusted") is not True:
        raise ScopePolicyError("untrusted_execution_plan", "拒绝未标记为受信的执行计划（trusted 须为 True）")
    require_fields(plan, _PLAN_REQUIRED_KEYS, "执行计划", "invalid_execution_plan")
    if not is_nonempty_str(plan["source"]):
        raise ScopePolicyError("untrusted_execution_plan", "受信执行计划缺少有效来源声明 source")
    ver = plan["schemaVersion"]
    if type(ver) is not int or ver != SCHEMA_VERSION:
        raise ScopeArgumentError("invalid_execution_plan", f"执行计划仅支持 schemaVersion={SCHEMA_VERSION}")

    unknown_keys = sorted(safe_diagnostic_repr(key) for key in plan if key not in _PLAN_ALLOWED_KEYS)
    if unknown_keys:
        raise ScopeArgumentError("invalid_execution_plan", f"执行计划包含未定义字段：{', '.join(unknown_keys)}")
    project = check_required_str(plan["project"], "execution_plan.project")
    phase = check_required_str(plan["phase"], "execution_plan.phase")
    purpose = check_required_str(plan["purpose"], "execution_plan.purpose")
    run_id = check_required_str(plan["runId"], "execution_plan.runId")
    step_id = check_required_str(plan["stepId"], "execution_plan.stepId")
    attempt = check_attempt(plan["attempt"], "execution_plan.attempt")
    base = plan["base"]
    base_policy = plan["basePolicy"]
    if base_policy not in BASE_POLICIES:
        raise ScopeArgumentError("invalid_execution_plan", f"execution_plan.basePolicy 须为 {', '.join(BASE_POLICIES)}")
    commit = check_full_sha(plan["commit"], "execution_plan.commit")
    risk = check_required_str(plan["risk"], "execution_plan.risk")
    profile = check_required_str(plan["profile"], "execution_plan.profile")
    profile_reason = check_required_str(plan["profileReason"], "execution_plan.profileReason")
    config_hash = check_required_str(plan["configHash"], "execution_plan.configHash")
    tests_hash = check_required_str(plan["testsHash"], "execution_plan.testsHash")
    target_rules_hash = check_required_str(plan["targetRulesHash"], "execution_plan.targetRulesHash")
    check_def_hash = check_required_str(plan["checkDefinitionHash"], "execution_plan.checkDefinitionHash")
    task_id = check_optional_str(plan["taskId"], "execution_plan.taskId")
    integration_id = check_optional_str(plan["integrationId"], "execution_plan.integrationId")
    release_id = check_optional_str(plan["releaseId"], "execution_plan.releaseId")
    env = check_optional_str(plan["env"], "execution_plan.env")
    service = check_optional_str(plan["service"], "execution_plan.service")
    production = check_bool(plan["production"], "execution_plan.production")
    initial_release = check_bool(plan["initialRelease"], "execution_plan.initialRelease")

    no_base_policy = "full_tree" if base is None and base_policy == "full_tree" else "reject"
    expected_policy = resolve_base_policy(
        phase=phase, base=base, initial_release=initial_release, no_base_policy=no_base_policy
    )
    if base_policy != expected_policy:
        raise ScopeArgumentError("invalid_execution_plan", "execution_plan.basePolicy 与 base 不一致")
    validate_phase_bindings(
        phase=phase,
        purpose=purpose,
        task_id=task_id,
        integration_id=integration_id,
        release_id=release_id,
        env=env,
        service=service,
        production=production,
        initial_release=initial_release,
        risk=risk,
        profile=profile,
    )

    mp_raw = plan.get("manifestPath")
    if mp_raw is not None and not isinstance(mp_raw, str):
        raise ScopeArgumentError("invalid_execution_plan", "execution_plan.manifestPath 须为绝对路径字符串或 null")
    checked_mp = check_manifest_path(mp_raw, "execution_plan.manifestPath") if mp_raw is not None else None

    normalized: dict[str, Any] = {
        "kind": PLAN_KIND,
        "schemaVersion": SCHEMA_VERSION,
        "trusted": True,
        "source": plan["source"],
        "project": project,
        "phase": phase,
        "purpose": purpose,
        "runId": run_id,
        "stepId": step_id,
        "attempt": attempt,
        "base": base,
        "basePolicy": base_policy,
        "commit": commit,
        "risk": risk,
        "profile": profile,
        "profileReason": profile_reason,
        "configHash": config_hash,
        "testsHash": tests_hash,
        "targetRulesHash": target_rules_hash,
        "checkDefinitionHash": check_def_hash,
        "taskId": task_id,
        "integrationId": integration_id,
        "releaseId": release_id,
        "env": env,
        "service": service,
        "production": production,
        "initialRelease": initial_release,
        "manifestPath": checked_mp,
    }
    expected_exec_key = execution_key(normalized)
    if "executionKey" in plan and plan["executionKey"] != expected_exec_key:
        raise ScopePolicyError("tampered_execution_plan", "execution_plan.executionKey 与执行身份不一致")
    expected_plan_id = _compute_plan_id(normalized)
    if "planId" in plan and plan["planId"] != expected_plan_id:
        raise ScopePolicyError("tampered_execution_plan", "execution_plan.planId 与计划内容不一致")
    normalized["executionKey"] = expected_exec_key
    normalized["planId"] = expected_plan_id
    return normalized


def _check_field_against_expected(
    field: str, expected: Any, actual: Any, *, source: str
) -> None:
    if strict_equal(actual, expected):
        return
    details = {
        "field": field,
        "expected": diagnostic_value(expected),
        "actual": diagnostic_value(actual),
        "source": source,
    }
    if field in ("production", "initialRelease") and expected is True and actual is False:
        raise ScopePolicyError(
            "protection_weakened",
            f"清单弱化了保护标志 {field}：受信期望 True，实际 False",
            details=details,
        )
    if (
        field == "risk"
        and isinstance(actual, str)
        and isinstance(expected, str)
        and actual in _RISK_ORDER
        and expected in _RISK_ORDER
        and _RISK_ORDER[actual] < _RISK_ORDER[expected]
    ):
        raise ScopePolicyError(
            "protection_weakened",
            f"清单降级了风险级别 risk：受信期望 {safe_diagnostic_repr(expected)}，实际 {safe_diagnostic_repr(actual)}",
            details=details,
        )
    if field == "profile" and expected == "default" and actual != "default":
        raise ScopePolicyError(
            "protection_weakened",
            f"清单降档了验证档位 profile：受信期望 'default'，实际 {safe_diagnostic_repr(actual)}",
            details=details,
        )
    err_code = "replay_denied" if field in ("runId", "stepId", "attempt") else "identity_mismatch"
    raise ScopePolicyError(
        err_code,
        f"清单 {field} 与受信预期错配：期望 {safe_diagnostic_repr(expected)}，实际 {safe_diagnostic_repr(actual)}",
        details=details,
    )


def verify_manifest_against_plan(manifest: Mapping[str, Any], plan: Mapping[str, Any]) -> None:
    """将待校验清单与独立受信执行计划逐项严格比对（含保护标志、风险、档位、原因与所有可空绑定）。"""
    for field in _PLAN_MANIFEST_FIELDS:
        _check_field_against_expected(field, plan[field], manifest[field], source="execution_plan")


def _validate_expected_value(field: str, value: Any) -> Any:
    if field in ("project", "purpose", "runId", "stepId", "profile", "profileReason",
                 "configHash", "testsHash", "targetRulesHash", "checkDefinitionHash"):
        return check_required_str(value, f"expected_{field}", code="invalid_expected_value")
    if field == "phase":
        if not isinstance(value, str) or value not in PHASES:
            raise ScopeArgumentError("invalid_expected_value", f"expected_phase 须为 {', '.join(PHASES)} 之一")
        return value
    if field == "risk":
        if not isinstance(value, str) or value not in RISKS:
            raise ScopeArgumentError("invalid_expected_value", f"expected_risk 须为 {', '.join(RISKS)} 之一")
        return value
    if field == "basePolicy":
        if not isinstance(value, str) or value not in BASE_POLICIES:
            raise ScopeArgumentError("invalid_expected_value", f"expected_base_policy 须为 {', '.join(BASE_POLICIES)} 之一")
        return value
    if field == "attempt":
        return check_attempt(value, "expected_attempt")
    if field in ("production", "initialRelease"):
        return check_bool(value, f"expected_{field}")
    if field == "commit":
        return check_full_sha(value, "expected_commit")
    if field == "base":
        if value is None:
            return None
        return check_full_sha(value, "expected_base")
    if field in ("taskId", "integrationId", "releaseId", "env", "service"):
        return check_optional_str(value, f"expected_{field}")
    raise ScopeArgumentError("invalid_expected_value", f"未知期望字段：{field}")


def verify_expected_overrides(
    manifest: Mapping[str, Any],
    overrides: Mapping[str, Any],
    *,
    plan: Mapping[str, Any] | None = None,
) -> None:
    """校验调用方显式传入的 expected_* 参数：区分 UNSET 与显式 None，严格检查类型并与 plan 对账。"""
    for field, raw_expected in overrides.items():
        if raw_expected is UNSET:
            continue
        expected = _validate_expected_value(field, raw_expected)
        if plan is not None and not strict_equal(plan[field], expected):
            raise ScopeArgumentError(
                "conflicting_expectations",
                f"显式参数 {field}={safe_diagnostic_repr(expected)} 与 execution_plan.{field}={safe_diagnostic_repr(plan[field])} 冲突",
                details={
                    "field": field,
                    "expectedParam": diagnostic_value(expected),
                    "planValue": diagnostic_value(plan[field]),
                },
            )
        _check_field_against_expected(field, expected, manifest[field], source="expected_param")
