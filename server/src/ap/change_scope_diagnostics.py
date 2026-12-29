"""验证范围 v2 共用诊断。只用于输出，不参与匹配、摘要键或授权。"""
from __future__ import annotations

import math
import re
from itertools import islice
from typing import Any

_MAX_DIAGNOSTIC_INT_BITS = 1024
_MAX_DIAGNOSTIC_DEPTH = 8
_MAX_DIAGNOSTIC_NODES = 64
_MAX_DIAGNOSTIC_TEXT = 4096
_SURROGATE = re.compile(r"[\ud800-\udfff]")


def diagnostic_type(value: Any) -> str:
    return type(value).__name__[:64].encode("utf-8", "backslashreplace").decode("utf-8")


def has_invalid_utf8(value: str) -> bool:
    return _SURROGATE.search(value) is not None


def _scalar_diagnostic_issue(value: Any) -> str | None:
    if value is None or type(value) is bool:
        return None
    if type(value) is int:
        return "integer_too_large" if value.bit_length() > _MAX_DIAGNOSTIC_INT_BITS else None
    if type(value) is float:
        return None if math.isfinite(value) else "non_finite_number"
    if type(value) is str:
        return "invalid_utf8" if has_invalid_utf8(value) else None
    return "unsupported_type"


def _diagnostic_issue(value: Any) -> str | None:
    """在固定预算内检查原值是否可以直接进入严格 UTF-8 JSON。"""
    stack = [(value, 0, frozenset())]
    remaining = _MAX_DIAGNOSTIC_NODES
    text_left = _MAX_DIAGNOSTIC_TEXT
    while stack:
        current, depth, ancestors = stack.pop()
        remaining -= 1
        if depth > _MAX_DIAGNOSTIC_DEPTH:
            return "nesting_too_deep"
        if type(current) in (list, dict):
            if id(current) in ancestors:
                return "circular_reference"
            is_dict = type(current) is dict
            if len(current) * (2 if is_dict else 1) > remaining - len(stack):
                return "too_many_items"
            children = current
            if is_dict:
                if any(type(key) is not str for key in current):
                    return "invalid_object_key"
                children = (*current.keys(), *current.values())
            child_ancestors = ancestors | {id(current)}
            stack.extend((child, depth + 1, child_ancestors) for child in children)
            continue
        if type(current) is str:
            text_left -= len(current)
            if text_left < 0:
                return "text_too_long"
        issue = _scalar_diagnostic_issue(current)
        if issue:
            return issue
    return None


def _diagnostic_preview(value: Any, depth: int = 2) -> str:
    if type(value) in (list, dict):
        is_dict = type(value) is dict
        left, right = ("{", "}") if is_dict else ("[", "]")
        if not value:
            return left + right
        if not depth:
            return left + "..." + right
        if is_dict:
            items = [
                f"{_diagnostic_preview(k, depth - 1)}: {_diagnostic_preview(v, depth - 1)}"
                for k, v in islice(value.items(), 4)
            ]
        else:
            items = [_diagnostic_preview(item, depth - 1) for item in islice(value, 4)]
        if len(value) > 4:
            items.append("...")
        return left + ", ".join(items) + right
    if type(value) is str:
        return repr(value[:256]) + ("..." if len(value) > 256 else "")
    issue = _scalar_diagnostic_issue(value)
    return f"<{diagnostic_type(value)}: {issue}>" if issue else repr(value)


def diagnostic_value(value: Any) -> Any:
    issue = _diagnostic_issue(value)
    if issue is None:
        return value
    return {"type": diagnostic_type(value), "reason": issue, "preview": safe_diagnostic_repr(value)}


def diagnostic_text(value: str) -> str:
    """在错误文本中保留普通字符串，为超预算或无效文本生成预览。"""
    if len(value) <= _MAX_DIAGNOSTIC_TEXT and not has_invalid_utf8(value):
        return value
    return safe_diagnostic_repr(value)


def safe_diagnostic_repr(value: Any) -> str:
    """渲染诊断文本，仅访问受预算限制的内建值。"""
    preview = _diagnostic_preview(value)
    return preview if len(preview) <= 1024 else preview[:1021] + "..."
