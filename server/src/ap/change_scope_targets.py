"""验证范围 v2 的受信目标映射、精确路径匹配与逐目标对账。

纯模块：仅基于受信映射规则和已验证的范围清单做确定性计算与对账，不执行任何项目命令。
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from functools import lru_cache
from typing import Any

from .change_scope_diagnostics import (
    diagnostic_text,
    diagnostic_type,
    diagnostic_value,
    has_invalid_utf8,
    safe_diagnostic_repr,
)
from .config import Refused

TARGET_RESULT_STATUSES = frozenset({"passed", "failed", "skipped", "error", "timeout"})
RECONCILE_REQUIRED_FIELDS = ("target", "status", "scopeId", "coverageKey")
RECONCILE_OPTIONAL_IDENTITY_FIELDS = (
    "project",
    "phase",
    "purpose",
    "runId",
    "stepId",
    "attempt",
    "executionKey",
    "taskId",
    "integrationId",
    "releaseId",
    "env",
    "service",
    "base",
    "basePolicy",
    "scopeKind",
    "commit",
    "risk",
    "profile",
    "production",
    "initialRelease",
    "configHash",
    "testsHash",
    "targetRulesHash",
    "checkDefinitionHash",
)
RECONCILE_OPTIONAL_DIAGNOSTIC_FIELDS = ("exitCode", "summary")
_RULE_KEYS = frozenset({"pattern", "targets", "emptyReason"})


class ScopeError(Refused):
    """验证范围契约或策略拒绝异常，兼容平台统一的 Refused 处理。"""

    def __init__(
        self,
        code: str,
        message: str,
        missing: list[str] | None = None,
        next: str | None = None,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(message, missing=missing, next=next)
        self.code = code
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": False, "code": self.code, "message": self.message}
        if self.missing:
            out["missing"] = list(self.missing)
        if self.next:
            out["next"] = self.next
        if self.details:
            out["details"] = self.details
        return out


class ScopeArgumentError(ScopeError):
    """参数、格式、必填项或契约结构错误。"""


class ScopePolicyError(ScopeError):
    """安全策略、受信边界、权限或防篡改阻断。"""


def canonical_json(obj: Any) -> str:
    """确定性 JSON 序列化，保留 UTF-8 字符原文（含中文、空白与换行）。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def sha256_json(obj: Any) -> str:
    try:
        return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()
    except UnicodeEncodeError as exc:
        raise ScopeArgumentError("invalid_utf8", "摘要输入须为有效的 UTF-8 文本") from exc


def check_json_integer(value: int, field: str, code: str) -> int:
    """检查已通过类型校验的整数，保留原值用于规范摘要。"""
    try:
        canonical_json(value)
    except ValueError as exc:
        raise ScopeArgumentError(
            code,
            f"{field} 超出当前解释器的 JSON 整数十进制表示范围",
            details={"field": field, "reason": "integer_not_json_serializable", "actual": diagnostic_value(value)},
        ) from exc
    return value


def is_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def strict_equal(left: Any, right: Any) -> bool:
    """严格值和类型相等（迭代实现，区分 True/1、False/0、None 与字符串，防止深层栈溢出与循环引用死循环）。"""
    stack: list[tuple[bool, Any, Any]] = [(False, left, right)]
    left_ancestors: set[int] = set()
    right_ancestors: set[int] = set()
    while stack:
        is_exit, cur_l, cur_r = stack.pop()
        if is_exit:
            left_ancestors.remove(cur_l)
            right_ancestors.remove(cur_r)
            continue
        if type(cur_l) is not type(cur_r):
            return False
        if isinstance(cur_l, (list, tuple)):
            if len(cur_l) != len(cur_r):
                return False
            lid, rid = id(cur_l), id(cur_r)
            if lid in left_ancestors or rid in right_ancestors:
                return False
            if not cur_l:
                continue
            left_ancestors.add(lid)
            right_ancestors.add(rid)
            stack.append((True, lid, rid))
            for idx in range(len(cur_l) - 1, -1, -1):
                stack.append((False, cur_l[idx], cur_r[idx]))
        elif isinstance(cur_l, dict):
            if len(cur_l) != len(cur_r) or cur_l.keys() != cur_r.keys():
                return False
            if not all(type(k) is str for k in cur_l) or not all(type(k) is str for k in cur_r):
                if {(type(k), k) for k in cur_l} != {(type(k), k) for k in cur_r}:
                    return False
            lid, rid = id(cur_l), id(cur_r)
            if lid in left_ancestors or rid in right_ancestors:
                return False
            if not cur_l:
                continue
            left_ancestors.add(lid)
            right_ancestors.add(rid)
            stack.append((True, lid, rid))
            for key in cur_l:
                stack.append((False, cur_l[key], cur_r[key]))
        else:
            if not bool(cur_l == cur_r):
                return False
    return True


