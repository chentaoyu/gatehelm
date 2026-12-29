"""验证范围 v2 契约、Git 复核、独立受信计划校验、覆盖键与逐目标对账（独立纯模块）。

当前尚未接入运行时入口（pipeline / integration / deploy / deploy_gates / run_manifest），
仅提供经验证的纯接口与契约实现，供后续协调升级按阶段接入。
不执行任何项目命令、测试脚本或 Git Hook。
"""
from __future__ import annotations

import os
import tempfile
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

from .change_scope_delivery import decode_manifest_json, verify_manifest_delivery
from .change_scope_diagnostics import diagnostic_text, diagnostic_value
from .change_scope_git import (
    SHA_RE,
    check_full_sha,
    git_changed_files,
    git_full_tree,
    verify_checkout_head,
)
from .change_scope_plan import (
    BASE_POLICIES,
    ENV_BASE_COMMIT,
    ENV_CHANGE_MANIFEST,
    ENV_COMMIT,
    MANIFEST_REQUIRED_KEYS,
    NO_BASE_POLICIES,
    PHASE_PURPOSES,
    PHASES,
    PLAN_KIND,
    RISKS,
    SCHEMA_VERSION,
    SCOPE_KINDS,
    UNSET,
    build_execution_plan,
    check_attempt,
    check_bool,
    check_manifest_path,
    check_optional_str,
    check_required_str,
    hash_check_definition,
    require_fields,
    resolve_base_policy,
    validate_execution_plan,
    validate_phase_bindings,
    verify_expected_overrides,
    verify_manifest_against_plan,
)
from .change_scope_targets import (
    RECONCILE_OPTIONAL_DIAGNOSTIC_FIELDS,
    RECONCILE_OPTIONAL_IDENTITY_FIELDS,
    RECONCILE_REQUIRED_FIELDS,
    TARGET_RESULT_STATUSES,
    ScopeArgumentError,
    ScopeError,
    ScopePolicyError,
    canonical_json,
    exact_path_matches,
    execution_key,
    hash_target_rules,
    is_nonempty_str,
    reconcile_target_results,
    resolve_targets,
    sha256_json,
    strict_equal,
    validate_exact_path,
    validate_target_rules,
)
from .redact import redact

_UNSET = UNSET

__all__ = [
    "BASE_POLICIES",
    "ENV_BASE_COMMIT",
    "ENV_CHANGE_MANIFEST",
    "ENV_COMMIT",
    "NO_BASE_POLICIES",
    "PHASES",
    "PHASE_PURPOSES",
    "PLAN_KIND",
    "RECONCILE_OPTIONAL_DIAGNOSTIC_FIELDS",
    "RECONCILE_OPTIONAL_IDENTITY_FIELDS",
    "RECONCILE_REQUIRED_FIELDS",
    "RISKS",
    "SCHEMA_VERSION",
    "SCOPE_KINDS",
    "SHA_RE",
    "TARGET_RESULT_STATUSES",
    "UNSET",
    "ExecutionReservation",
    "ScopeArgumentError",
    "ScopeError",
    "ScopePolicyError",
    "authorize_execution",
    "build_execution_plan",
    "build_scope",
    "compute_scope_id",
    "coverage_key",
    "exact_path_matches",
    "execution_identity",
    "execution_key",
    "hash_check_definition",
    "hash_files",
    "hash_target_rules",
    "manifest_env",
    "provide_manifest",
    "reconcile_targets",
    "resolve_targets",
    "summarize_manifest",
    "validate_execution_plan",
    "validate_scope",
    "validate_target_rules",
]


class ExecutionReservation(Protocol):
    """平台受信接口。仅在同一持久事务唯一占用两个键并确认提交后返回 True。"""

    def __call__(self, *, scope_id: str, execution_key: str) -> bool:
        """占用冲突返回 False，提交状态未知或其他失败须抛异常。"""
        ...


