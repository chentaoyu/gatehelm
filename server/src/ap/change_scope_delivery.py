"""验证范围 v2 的 AP_CHANGE_MANIFEST 交付文件与环境变量绑定校验。

纯只读校验模块：不执行项目命令、不写仓库文件、拒绝符号链接与损坏文件。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .change_scope_diagnostics import diagnostic_text, diagnostic_value, safe_diagnostic_repr
from .change_scope_plan import (
    ENV_BASE_COMMIT,
    ENV_CHANGE_MANIFEST,
    ENV_COMMIT,
    check_manifest_path,
)
from .change_scope_targets import (
    ScopeArgumentError,
    ScopePolicyError,
    strict_equal,
)


def _read_regular_manifest_bytes(path: str) -> bytes:
    """拒绝符号链接、缺失、非常规文件或不可读文件，只读加载清单字节。"""
    path_text = diagnostic_text(path)
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            raise ScopePolicyError(
                "manifest_file_invalid", f"AP_CHANGE_MANIFEST 须指向非符号链接的常规文件：{path_text}",
                details={"manifestPath": diagnostic_value(path)},
            )
        with os.fdopen(os.open(path, flags), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ScopePolicyError(
                    "manifest_file_invalid", f"AP_CHANGE_MANIFEST 打开的文件不是常规文件：{path_text}",
                    details={"manifestPath": diagnostic_value(path)},
                )
            return stream.read()
    except FileNotFoundError as exc:
        raise ScopePolicyError(
            "manifest_file_missing", f"AP_CHANGE_MANIFEST 指向的清单文件不存在：{path_text}",
            details={"manifestPath": diagnostic_value(path)},
        ) from exc
    except (OSError, UnicodeError) as exc:
        raise ScopePolicyError(
            "manifest_file_unreadable",
            f"无法读取清单交付文件 {path_text}：{diagnostic_text(str(exc))}",
            details={"manifestPath": diagnostic_value(path)},
        ) from exc


def _unique_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for name, value in pairs:
        if name in obj:
            raise ValueError(f"重复 JSON 成员：{safe_diagnostic_repr(name)}")
        obj[name] = value
    return obj


def _reject_constant(raw: str) -> Any:
    raise ValueError(f"非标准 JSON 数值：{raw}")


def _finite_float(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"JSON 数值超出有限范围：{diagnostic_text(raw)}")
    return value


def decode_manifest_json(raw_bytes: bytes, *, manifest_path: str | None = None) -> dict[str, Any]:
    """严格解码交付清单 UTF-8 JSON：拒绝重复成员、非有限数值、超深嵌套与非对象顶层。"""
    details = {"manifestPath": diagnostic_value(manifest_path)} if manifest_path is not None else {}
    try:
        parsed = json.loads(
            raw_bytes.decode("utf-8"),
            object_pairs_hook=_unique_members,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
        )
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ScopePolicyError(
            "manifest_file_corrupt",
            f"清单交付文件损坏或不是合法 UTF-8 JSON：{diagnostic_text(str(exc))}",
            details=details,
        ) from exc
    if not isinstance(parsed, dict):
        raise ScopePolicyError(
            "manifest_file_corrupt",
            "清单交付文件顶层须为 JSON 对象",
            details={**details, "actualType": type(parsed).__name__},
        )
    return parsed


def verify_manifest_delivery(
    manifest: Mapping[str, Any],
    *,
    env_vars: Mapping[str, Any] | None = None,
    expected_manifest_path: Path | str | None = None,
    plan: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """将环境变量与 AP_CHANGE_MANIFEST 实际交付文件绑定至本次复核清单和受信计划。"""
    plan_path = plan.get("manifestPath") if plan is not None else None
    expected_path = plan_path
    if expected_manifest_path is not None:
        expected_path = check_manifest_path(expected_manifest_path, "expected_manifest_path")
        if plan_path is not None and expected_path != plan_path:
            raise ScopeArgumentError(
                "conflicting_expectations",
                "expected_manifest_path 与 execution_plan.manifestPath 不一致",
                details={
                    "expectedManifestPath": diagnostic_value(expected_path),
                    "planManifestPath": diagnostic_value(plan_path),
                },
            )

    env_verified = False
    target_path = expected_path

    if env_vars is not None:
        if not isinstance(env_vars, Mapping):
            raise ScopeArgumentError("invalid_env", "env_vars 须为环境变量映射对象")
        want_base_env = manifest["base"] or ""
        actual_base_env = env_vars.get(ENV_BASE_COMMIT)
        if not isinstance(actual_base_env, str) or actual_base_env != want_base_env:
            raise ScopePolicyError(
                "env_mismatch",
                f"环境变量 {ENV_BASE_COMMIT} 与清单 base 不一致",
                details={"field": ENV_BASE_COMMIT, "expected": want_base_env, "actual": diagnostic_value(actual_base_env)},
            )
        actual_commit_env = env_vars.get(ENV_COMMIT)
        if not isinstance(actual_commit_env, str) or actual_commit_env != manifest["commit"]:
            raise ScopePolicyError(
                "env_mismatch",
                f"环境变量 {ENV_COMMIT} 与清单 commit 不一致",
                details={"field": ENV_COMMIT, "expected": manifest["commit"], "actual": diagnostic_value(actual_commit_env)},
            )
        raw_manifest_env = env_vars.get(ENV_CHANGE_MANIFEST)
        if not isinstance(raw_manifest_env, str) or not raw_manifest_env.strip() or "\0" in raw_manifest_env:
            raise ScopePolicyError(
                "env_mismatch",
                f"环境变量 {ENV_CHANGE_MANIFEST} 缺失或无效，无法绑定实际交付清单文件",
                details={"field": ENV_CHANGE_MANIFEST, "actual": diagnostic_value(raw_manifest_env)},
            )
        try:
            env_path = check_manifest_path(raw_manifest_env, ENV_CHANGE_MANIFEST)
        except ScopeArgumentError as exc:
            raise ScopePolicyError(
                "manifest_file_invalid",
                exc.message,
                details={"manifestPath": diagnostic_value(raw_manifest_env)},
            ) from exc
        if expected_path is not None and env_path != expected_path:
            raise ScopePolicyError(
                "manifest_path_mismatch",
                f"环境变量 {ENV_CHANGE_MANIFEST} 路径与受信预期路径不一致",
                details={"expected": diagnostic_value(expected_path), "actual": diagnostic_value(env_path)},
            )
        target_path = env_path
        env_verified = True

    if target_path is None:
        return {
            "envVerified": False, "manifestFileVerified": False, "manifestPathBound": False,
            "manifestPath": None, "manifestFileSha256": None,
        }

    raw_bytes = _read_regular_manifest_bytes(target_path)
    parsed = decode_manifest_json(raw_bytes, manifest_path=target_path)

    expected_dict = dict(manifest)
    if not strict_equal(parsed, expected_dict):
        all_keys = sorted(set(parsed.keys()) | set(expected_dict.keys()))
        diff_fields = [
            k
            for k in all_keys
            if k not in parsed or k not in expected_dict or not strict_equal(parsed[k], expected_dict[k])
        ]
        fields_text = ', '.join(map(diagnostic_text, diff_fields[:8]))
        raise ScopePolicyError(
            "manifest_file_mismatch",
            f"AP_CHANGE_MANIFEST 实际交付文件与本次复核清单不一致（差异字段：{fields_text}）",
            details={
                "manifestPath": diagnostic_value(target_path),
                "diffFields": [diagnostic_value(field) for field in diff_fields],
            },
        )

    return {
        "envVerified": env_verified,
        "manifestFileVerified": True,
        "manifestPathBound": expected_path is not None,
        "manifestPath": target_path,
        "manifestFileSha256": hashlib.sha256(raw_bytes).hexdigest(),
    }