def execution_key(obj: Mapping[str, Any]) -> str:
    """计算单次执行槽位键（project/runId/stepId/attempt），防同次执行重算 scopeId 后重复消费。"""
    if not isinstance(obj, Mapping):
        raise ScopeArgumentError("invalid_manifest", "计算 executionKey 须传入映射对象")
    project = obj.get("project")
    run_id = obj.get("runId")
    step_id = obj.get("stepId")
    attempt = obj.get("attempt")
    if not is_nonempty_str(project):
        raise ScopeArgumentError("missing_field", "project 须为首尾无空白的非空字符串")
    if not is_nonempty_str(run_id):
        raise ScopeArgumentError("missing_field", "runId 须为首尾无空白的非空字符串")
    if not is_nonempty_str(step_id):
        raise ScopeArgumentError("missing_field", "stepId 须为首尾无空白的非空字符串")
    if type(attempt) is not int or attempt < 1:
        raise ScopeArgumentError("invalid_attempt", "attempt 须为大于等于 1 的正整数")
    check_json_integer(attempt, "attempt", "invalid_attempt")
    payload = {
        "schemaVersion": 2,
        "project": project,
        "runId": run_id,
        "stepId": step_id,
        "attempt": attempt,
    }
    return f"exec:{sha256_json(payload)[:32]}"


def validate_exact_path(path: Any, label: str = "文件路径") -> str:
    """校验 Git 相对路径，严格保留首尾空白、中文与换行，不执行 strip。"""
    if not isinstance(path, str) or not path:
        raise ScopeArgumentError("invalid_path", f"{label}须为非空字符串")
    if "\0" in path:
        raise ScopeArgumentError("invalid_path", f"{label}不能包含 NUL 字符")
    if path.startswith("/"):
        raise ScopeArgumentError("invalid_path", f"{label}须为相对路径，不能以 / 开头")
    if ".." in path.split("/"):
        raise ScopeArgumentError("invalid_path", f"{label}不能包含父级目录跳转（..）")
    return path