def _check_replay_collection(values: Any, label: str) -> Collection[str]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Collection):
        raise ScopeArgumentError("invalid_replay_guard", f"{label} 须为字符串集合或序列，不能传入单个字符串")
    for item in values:
        if not is_nonempty_str(item):
            raise ScopeArgumentError("invalid_replay_guard", f"{label} 元素须为首尾无空白的非空字符串")
    return values


def hash_files(files: Sequence[str]) -> str:
    """对完整文件路径列表计算确定性 SHA-256 摘要（不截断、不规范化空白/换行）。"""
    if not isinstance(files, (list, tuple)):
        raise ScopeArgumentError("invalid_files", "files 须为有序列表")
    checked = [validate_exact_path(p) for p in files]
    return sha256_json(checked)


def execution_identity(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """提取单次执行证据标识，与可复用覆盖键 coverageKey 严格分离。"""
    return {
        "project": manifest.get("project"),
        "phase": manifest.get("phase"),
        "purpose": manifest.get("purpose"),
        "runId": manifest.get("runId"),
        "stepId": manifest.get("stepId"),
        "attempt": manifest.get("attempt"),
        "executionKey": execution_key(manifest),
        "scopeId": manifest.get("scopeId"),
        "taskId": manifest.get("taskId"),
        "integrationId": manifest.get("integrationId"),
        "releaseId": manifest.get("releaseId"),
        "env": manifest.get("env"),
        "service": manifest.get("service"),
    }


def coverage_key(manifest: Mapping[str, Any]) -> str:
    """计算可复用覆盖键（不含 runId/stepId/attempt/scopeId 与任务/集成/发布单号）。

    不同目的、阶段、基线、候选、完整路径、配置、测试、目标规则、检查定义、档位、风险、
    环境/服务或生产/首次发布保护属性，均产生不同覆盖键，不得同名互抵。
    """
    if not isinstance(manifest, Mapping):
        raise ScopeArgumentError("invalid_manifest", "清单须为对象（dict）")
    ver = manifest.get("schemaVersion")
    if type(ver) is not int or ver != SCHEMA_VERSION:
        raise ScopeArgumentError("unsupported_schema_version", f"仅支持 schemaVersion={SCHEMA_VERSION}")
    require_fields(manifest, ("base", "env", "service"), "清单", "missing_manifest_fields")
    files = manifest.get("files")
    if not isinstance(files, list):
        raise ScopeArgumentError("invalid_files", "files 须为列表")
    checked_files = [validate_exact_path(p) for p in files]
    if checked_files != sorted(set(checked_files)):
        raise ScopeArgumentError("invalid_files", "files 须为无重复且按精确路径排序的列表")

    base = manifest.get("base")
    if base is not None:
        check_full_sha(base, "验证基线 base")
    commit = check_full_sha(manifest.get("commit"), "候选提交 commit")
    base_policy = manifest.get("basePolicy")
    if not isinstance(base_policy, str) or base_policy not in BASE_POLICIES:
        raise ScopeArgumentError("invalid_base_policy", f"basePolicy 须为 {', '.join(BASE_POLICIES)}")
    scope_kind = manifest.get("scopeKind")
    if not isinstance(scope_kind, str) or scope_kind not in SCOPE_KINDS:
        raise ScopeArgumentError("invalid_scope_kind", f"scopeKind 须为 {', '.join(SCOPE_KINDS)}")

    payload = {
        "schemaVersion": SCHEMA_VERSION,
        "project": check_required_str(manifest.get("project"), "project"),
        "phase": check_required_str(manifest.get("phase"), "phase"),
        "purpose": check_required_str(manifest.get("purpose"), "purpose"),
        "base": base,
        "basePolicy": base_policy,
        "scopeKind": scope_kind,
        "emptyDiff": check_bool(manifest.get("emptyDiff"), "emptyDiff"),
        "commit": commit,
        "files": checked_files,
        "risk": check_required_str(manifest.get("risk"), "risk"),
        "profile": check_required_str(manifest.get("profile"), "profile"),
        "configHash": check_required_str(manifest.get("configHash"), "configHash"),
        "testsHash": check_required_str(manifest.get("testsHash"), "testsHash"),
        "targetRulesHash": check_required_str(manifest.get("targetRulesHash"), "targetRulesHash"),
        "checkDefinitionHash": check_required_str(manifest.get("checkDefinitionHash"), "checkDefinitionHash"),
        "env": check_optional_str(manifest.get("env"), "env"),
        "service": check_optional_str(manifest.get("service"), "service"),
        "production": check_bool(manifest.get("production"), "production"),
        "initialRelease": check_bool(manifest.get("initialRelease"), "initialRelease"),
    }
    return f"cov:{sha256_json(payload)}"


def compute_scope_id(manifest: Mapping[str, Any], cov_key: str | None = None) -> str:
    """计算绑定到单次执行（runId/stepId/attempt 与单据绑定）的防篡改 scopeId。"""
    key = cov_key if cov_key is not None else coverage_key(manifest)
    payload = {
        "schemaVersion": SCHEMA_VERSION,
        "project": check_required_str(manifest.get("project"), "project"),
        "runId": check_required_str(manifest.get("runId"), "runId"),
        "stepId": check_required_str(manifest.get("stepId"), "stepId"),
        "attempt": check_attempt(manifest.get("attempt")),
        "taskId": check_optional_str(manifest.get("taskId"), "taskId"),
        "integrationId": check_optional_str(manifest.get("integrationId"), "integrationId"),
        "releaseId": check_optional_str(manifest.get("releaseId"), "releaseId"),
        "coverageKey": key,
    }
    return f"scope:{sha256_json(payload)[:32]}"


def build_scope(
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
    repo_path: Path | str | None = None,
    checkout_dir: Path | str | None = None,
    steps: Sequence[str] | None = None,
    empty_reason: str | None = None,
) -> dict[str, Any]:
    """构建并复核验证范围 v2 清单。纯模块，不执行项目命令、不推测活动分支。"""
    project = check_required_str(project, "project")
    run_id = check_required_str(run_id, "runId")
    step_id = check_required_str(step_id, "stepId")
    attempt = check_attempt(attempt)
    profile = check_required_str(profile, "profile")
    profile_reason = check_required_str(profile_reason, "profileReason")
    config_hash = check_required_str(config_hash, "configHash")
    tests_hash = check_required_str(tests_hash, "testsHash")
    task_id = check_optional_str(task_id, "taskId")
    integration_id = check_optional_str(integration_id, "integrationId")
    release_id = check_optional_str(release_id, "releaseId")
    env = check_optional_str(env, "env")
    service = check_optional_str(service, "service")
    production = check_bool(production, "production")
    initial_release = check_bool(initial_release, "initialRelease")

    if target_rules is not None:
        computed_rules_hash = hash_target_rules(target_rules)
        if target_rules_hash is not None and target_rules_hash != computed_rules_hash:
            raise ScopePolicyError("target_rules_hash_mismatch", "传入的 target_rules_hash 与受信映射计算结果不一致")
        resolved_rules_hash = computed_rules_hash
    elif target_rules_hash is not None:
        resolved_rules_hash = check_required_str(target_rules_hash, "targetRulesHash")
    else:
        raise ScopeArgumentError("missing_target_rules", "须提供受信 target_rules 或 target_rules_hash")

    if check_definition is not None:
        computed_check_hash = hash_check_definition(check_definition)
        if check_definition_hash is not None and check_definition_hash != computed_check_hash:
            raise ScopePolicyError("check_definition_hash_mismatch", "传入的 check_definition_hash 与检查定义不一致")
        resolved_check_hash = computed_check_hash
    elif check_definition_hash is not None:
        resolved_check_hash = check_required_str(check_definition_hash, "checkDefinitionHash")
    else:
        raise ScopeArgumentError("missing_check_definition", "须提供 check_definition 或 check_definition_hash")

    check_full_sha(commit, "候选提交 commit")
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

    if base_policy == "full_tree":
        files = git_full_tree(project, commit, repo_path)
        scope_kind = "full_tree"
        empty_diff = False
    else:
        files = git_changed_files(project, str(base), commit, repo_path)
        empty_diff = len(files) == 0
        scope_kind = "empty_diff" if empty_diff else "diff"

    if checkout_dir is not None:
        verify_checkout_head(checkout_dir, commit)

    if target_rules is not None:
        resolve_targets(files, target_rules, empty_diff=empty_diff, empty_reason=empty_reason)

    manifest: dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "phase": phase,
        "purpose": purpose,
        "project": project,
        "runId": run_id,
        "stepId": step_id,
        "attempt": attempt,
        "base": base,
        "basePolicy": base_policy,
        "scopeKind": scope_kind,
        "emptyDiff": empty_diff,
        "commit": commit,
        "files": files,
        "fileCount": len(files),
        "filesHash": hash_files(files),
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
    }
    if steps is not None:
        if not isinstance(steps, (list, tuple)) or not all(is_nonempty_str(s) for s in steps):
            raise ScopeArgumentError("invalid_steps", "steps 须为非空字符串列表")
        manifest["steps"] = list(steps)

    cov = coverage_key(manifest)
    manifest["coverageKey"] = cov
    manifest["scopeId"] = compute_scope_id(manifest, cov)
    return manifest


