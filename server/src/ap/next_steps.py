"""ap next 建议排序与重复发布提示折叠。"""
import shlex
from itertools import zip_longest

LIMIT = 5
_RELEASE_SEP = " · "
_RELEASE_BASE = "已合入，待部署"
_RELEASE_MARKER = f"{_RELEASE_SEP}{_RELEASE_BASE}"


def is_wait(item: dict) -> bool:
    return "wait" in item


def _is_recheck_failed(do: str, why: str) -> bool:
    try:
        tokens = shlex.split(do)
    except ValueError:
        return False
    return (
        len(tokens) == 6
        and tokens[0] == "ap"
        and tokens[1] == "add"
        and bool(tokens[2])
        and tokens[3] == "继续修复原问题"
        and tokens[4] == "--topic"
        and bool(tokens[5])
        and why.startswith(f"{tokens[5]} 复验未通过：")
    )


def _is_integration_anomaly(do: str, why: str) -> bool:
    return do.startswith("ap topic integrate ") and why.endswith("，处理后重新集成")


def is_closing_anomaly(item: dict) -> bool:
    """主题收尾中的异常项仍按异常处置保留高优。"""
    if is_wait(item):
        return False
    do = str(item.get("do") or "")
    why = str(item.get("why") or "")
    return do.startswith("ap topic show ") or _is_integration_anomaly(do, why) or _is_recheck_failed(do, why)


def release_scope_key(item: dict) -> tuple[str, str, tuple[str, ...], tuple[tuple[str, str | None], ...]] | None:
    """提取发布提示的归并范围键：(project, env, services, extra_options)。"""
    if is_wait(item):
        return None
    do = str(item.get("do") or "")
    try:
        tokens = shlex.split(do)
    except ValueError:
        return None
    if len(tokens) < 4 or tokens[0] != "ap" or tokens[1] != "release":
        return None

    positionals: list[str] = []
    services: list[str] = []
    extras: list[tuple[str, str | None]] = []
    i = 2
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("--service", "-s"):
            if i + 1 >= len(tokens):
                return None
            services.append(tokens[i + 1])
            i += 2
        elif tok.startswith("--service="):
            val = tok.split("=", 1)[1]
            if not val:
                return None
            services.append(val)
            i += 1
        elif tok == "--deploy":
            extras.append(("--deploy", None))
            i += 1
        elif tok.startswith("--") and "=" in tok:
            opt, val = tok.split("=", 1)
            extras.append((opt, val))
            i += 1
        elif tok.startswith("-"):
            if i + 1 >= len(tokens):
                extras.append((tok, None))
                i += 1
            else:
                extras.append((tok, tokens[i + 1]))
                i += 2
        else:
            positionals.append(tok)
            i += 1

    if len(positionals) != 2:
        return None
    project, env = positionals
    return (project, env, tuple(sorted(set(services))), tuple(sorted(extras)))


def _topic_and_note(why: str) -> tuple[str | None, str]:
    if _RELEASE_MARKER in why:
        head, _, tail = why.partition(_RELEASE_MARKER)
        parts = head.split()
        return (parts[0] if parts else None), tail
    if _RELEASE_SEP in why:
        head, tail = why.split(_RELEASE_SEP, 1)
        parts = head.split()
        if parts:
            note = tail[len(_RELEASE_BASE):] if tail.startswith(_RELEASE_BASE) else (f"（{tail}）" if tail else "")
            return parts[0], note
    return None, why


def _merge_notes(notes: list[str]) -> str:
    unique: list[str] = []
    for note in notes:
        if note and note not in unique:
            unique.append(note)
    kept = [n for n in unique if not any(n != other and n in other for other in unique)]
    out = ""
    for note in kept:
        if out and not note.startswith(("（", "，", "；")):
            out += "；"
        out += note
    return out


def _fold_release_group(group: list[dict]) -> dict:
    if len(group) == 1:
        return group[0]
    topics: list[str] = []
    notes: list[str] = []
    all_topics = True
    for item in group:
        why = str(item.get("why") or "")
        tid, note = _topic_and_note(why)
        if not tid:
            all_topics = False
            break
        if tid not in topics:
            topics.append(tid)
        if note:
            notes.append(note)
    if all_topics and len(topics) >= 2:
        why = f"{'、'.join(topics)}（共 {len(topics)} 个主题）{_RELEASE_MARKER}{_merge_notes(notes)}"
    elif all_topics and len(topics) == 1:
        return group[0]
    else:
        whys: list[str] = []
        for item in group:
            w = str(item.get("why") or "").strip()
            if w and w not in whys:
                whys.append(w)
        why = f"{'；'.join(whys)}（共 {len(group)} 项）" if whys else f"共 {len(group)} 项待发布"
    return {"do": group[0]["do"], "why": why}


def fold_release_steps(items: list[dict]) -> list[dict]:
    """合并同一项目、环境、服务范围的重复发布提示，保留涉及主题。"""
    groups: dict[tuple, list[dict]] = {}
    slots: list[tuple[str, tuple | dict]] = []
    for item in items:
        key = release_scope_key(item)
        if key is None:
            slots.append(("raw", item))
            continue
        if key not in groups:
            groups[key] = []
            slots.append(("group", key))
        groups[key].append(item)
    return [item if kind == "raw" else _fold_release_group(groups[item]) for kind, item in slots]


def interleave_closing(accept: list[dict], review: list[dict]) -> list[dict]:
    """待验收与待审交替排位，保证两类收尾动作在有限槽位内同时可见，同类沿用最老优先。"""
    merged: list[dict] = []
    for a, r in zip_longest(accept, review):
        if a is not None:
            merged.append(a)
        if r is not None:
            merged.append(r)
    return merged


def _split_waits(items: list[dict]) -> tuple[list[dict], list[dict]]:
    ready, waits = [], []
    for item in items:
        (waits if is_wait(item) else ready).append(item)
    return ready, waits


def assemble(urgent: list[dict], accept: list[dict], review: list[dict], closing: list[dict],
             other: list[dict], plans: list[dict], limit: int = LIMIT) -> dict:
    """按优先级拼装 ap next 返回结果，保持既有返回结构。"""
    urgent_ready, urgent_waits = _split_waits(urgent)
    accept_ready, accept_waits = _split_waits(accept)
    review_ready, review_waits = _split_waits(review)
    closing_raw, closing_waits = _split_waits(closing)
    closing_urgent = [item for item in closing_raw if is_closing_anomaly(item)]
    closing_normal = fold_release_steps([item for item in closing_raw if not is_closing_anomaly(item)])
    other_ready, other_waits = _split_waits(other)
    plans_ready, plans_waits = _split_waits(plans)

    out = [
        *urgent_ready,
        *closing_urgent,
        *interleave_closing(accept_ready, review_ready),
        *closing_normal,
        *other_ready,
        *plans_ready,
        *urgent_waits,
        *closing_waits,
        *accept_waits,
        *review_waits,
        *other_waits,
        *plans_waits,
    ]
    if not out:
        return {"next": "没有待办"}
    return {"next": out[:limit], **({"more": len(out) - limit} if len(out) > limit else {})}