def _compile_segment(seg: str) -> str:
    """把单个路径段的 glob 语法编译为正则，允许匹配空白、中文和换行。"""
    out: list[str] = []
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if ch == "*":
            out.append(r"[^/]*")
            i += 1
        elif ch == "?":
            out.append(r"[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and seg[j] in ("!", "^"):
                j += 1
            if j < n and seg[j] == "]":
                j += 1
            while j < n and seg[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape(ch))
                i += 1
            else:
                body = seg[i + 1 : j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                body = body.replace("\\", r"\\")
                out.append(f"[{body}]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    return "".join(out)


@lru_cache(maxsize=512)
def _compile_glob(pattern: str) -> tuple[re.Pattern[str], bool]:
    """按 POSIX 路径段编译 glob（支持 ** 跨层匹配，re.DOTALL 保真含换行路径）。"""
    parts = pattern.removeprefix("./").split("/")
    tokens: list[str] = []
    needs_slash = False
    for idx, part in enumerate(parts):
        if part == "**":
            if idx == len(parts) - 1:
                if tokens:
                    tokens.append(r"(?:/.*)?" if needs_slash else r".*")
                else:
                    tokens.append(r".*")
            else:
                if tokens:
                    tokens.append(r"(?:/.*)?/" if needs_slash else r"(?:.*/)?")
                else:
                    tokens.append(r"(?:.*/)?")
            needs_slash = False
        else:
            if needs_slash:
                tokens.append("/")
            tokens.append(_compile_segment(part))
            needs_slash = True
    return re.compile(r"\A" + "".join(tokens) + r"\Z", re.DOTALL), len(parts) == 1


def exact_path_matches(path: str, pattern: str) -> bool:
    """保真匹配路径与 glob 模式：不对 path 做 strip，保留前导/尾随空白与换行。"""
    if not path or not pattern or pattern == "./":
        return False
    path_re, match_basename = _compile_glob(pattern)
    return bool(path_re.match(path) or (match_basename and path_re.match(path.rsplit("/", 1)[-1])))


def validate_target_rules(mapping: Any) -> dict[str, Any]:
    """校验受信目标映射结构并返回规范化副本。非受信或结构异常一律拒绝。"""
    if not isinstance(mapping, Mapping):
        raise ScopeArgumentError("invalid_target_rules", "目标映射须为对象（dict）")
    if mapping.get("trusted") is not True:
        raise ScopePolicyError(
            "untrusted_mapping",
            "拒绝未标记为受信的目标映射（trusted 须为 True）",
            next="由平台受信配置加载并签署目标映射后再传入",
        )
    source = mapping.get("source")
    if not is_nonempty_str(source):
        raise ScopePolicyError(
            "untrusted_mapping",
            "受信目标映射缺少有效的来源声明（source）",
            next="在受信映射中提供非空 source 标识",
        )
    rules = mapping.get("rules")
    if not isinstance(rules, list) or not rules:
        raise ScopeArgumentError("invalid_target_rules", "受信目标映射的 rules 须为非空列表")

    known_raw = mapping.get("knownTargets")
    known_targets: list[str] | None = None
    if known_raw is not None:
        if not isinstance(known_raw, list) or not all(is_nonempty_str(x) for x in known_raw):
            raise ScopeArgumentError("invalid_target_rules", "knownTargets 须为非空字符串列表")
        known_targets = sorted(set(known_raw))
    known_set = set(known_targets) if known_targets is not None else None

    norm_rules: list[dict[str, Any]] = []
    for idx, rule in enumerate(rules):
        if not isinstance(rule, Mapping):
            raise ScopeArgumentError("invalid_target_rules", f"第 {idx + 1} 条目标规则须为对象")
        unknown_keys = set(rule.keys()) - _RULE_KEYS
        if unknown_keys:
            unknown_desc = ", ".join(sorted(
                diagnostic_text(k) if type(k) is str else safe_diagnostic_repr(k) for k in unknown_keys
            ))
            raise ScopeArgumentError(
                "invalid_target_rules",
                f"第 {idx + 1} 条目标规则包含未定义字段：{unknown_desc}",
            )
        pattern = rule.get("pattern")
        if not isinstance(pattern, str) or not pattern or "\0" in pattern:
            raise ScopeArgumentError("invalid_target_rules", f"第 {idx + 1} 条目标规则的 pattern 无效")
        try:
            _compile_glob(pattern)
        except (re.error, OverflowError) as exc:
            raise ScopeArgumentError(
                "invalid_target_rules",
                f"第 {idx + 1} 条目标规则的 pattern 无法编译：{safe_diagnostic_repr(pattern)}",
                details={
                    "ruleIndex": idx,
                    "pattern": diagnostic_value(pattern),
                    "patternError": diagnostic_value(str(exc)),
                },
            ) from exc
        targets = rule.get("targets")
        if not isinstance(targets, list) or not all(is_nonempty_str(t) for t in targets):
            raise ScopeArgumentError("invalid_target_rules", f"第 {idx + 1} 条目标规则的 targets 须为非空字符串列表")
        dedup_targets = sorted(set(targets))
        if known_set is not None:
            bad = [t for t in dedup_targets if t not in known_set]
            if bad:
                raise ScopePolicyError(
                    "unknown_target",
                    f"第 {idx + 1} 条目标规则引用了未登记目标：{', '.join(map(diagnostic_text, bad))}",
                    details={"unknownTargets": [diagnostic_value(t) for t in bad], "ruleIndex": idx},
                )
        empty_reason = rule.get("emptyReason")
        if not dedup_targets:
            if not is_nonempty_str(empty_reason):
                raise ScopeArgumentError(
                    "missing_empty_target_reason",
                    f"第 {idx + 1} 条空目标规则（pattern={safe_diagnostic_repr(pattern)}）缺少 emptyReason 依据",
                    next="为空目标规则填写明确的 emptyReason",
                )
        elif empty_reason is not None and not is_nonempty_str(empty_reason):
            raise ScopeArgumentError("invalid_target_rules", f"第 {idx + 1} 条目标规则的 emptyReason 须为非空字符串")
        entry: dict[str, Any] = {"pattern": pattern, "targets": dedup_targets}
        if empty_reason is not None:
            entry["emptyReason"] = empty_reason
        norm_rules.append(entry)

    empty_diff_reason = mapping.get("emptyDiffReason")
    if empty_diff_reason is not None and not is_nonempty_str(empty_diff_reason):
        raise ScopeArgumentError("invalid_target_rules", "emptyDiffReason 须为非空字符串")

    version = mapping.get("version", 1)
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ScopeArgumentError("invalid_target_rules", "目标映射 version 须为正整数")
    check_json_integer(version, "target_rules.version", "invalid_target_rules")

    normalized: dict[str, Any] = {
        "version": version,
        "trusted": True,
        "source": source,
        "rules": norm_rules,
    }
    if known_targets is not None:
        normalized["knownTargets"] = known_targets
    if empty_diff_reason is not None:
        normalized["emptyDiffReason"] = empty_diff_reason
    return normalized


def hash_target_rules(mapping: Mapping[str, Any]) -> str:
    """计算受信目标映射的确定性 SHA-256 摘要，规则任何改动都会产生不同标识。"""
    normalized = validate_target_rules(mapping)
    return sha256_json(normalized)


def resolve_targets(
    files: Sequence[str],
    target_rules: Mapping[str, Any],
    *,
    empty_diff: bool = False,
    empty_reason: str | None = None,
) -> dict[str, Any]:
    """按受信映射解析变更文件对应的业务目标。未知路径阻断，空目标必须有依据。"""
    norm = validate_target_rules(target_rules)
    rules_hash = sha256_json(norm)
    if not isinstance(files, (list, tuple, set, frozenset)):
        raise ScopeArgumentError("invalid_files", "files 须为路径序列")
    checked_files = sorted({validate_exact_path(f) for f in files})
    if len(checked_files) != len(files):
        raise ScopeArgumentError("duplicate_files", "files 包含重复路径")

    if isinstance(empty_reason, str) and has_invalid_utf8(empty_reason):
        raise ScopeArgumentError(
            "invalid_utf8",
            "empty_reason 须为有效的 UTF-8 文本",
            details={"field": "empty_reason", "actual": diagnostic_value(empty_reason)},
        )

    if not checked_files:
        reason = empty_reason if is_nonempty_str(empty_reason) else norm.get("emptyDiffReason")
        if empty_reason is not None and not is_nonempty_str(empty_reason):
            raise ScopeArgumentError("missing_empty_target_reason", "empty_reason 须为非空字符串")
        if not reason:
            raise ScopeArgumentError(
                "missing_empty_target_reason",
                "空文件集合对应零业务目标，但缺少空目标依据",
                next="在受信映射中声明 emptyDiffReason 或显式传入 empty_reason",
            )
        return {
            "targets": [],
            "targetCount": 0,
            "emptyTargets": True,
            "emptyTargetReason": reason,
            "matchedByTarget": {},
            "matchedByFile": {},
            "targetRulesHash": rules_hash,
            "emptyDiff": bool(empty_diff),
        }

    unmatched: list[str] = []
    matched_by_file: dict[str, list[str]] = {}
    matched_by_target: dict[str, list[str]] = {}
    empty_reasons: list[str] = []

    for path in checked_files:
        hit_rules = [r for r in norm["rules"] if exact_path_matches(path, r["pattern"])]
        if not hit_rules:
            unmatched.append(path)
            continue
        file_targets: set[str] = set()
        for r in hit_rules:
            if r["targets"]:
                file_targets.update(r["targets"])
            elif r.get("emptyReason") and r["emptyReason"] not in empty_reasons:
                empty_reasons.append(r["emptyReason"])
        sorted_ft = sorted(file_targets)
        matched_by_file[path] = sorted_ft
        for t in sorted_ft:
            matched_by_target.setdefault(t, []).append(path)

    if unmatched:
        raise ScopePolicyError(
            "unknown_target_path",
            f"存在未命中受信目标映射的路径（共 {len(unmatched)} 个），已阻断执行",
            missing=[diagnostic_text(path) for path in unmatched[:10]],
            next="在受信目标映射中补充路径规则后再试",
            details={"unmatchedFiles": [diagnostic_value(path) for path in unmatched]},
        )

    targets = sorted(matched_by_target.keys())
    for t in targets:
        matched_by_target[t].sort()

    final_empty_reason: str | None = None
    if not targets:
        final_empty_reason = "；".join(empty_reasons) if empty_reasons else (
            empty_reason if is_nonempty_str(empty_reason) else None
        )
        if not final_empty_reason:
            raise ScopeArgumentError(
                "missing_empty_target_reason",
                "本次变更解析出零业务目标，但缺少空目标依据",
                next="在命中的零目标规则中补充 emptyReason",
            )

    return {
        "targets": targets,
        "targetCount": len(targets),
        "emptyTargets": len(targets) == 0,
        "emptyTargetReason": final_empty_reason,
        "matchedByTarget": matched_by_target,
        "matchedByFile": matched_by_file,
        "targetRulesHash": rules_hash,
        "emptyDiff": bool(empty_diff),
    }


def _check_result_exit_code(raw: Mapping[str, Any], status: str) -> tuple[bool, Any, bool, str | None]:
    """核对结果项的可选 exitCode：缺省允许；提供时须为非布尔整数，且 passed 仅允许 0。"""
    if "exitCode" not in raw:
        return False, None, True, None
    ec = raw["exitCode"]
    reason = None
    if isinstance(ec, bool) or not isinstance(ec, int):
        reason = f"非法退出码 exitCode={safe_diagnostic_repr(ec)}（须为非布尔整数）"
    elif status == "passed" and not int.__eq__(ec, 0):
        reason = f"状态 passed 与非零退出码 exitCode={safe_diagnostic_repr(ec)} 矛盾"
    return True, diagnostic_value(ec), reason is None, reason


def reconcile_target_results(
    manifest: Mapping[str, Any],
    resolved: Mapping[str, Any],
    execution: Mapping[str, Any],
    target_results: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """对已验证范围和已解析目标执行逐目标对账。

    必填字段：target、status、scopeId、coverageKey。
    允许缺省、但一旦显式出现即严格核对（含 None 空值与严格类型）的身份字段见 RECONCILE_OPTIONAL_IDENTITY_FIELDS。
    exitCode 允许缺省；提供时须为非布尔整数，且 status=='passed' 与非零或非法退出码不能算成功。
    """
    expected_targets: list[str] = list(resolved["targets"])
    expected_set = set(expected_targets)

    if not isinstance(target_results, (list, tuple)):
        raise ScopeArgumentError("invalid_target_results", "target_results 须为结果列表")

    manifest_exec_key = execution_key(manifest)
    seen: dict[str, list[dict[str, Any]]] = {}
    identity_mismatches: list[dict[str, Any]] = []
    exit_code_errors: list[dict[str, Any]] = []
    identity_affected: set[str] = set()
    exit_code_affected: set[str] = set()
    unexpected_targets: list[str] = []

    for idx, raw in enumerate(target_results):
        if not isinstance(raw, Mapping):
            raise ScopeArgumentError("invalid_target_results", f"第 {idx + 1} 条目标结果须为对象")
        name = raw.get("target")
        target = str.__str__(name) if isinstance(name, str) else None
        if not is_nonempty_str(target):
            raise ScopeArgumentError("missing_field", f"target_results[{idx}].target 须为首尾无空白的非空字符串")
        diagnostic_target = diagnostic_value(target)
        if "status" not in raw:
            raise ScopeArgumentError(
                "invalid_target_status",
                f"目标 {diagnostic_text(target)} 缺少状态字段 status，须为 {', '.join(sorted(TARGET_RESULT_STATUSES))}",
                details={"target": diagnostic_target, "index": idx, "statusPresent": False},
            )
        status = raw["status"]
        if type(status) is not str:
            preview = safe_diagnostic_repr(status)
            raise ScopeArgumentError(
                "invalid_target_status",
                (
                    f"目标 {diagnostic_text(target)} 的状态类型 {diagnostic_type(status)} 无效（值：{preview}），"
                    f"须为 {', '.join(sorted(TARGET_RESULT_STATUSES))}"
                ),
                details={
                    "target": diagnostic_target,
                    "index": idx,
                    "actualType": diagnostic_type(status),
                    "actualPreview": preview,
                    "actualValue": diagnostic_value(status),
                },
            )
        if status not in TARGET_RESULT_STATUSES:
            preview = safe_diagnostic_repr(status)
            raise ScopeArgumentError(
                "invalid_target_status",
                f"目标 {diagnostic_text(target)} 的状态 {preview} 无效，须为 {', '.join(sorted(TARGET_RESULT_STATUSES))}",
                details={
                    "target": diagnostic_target,
                    "index": idx,
                    "actualStatus": preview,
                    "actualValue": diagnostic_value(status),
                },
            )

        field_diffs: dict[str, dict[str, Any]] = {}
        diff_descriptions: list[str] = []
        for field in ("scopeId", "coverageKey", *RECONCILE_OPTIONAL_IDENTITY_FIELDS):
            present = field in raw
            if not present and field not in ("scopeId", "coverageKey"):
                continue
            expected = manifest_exec_key if field == "executionKey" else manifest[field]
            actual = raw[field] if present else "<missing>"
            if present and strict_equal(actual, expected):
                continue
            field_diffs[field] = {"expected": diagnostic_value(expected), "actual": diagnostic_value(actual)}
            diff_descriptions.append(f"{field}（期望 {safe_diagnostic_repr(expected)}，实际 {safe_diagnostic_repr(actual)}）")
        bad_fields = list(field_diffs)
        if field_diffs:
            identity_affected.add(target)
            identity_mismatches.append(
                {"target": diagnostic_target, "index": idx, "mismatchedFields": bad_fields, "fieldDiffs": field_diffs}
            )

        has_exit_code, diagnostic_exit_code, exit_code_valid, exit_code_reason = _check_result_exit_code(raw, status)
        if not exit_code_valid:
            exit_code_affected.add(target)
            exit_code_errors.append(
                {
                    "target": diagnostic_target,
                    "index": idx,
                    "status": status,
                    "exitCode": diagnostic_exit_code,
                    "reason": exit_code_reason,
                }
            )

        entry: dict[str, Any] = {
            "status": status,
            "identityMatched": not bad_fields,
            "mismatchedFields": bad_fields,
            "identityReason": "执行身份错配：" + "、".join(diff_descriptions) if diff_descriptions else None,
            "exitCodeValid": exit_code_valid,
            "exitCodeReason": exit_code_reason,
        }
        summary = raw.get("summary")
        if isinstance(summary, str):
            entry["summary"] = diagnostic_value(str.__str__(summary))
        if has_exit_code:
            entry["exitCode"] = diagnostic_exit_code
        seen.setdefault(target, []).append(entry)
        if target not in expected_set and target not in unexpected_targets:
            unexpected_targets.append(target)

    unexpected_targets.sort()
    duplicate_targets = sorted(t for t, rows in seen.items() if len(rows) > 1)
    duplicate_set = set(duplicate_targets)

    passed_targets: list[str] = []
    failed_targets: list[str] = []
    skipped_targets: list[str] = []
    missing_targets: list[str] = []
    per_target: list[dict[str, Any]] = []

    for target in expected_targets:
        rows = seen.get(target, [])
        if not rows:
            missing_targets.append(target)
            per_target.append(
                {
                    "target": diagnostic_value(target),
                    "status": "missing",
                    "ok": False,
                    "duplicate": False,
                    "identityMatched": False,
                    "mismatchedFields": [],
                    "exitCodeValid": True,
                    "failureReasons": ["缺失该目标的执行结果"],
                    "files": resolved["matchedByTarget"].get(target, []),
                }
            )
            continue
        row = rows[0]
        is_dup = target in duplicate_set
        all_identity_matched = all(r["identityMatched"] for r in rows)
        all_exit_code_valid = all(r["exitCodeValid"] for r in rows)
        combined_mismatched = sorted({f for r in rows for f in r["mismatchedFields"]})

        target_reasons: list[str] = []
        if is_dup:
            target_reasons.append(f"重复上报目标结果（共 {len(rows)} 条）")
        for r in rows:
            if r["identityReason"]:
                target_reasons.append(r["identityReason"])
            if r["exitCodeReason"]:
                target_reasons.append(r["exitCodeReason"])
        if row["status"] == "skipped":
            target_reasons.append("目标执行状态为 skipped（跳过不计通过）")
        elif row["status"] != "passed":
            target_reasons.append(f"目标执行状态为 {row['status']}")

        ok_row = (not is_dup) and all_identity_matched and all_exit_code_valid and row["status"] == "passed"
        if ok_row:
            passed_targets.append(target)
        elif row["status"] == "skipped":
            skipped_targets.append(target)
        else:
            failed_targets.append(target)

        item: dict[str, Any] = {
            "target": diagnostic_value(target),
            "status": row["status"],
            "ok": ok_row,
            "duplicate": is_dup,
            "identityMatched": all_identity_matched,
            "mismatchedFields": combined_mismatched,
            "exitCodeValid": all_exit_code_valid,
            "failureReasons": target_reasons,
            "files": resolved["matchedByTarget"].get(target, []),
        }
        if "summary" in row:
            item["summary"] = row["summary"]
        if "exitCode" in row:
            item["exitCode"] = row["exitCode"]
        per_target.append(item)

    reasons: list[str] = []
    if missing_targets:
        reasons.append(f"缺失目标结果（{len(missing_targets)}）：{', '.join(map(diagnostic_text, missing_targets))}")
    if failed_targets:
        reasons.append(f"失败目标（{len(failed_targets)}）：{', '.join(map(diagnostic_text, failed_targets))}")
    if skipped_targets:
        reasons.append(f"跳过目标不计通过（{len(skipped_targets)}）：{', '.join(map(diagnostic_text, skipped_targets))}")
    if unexpected_targets:
        names = ", ".join(map(diagnostic_text, unexpected_targets))
        reasons.append(f"未在预期范围内的多余目标（{len(unexpected_targets)}）：{names}")
    if duplicate_targets:
        reasons.append(f"重复上报的目标（{len(duplicate_targets)}）：{', '.join(map(diagnostic_text, duplicate_targets))}")
    if identity_mismatches:
        affected = [diagnostic_text(t) for t in sorted(identity_affected)]
        reasons.append(f"目标结果身份错配（{len(identity_mismatches)} 条）：{', '.join(affected)}")
    if exit_code_errors:
        affected_ec = [diagnostic_text(t) for t in sorted(exit_code_affected)]
        reasons.append(f"目标结果退出码矛盾或非法（{len(exit_code_errors)} 条）：{', '.join(affected_ec)}")

    ok = not reasons and (bool(expected_targets) or bool(resolved["emptyTargetReason"]))
    return {
        "ok": ok,
        "status": "passed" if ok else "failed",
        "execution": {field: diagnostic_value(value) for field, value in execution.items()},
        "coverageKey": manifest["coverageKey"],
        "scopeKind": manifest["scopeKind"],
        "expectedTargets": [diagnostic_value(t) for t in expected_targets],
        "expectedCount": len(expected_targets),
        "passedTargets": [diagnostic_value(t) for t in passed_targets],
        "failedTargets": [diagnostic_value(t) for t in failed_targets],
        "skippedTargets": [diagnostic_value(t) for t in skipped_targets],
        "missingTargets": [diagnostic_value(t) for t in missing_targets],
        "unexpectedTargets": [diagnostic_value(t) for t in unexpected_targets],
        "duplicateTargets": [diagnostic_value(t) for t in duplicate_targets],
        "identityMismatches": identity_mismatches,
        "exitCodeErrors": exit_code_errors,
        "emptyTargets": resolved["emptyTargets"],
        "emptyTargetReason": diagnostic_value(resolved["emptyTargetReason"]),
        "perTarget": per_target,
        "reasons": reasons,
    }