def validate_scope(
    manifest: Mapping[str, Any],
    *,
    execution_plan: Mapping[str, Any] | None = None,
    verify_git: bool = True,
    repo_path: Path | str | None = None,
    checkout_dir: Path | str | None = None,
    expected_project: Any = UNSET,
    expected_phase: Any = UNSET,
    expected_purpose: Any = UNSET,
    expected_run_id: Any = UNSET,
    expected_step_id: Any = UNSET,
    expected_attempt: Any = UNSET,
    expected_risk: Any = UNSET,
    expected_profile: Any = UNSET,
    expected_profile_reason: Any = UNSET,
    expected_task_id: Any = UNSET,
    expected_integration_id: Any = UNSET,
    expected_release_id: Any = UNSET,
    expected_env: Any = UNSET,
    expected_service: Any = UNSET,
    expected_base: Any = UNSET,
    expected_base_policy: Any = UNSET,
    expected_commit: Any = UNSET,
    expected_config_hash: Any = UNSET,
    expected_tests_hash: Any = UNSET,
    expected_target_rules_hash: Any = UNSET,
    expected_check_definition_hash: Any = UNSET,
    expected_production: Any = UNSET,
    expected_initial_release: Any = UNSET,
    target_rules: Mapping[str, Any] | None = None,
    seen_scope_ids: Collection[str] | None = None,
    seen_executions: Collection[str] | None = None,
    env_vars: Mapping[str, Any] | None = None,
    expected_manifest_path: Path | str | None = None,
    empty_reason: str | None = None,
    require_execution_permit: bool = False,
) -> dict[str, Any]:
    """只读复核 v2 清单，供预演和对账使用。执行许可只能通过 authorize_execution 获取。"""
    if not isinstance(manifest, Mapping):
        raise ScopeArgumentError("invalid_manifest", "清单须为对象（dict）")
    require_fields(manifest, MANIFEST_REQUIRED_KEYS, "清单", "missing_manifest_fields")
    if any(not isinstance(key, str) for key in manifest):
        raise ScopeArgumentError("invalid_manifest", "清单成员名称须为字符串")
    if "steps" in manifest and (
        not isinstance(manifest["steps"], list) or not all(is_nonempty_str(step) for step in manifest["steps"])
    ):
        raise ScopeArgumentError("invalid_steps", "steps 须为非空字符串列表")
    check_bool(verify_git, "verify_git")
    check_bool(require_execution_permit, "require_execution_permit")

    expected_cov = coverage_key(manifest)
    project = manifest["project"]
    phase = manifest["phase"]
    purpose = manifest["purpose"]
    run_id = check_required_str(manifest.get("runId"), "runId")
    step_id = check_required_str(manifest.get("stepId"), "stepId")
    attempt = check_attempt(manifest.get("attempt"))
    check_required_str(manifest.get("profileReason"), "profileReason")

    task_id = check_optional_str(manifest.get("taskId"), "taskId")
    integration_id = check_optional_str(manifest.get("integrationId"), "integrationId")
    release_id = check_optional_str(manifest.get("releaseId"), "releaseId")
    env = check_optional_str(manifest.get("env"), "env")
    service = check_optional_str(manifest.get("service"), "service")

    validate_phase_bindings(
        phase=phase,
        purpose=purpose,
        task_id=task_id,
        integration_id=integration_id,
        release_id=release_id,
        env=env,
        service=service,
        production=manifest["production"],
        initial_release=manifest["initialRelease"],
        risk=manifest["risk"],
        profile=manifest["profile"],
    )

    base = manifest["base"]
    base_policy = manifest["basePolicy"]
    scope_kind = manifest["scopeKind"]
    empty_diff = manifest["emptyDiff"]
    files = manifest["files"]

    if base is None:
        if phase != "release_prepare" or base_policy != "full_tree" or scope_kind != "full_tree":
            raise ScopePolicyError("missing_base_commit", "无基线清单仅允许 release_prepare 阶段的 full_tree 策略")
        if not manifest["initialRelease"]:
            raise ScopePolicyError("protection_weakened", "无基线 full_tree 清单须标记 initialRelease=True")
        if empty_diff:
            raise ScopeArgumentError("inconsistent_scope_kind", "full_tree 清单的 emptyDiff 须为 False")
    else:
        if base_policy != "diff":
            raise ScopeArgumentError("inconsistent_base_policy", "带基线的清单 basePolicy 须为 diff")
        want_empty = len(files) == 0
        want_kind = "empty_diff" if want_empty else "diff"
        if empty_diff != want_empty or scope_kind != want_kind:
            raise ScopeArgumentError("inconsistent_scope_kind", f"scopeKind={scope_kind!r} / emptyDiff={empty_diff} 与文件数不符")

    file_count = manifest.get("fileCount")
    if type(file_count) is not int or file_count != len(files):
        raise ScopePolicyError("tampered_manifest", "fileCount 须为整数且与 files 长度一致")
    if manifest.get("filesHash") != hash_files(files):
        raise ScopePolicyError("tampered_manifest", "filesHash 与 files 内容不一致")
    if manifest.get("coverageKey") != expected_cov:
        raise ScopePolicyError("tampered_coverage_key", "coverageKey 与清单语义内容不一致")

    expected_sid = compute_scope_id(manifest, expected_cov)
    actual_sid = manifest.get("scopeId")
    if actual_sid != expected_sid:
        raise ScopePolicyError("tampered_scope_id", "scopeId 与执行标识或覆盖键不一致")
    actual_exec_key = execution_key(manifest)

    validated_plan: dict[str, Any] | None = None
    if execution_plan is not None:
        validated_plan = validate_execution_plan(execution_plan, manifest=manifest)
        verify_manifest_against_plan(manifest, validated_plan)

    verify_expected_overrides(
        manifest,
        {
            "project": expected_project,
            "phase": expected_phase,
            "purpose": expected_purpose,
            "runId": expected_run_id,
            "stepId": expected_step_id,
            "attempt": expected_attempt,
            "risk": expected_risk,
            "profile": expected_profile,
            "profileReason": expected_profile_reason,
            "taskId": expected_task_id,
            "integrationId": expected_integration_id,
            "releaseId": expected_release_id,
            "env": expected_env,
            "service": expected_service,
            "base": expected_base,
            "basePolicy": expected_base_policy,
            "commit": expected_commit,
            "configHash": expected_config_hash,
            "testsHash": expected_tests_hash,
            "targetRulesHash": expected_target_rules_hash,
            "checkDefinitionHash": expected_check_definition_hash,
            "production": expected_production,
            "initialRelease": expected_initial_release,
        },
        plan=validated_plan,
    )

    if seen_scope_ids is not None:
        checked_sids = _check_replay_collection(seen_scope_ids, "seen_scope_ids")
        if actual_sid in checked_sids:
            raise ScopePolicyError(
                "replay_denied",
                f"拒绝跨次复用已消耗的 scopeId：{actual_sid}",
                details={
                    "scopeId": actual_sid,
                    "executionKey": actual_exec_key,
                    "runId": diagnostic_value(run_id),
                    "stepId": diagnostic_value(step_id),
                    "attempt": diagnostic_value(attempt),
                },
            )
    if seen_executions is not None:
        checked_execs = _check_replay_collection(seen_executions, "seen_executions")
        if actual_exec_key in checked_execs:
            raise ScopePolicyError(
                "replay_denied",
                f"拒绝重复消费同一执行槽位 {actual_exec_key}（即使重算 scopeId 也不允许）",
                details={
                    "scopeId": actual_sid,
                    "executionKey": actual_exec_key,
                    "runId": diagnostic_value(run_id),
                    "stepId": diagnostic_value(step_id),
                    "attempt": diagnostic_value(attempt),
                },
            )

    delivery = verify_manifest_delivery(
        manifest,
        env_vars=env_vars,
        expected_manifest_path=expected_manifest_path,
        plan=validated_plan,
    )

    if verify_git:
        if base_policy == "full_tree":
            actual_files = git_full_tree(project, manifest["commit"], repo_path)
        else:
            actual_files = git_changed_files(project, str(base), manifest["commit"], repo_path)
        actual_set = set(actual_files)
        declared_set = set(files)
        missing_files = sorted(actual_set - declared_set)
        extra_files = sorted(declared_set - actual_set)
        if missing_files or extra_files:
            reasons: list[str] = []
            if missing_files:
                reasons.append(f"漏报 {len(missing_files)} 个文件")
            if extra_files:
                reasons.append(f"多报 {len(extra_files)} 个文件")
            raise ScopePolicyError(
                "files_mismatch",
                f"清单文件与 Git 实测范围不一致（{'，'.join(reasons)}）",
                missing=[
                    *(f"漏报:{p}" for p in missing_files[:5]),
                    *(f"多报:{diagnostic_text(p)}" for p in extra_files[:5]),
                ],
                details={
                    "missingFiles": missing_files,
                    "extraFiles": [diagnostic_value(p) for p in extra_files],
                },
            )

    if checkout_dir is not None:
        verify_checkout_head(checkout_dir, manifest["commit"])

    resolved_targets: dict[str, Any] | None = None
    if target_rules is not None:
        actual_rules_hash = hash_target_rules(target_rules)
        if actual_rules_hash != manifest["targetRulesHash"]:
            raise ScopePolicyError(
                "target_rules_hash_mismatch",
                "受信目标映射摘要与清单 targetRulesHash 不一致",
                details={"expected": diagnostic_value(manifest["targetRulesHash"]), "actual": actual_rules_hash},
            )
        resolved_targets = resolve_targets(files, target_rules, empty_diff=empty_diff, empty_reason=empty_reason)

    replay_checked = seen_scope_ids is not None and seen_executions is not None
    missing_permit_checks: list[str] = []
    if validated_plan is None:
        missing_permit_checks.append("execution_plan")
    if not verify_git:
        missing_permit_checks.append("verify_git")
    if checkout_dir is None:
        missing_permit_checks.append("checkout_dir")
    if target_rules is None:
        missing_permit_checks.append("target_rules")
    if not (delivery["envVerified"] and delivery["manifestFileVerified"]):
        missing_permit_checks.append("manifest_delivery_env")
    if not delivery["manifestPathBound"]:
        missing_permit_checks.append("trusted_manifest_path")
    missing_permit_checks.append("reserve_execution")

    if require_execution_permit:
        raise ScopePolicyError(
            "incomplete_execution_gate",
            "validate_scope 仅做只读复核，执行许可须由 authorize_execution 发放",
            missing=missing_permit_checks,
        )

    result: dict[str, Any] = {
        "valid": True,
        "executionPermitted": False,
        "missingPermitChecks": missing_permit_checks,
        "scopeId": actual_sid,
        "executionKey": actual_exec_key,
        "coverageKey": expected_cov,
        "execution": execution_identity(manifest),
        "scopeKind": scope_kind,
        "fileCount": len(files),
        "planVerified": validated_plan is not None,
        "envVerified": delivery["envVerified"],
        "manifestFileVerified": delivery["manifestFileVerified"],
        "manifestPathBound": delivery["manifestPathBound"],
        "manifestPath": delivery["manifestPath"],
        "manifestFileSha256": delivery["manifestFileSha256"],
        "replayChecked": replay_checked,
        "executionReserved": False,
        "gitVerified": verify_git,
        "headVerified": checkout_dir is not None,
        "targetsVerified": resolved_targets is not None,
    }
    if validated_plan is not None:
        result["planId"] = validated_plan["planId"]
    if resolved_targets is not None:
        result["targets"] = resolved_targets
    return result


def authorize_execution(
    manifest: Mapping[str, Any],
    *,
    execution_plan: Mapping[str, Any],
    target_rules: Mapping[str, Any],
    checkout_dir: Path | str,
    env_vars: Mapping[str, Any],
    reserve_execution: ExecutionReservation | None = None,
    repo_path: Path | str | None = None,
    expected_manifest_path: Path | str | None = None,
    empty_reason: str | None = None,
) -> dict[str, Any]:
    """完成硬校验后持久占用两个执行键，经确认才发放单次启动许可。"""
    if expected_manifest_path is None and (
        not isinstance(execution_plan, Mapping) or execution_plan.get("manifestPath") is None
    ):
        raise ScopePolicyError(
            "incomplete_execution_gate", "执行前须提供独立受信的清单绝对路径",
            missing=["trusted_manifest_path"],
        )

    gate = validate_scope(
        manifest,
        execution_plan=execution_plan,
        verify_git=True,
        repo_path=repo_path,
        checkout_dir=checkout_dir,
        target_rules=target_rules,
        env_vars=env_vars,
        expected_manifest_path=expected_manifest_path,
        empty_reason=empty_reason,
    )
    missing = list(gate["missingPermitChecks"])
    if callable(reserve_execution):
        missing.remove("reserve_execution")
    if missing:
        raise ScopePolicyError(
            "incomplete_execution_gate", f"执行前硬校验未齐全（缺少：{', '.join(missing)}）", missing=missing,
        )

    identity = {"scopeId": gate["scopeId"], "executionKey": gate["executionKey"]}
    try:
        confirmed = reserve_execution(scope_id=identity["scopeId"], execution_key=identity["executionKey"])
    except Exception as exc:
        raise ScopePolicyError("reservation_failed", "执行占用失败或提交状态未知", details=identity) from exc
    if confirmed is False:
        raise ScopePolicyError("replay_denied", "scopeId 或执行槽位已被占用", details=identity)
    if confirmed is not True:
        raise ScopePolicyError("reservation_unconfirmed", "未获得执行占用的持久提交确认", details=identity)
    gate.update(executionPermitted=True, missingPermitChecks=[], executionReserved=True, replayChecked=True)
    return gate


def reconcile_targets(
    manifest: Mapping[str, Any],
    target_results: Sequence[Mapping[str, Any]],
    *,
    target_rules: Mapping[str, Any] | None = None,
    execution_plan: Mapping[str, Any] | None = None,
    verify_git: bool = False,
    repo_path: Path | str | None = None,
    checkout_dir: Path | str | None = None,
    env_vars: Mapping[str, Any] | None = None,
    expected_manifest_path: Path | str | None = None,
    empty_reason: str | None = None,
) -> dict[str, Any]:
    """按受信映射逐目标对账。任何缺项、失败、跳过、重复、多余、显式身份错配或退出码矛盾均不通过。"""
    if target_rules is None:
        raise ScopeArgumentError(
            "missing_target_rules",
            "逐目标对账必须提供受信目标映射 target_rules",
            next="传入与清单 targetRulesHash 一致的受信目标映射",
        )
    validate_target_rules(target_rules)
    validated = validate_scope(
        manifest,
        execution_plan=execution_plan,
        verify_git=verify_git,
        repo_path=repo_path,
        checkout_dir=checkout_dir,
        target_rules=target_rules,
        env_vars=env_vars,
        expected_manifest_path=expected_manifest_path,
        empty_reason=empty_reason,
    )
    resolved_targets = validated.get("targets")
    if not isinstance(resolved_targets, Mapping):
        raise ScopeArgumentError("missing_target_rules", "未能基于受信目标映射解析目标列表")
    return reconcile_target_results(manifest, resolved_targets, validated["execution"], target_results)


def manifest_env(manifest: Mapping[str, Any], manifest_path: Path | str) -> dict[str, str]:
    """生成沿用 v1 命名约定的只读环境变量字典（首次发布无基线时 AP_BASE_COMMIT 为空串）。"""
    validate_scope(manifest, verify_git=False)
    checked_path = check_manifest_path(manifest_path, "manifest_path")
    return {
        ENV_BASE_COMMIT: manifest["base"] or "",
        ENV_COMMIT: manifest["commit"],
        ENV_CHANGE_MANIFEST: checked_path,
    }


def provide_manifest(manifest: Mapping[str, Any], out: Path) -> dict[str, str]:
    """将已通过结构校验的 v2 清单写入独立只读文件（0o400），返回标准环境变量。"""
    validate_scope(manifest, verify_git=False)
    expected_dict = dict(manifest)
    try:
        payload = canonical_json(expected_dict).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ScopeArgumentError(
            "invalid_manifest", f"清单须可序列化为标准 UTF-8 JSON：{diagnostic_text(str(exc))}"
        ) from exc
    try:
        decoded = decode_manifest_json(payload)
    except ScopePolicyError as exc:
        raise ScopeArgumentError(
            "invalid_manifest",
            f"清单超出交付文件严格 JSON 解码支持范围：{exc.message}",
        ) from exc
    if not strict_equal(decoded, expected_dict):
        raise ScopeArgumentError(
            "invalid_manifest",
            "清单序列化并严格解码后与原对象类型或内容不一致，无法保证交付复核一致",
        )
    out_dir = Path(out)
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=out_dir, prefix="changes-v2-", suffix=".json", delete=False) as stream:
        stream.write(payload)
        stream.flush()
        os.fchmod(stream.fileno(), 0o400)
        path = str(Path(stream.name).resolve())
    return manifest_env(manifest, path)


def summarize_manifest(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """返回适合回执展示的脱敏摘要，不直接暴露完整文件列表。"""
    return {
        "schemaVersion": manifest["schemaVersion"],
        "phase": manifest["phase"],
        "purpose": manifest["purpose"],
        "scopeId": manifest["scopeId"],
        "executionKey": execution_key(manifest),
        "coverageKey": manifest["coverageKey"],
        "base": manifest["base"],
        "candidate": manifest["commit"],
        "scopeKind": manifest["scopeKind"],
        "fileCount": manifest["fileCount"],
        "profile": redact(manifest["profile"]),
        "profileReason": redact(manifest["profileReason"]),
    }
