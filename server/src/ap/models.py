"""动态模型库：从本机 `orca agent models --json` 自动同步/手动刷新，支持按池自动选最新旗舰与人工钉选。"""
import re
import subprocess
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import Refused
from .core import Actor, command
from .db import ModelCatalog, PoolPolicy, bump, log, now, read, tx
from .routing import DEFAULT_MIN_REMAINING, DISABLED_MODELS, POOLS, SMALL_MODELS, _check_pool_name, pool_of
from .workers import model_family, orca

# 离线/首次未同步前的兜底默认目录（同步成功后以真实模型库为准）
FALLBACK_CATALOG: dict[str, dict[str, tuple[str, str, str]]] = {
    "claude": {
        "lead": ("claude", "claude-opus-5-6", "high"),
        "sub": ("claude", "claude-sonnet-5-6", "medium"),
    },
    "codex": {
        "lead": ("codex", "gpt-6.3-astra", "high"),
        "sub": ("codex", "gpt-6.2-sol", "medium"),
    },
    "antigravity:gemini": {
        "lead": ("antigravity", "gemini-4-neon", "high"),
        "sub": ("antigravity", "gemini-helium", "medium"),
    },
    "antigravity:claude/gpt": {
        "lead": ("antigravity", "claude-opus-5-5", "high"),
        "sub": ("antigravity", "claude-sonnet-5-5", "medium"),
    },
}

POOL_AGENT: dict[str, str] = {
    "claude": "claude",
    "codex": "codex",
    "antigravity:gemini": "antigravity",
    "antigravity:claude/gpt": "antigravity",
}

BARE_ALIASES = frozenset({"opus", "sonnet", "haiku", "fable"})
SMALL_RE = re.compile(r"(^|[-_/])(haiku|luna|hydrogen|flash|mini|nano|lite)([-_/]|$)", re.I)
SKIP_AUTO_RE = re.compile(r"(orchestrator|fable)", re.I)

# 运行时刷新状态（供看板与 CLI 展示上次同步时间与报错）
meta: dict = {"at": 0, "error": None}


def _normalize_id(raw_id) -> str:
    if isinstance(raw_id, list):
        return "/".join(str(x) for x in raw_id if x is not None)
    return str(raw_id or "").strip()


def _extract_efforts(m: dict) -> list[str]:
    raw = m.get("efforts") or m.get("supportedEfforts") or m.get("reasoningEfforts") or []
    out = []
    for item in raw if isinstance(raw, list) else []:
        val = item.get("value") if isinstance(item, dict) else item
        if isinstance(val, str) and val and val not in out:
            out.append(val)
    return out


def _detect_small(model_id: str) -> bool:
    return model_id in SMALL_MODELS or bool(SMALL_RE.search(model_id))


def _version_tuple(model_id: str) -> tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", model_id)]
    # 过滤掉 8 位日期戳（如 20251001）避免干扰主版本号排序
    ver = [n for n in nums if n < 10000]
    return tuple(ver) if ver else (0,)


def _rank_key(pool: str, tier: Literal["lead", "sub"], row: ModelCatalog) -> tuple:
    mid = row.model_id.lower()
    ver = _version_tuple(mid)
    if pool in ("claude", "antigravity:claude/gpt"):
        if tier == "lead":
            pri = 3 if "opus" in mid else (2 if "astra" in mid else (1 if "sonnet" in mid else 0))
        else:
            pri = 3 if "sonnet" in mid else (2 if "sol" in mid else (1 if "opus" in mid else 0))
    elif pool == "codex":
        if tier == "lead":
            pri = 3 if "astra" in mid else (2 if "sol" in mid else (1 if "terra" in mid else 0))
        else:
            pri = 3 if "sol" in mid else (2 if "terra" in mid else (1 if "astra" in mid else 0))
    elif pool == "antigravity:gemini":
        if tier == "lead":
            pri = 3 if "neon" in mid else (2 if "carbon" in mid else (1 if "helium" in mid else 0))
        else:
            pri = 3 if "helium" in mid else (2 if "carbon" in mid else (1 if "neon" in mid else 0))
    else:
        pri = 1
    return (pri, ver, mid)


def _pick_effort(efforts: list[str], preferred: str) -> str:
    if not efforts:
        return preferred
    if preferred in efforts:
        return preferred
    for fb in ("high", "medium", "low"):
        if fb in efforts:
            return fb
    return efforts[0]


def fetch_orca_models() -> tuple[list[dict], str | None]:
    """调用 `orca agent models --json` 读取本机全部已安装 Agent 的实时可用模型目录。"""
    try:
        code, r = orca("agent", "models", timeout=90)
    except (OSError, subprocess.TimeoutExpired):
        return [], "Orca 没有响应"
    if code:
        msg = (r.get("error") or {}).get("message") if isinstance(r.get("error"), dict) else None
        return [], msg or "orca agent models 查询失败"
    res = r.get("result")
    groups = res if isinstance(res, list) else ([res] if isinstance(res, dict) else [])
    entries: list[dict] = []
    for g in groups:
        if not isinstance(g, dict):
            continue
        agent = str(g.get("agent") or "").strip().lower()
        if not agent:
            continue
        for m in g.get("models") or []:
            if not isinstance(m, dict):
                continue
            mid = _normalize_id(m.get("id"))
            if not mid:
                continue
            label = str(m.get("label") or m.get("name") or mid).strip()[:120]
            entries.append({
                "agent": agent,
                "model_id": mid,
                "pool": pool_of(agent, mid) if agent in ("claude", "codex", "antigravity") else agent,
                "family": model_family(agent, mid),
                "label": label,
                "efforts": _extract_efforts(m),
                "is_small": _detect_small(mid),
            })
    return entries, (None if entries else "未发现任何可用模型")


def sync_entries(entries: list[dict]) -> dict:
    """将发现的模型列表写入 SQLite `model_catalog`（增量 upsert，保留手工 disabled 标记）。"""
    t = now()
    seen: set[tuple[str, str]] = set()
    added, updated = 0, 0
    with tx() as s:
        existing = {(r.agent, r.model_id): r for r in s.scalars(select(ModelCatalog))}
        for item in entries:
            key = (item["agent"], item["model_id"])
            seen.add(key)
            row = existing.get(key)
            if not row:
                row = ModelCatalog(
                    agent=item["agent"],
                    model_id=item["model_id"],
                    pool=item["pool"],
                    family=item["family"],
                    label=item.get("label") or item["model_id"],
                    efforts=item.get("efforts") or [],
                    available=True,
                    disabled=item["model_id"] in DISABLED_MODELS,
                    is_small=bool(item.get("is_small", _detect_small(item["model_id"]))),
                    updated_at=t,
                )
                s.add(row)
                added += 1
            else:
                new_label = item.get("label") or row.label
                new_efforts = item.get("efforts") or []
                new_small = bool(item.get("is_small", _detect_small(item["model_id"])))
                if (row.pool != item["pool"] or row.family != item["family"] or row.label != new_label
                        or (row.efforts or []) != new_efforts or not row.available or row.is_small != new_small):
                    row.pool = item["pool"]
                    row.family = item["family"]
                    row.label = new_label
                    row.efforts = new_efforts
                    row.available = True
                    row.is_small = new_small
                    row.updated_at = t
                    updated += 1
        # 仅当本次确实扫到了某个 agent 的列表时，才把该 agent 下消失的模型标为不可用
        seen_agents = {a for a, _ in seen}
        removed = 0
        for key, row in existing.items():
            if key[0] in seen_agents and key not in seen and row.available:
                row.available = False
                row.updated_at = t
                removed += 1
    recovered = meta["error"] is not None
    meta["at"], meta["error"] = t, None
    if added or updated or removed or recovered:
        bump()
    return {"total": len(entries), "added": added, "updated": updated, "removed": removed, "at": t}


def refresh_models() -> dict:
    """后台定时刷新入口：失败不清空旧库，仅更新 error。"""
    entries, err = fetch_orca_models()
    if err or not entries:
        meta["error"] = err or "未发现可用模型"
        bump()
        return {"ok": False, "error": meta["error"], "at": meta["at"]}
    stat = sync_entries(entries)
    return {"ok": True, **stat}


def is_disabled(s: Session, model_id: str) -> bool:
    if model_id in DISABLED_MODELS:
        return True
    rows = list(s.scalars(select(ModelCatalog).where(ModelCatalog.model_id == model_id)))
    return bool(rows) and all(r.disabled for r in rows)


def is_small_model(s: Session, model_id: str) -> bool:
    if model_id in SMALL_MODELS:
        return True
    rows = list(s.scalars(select(ModelCatalog).where(ModelCatalog.model_id == model_id)))
    return any(r.is_small for r in rows)


def supports_override(s: Session, pool: str, model: str, family: str) -> bool:
    """显式指定模型时按目录选池，离线时按各池提供的家族选池。"""
    rows = list(s.scalars(select(ModelCatalog).where(ModelCatalog.model_id == model)))
    if rows:
        return any(r.pool == pool and r.available and not r.disabled for r in rows)
    return family in {"claude": ("claude",), "codex": ("gpt",), "antigravity:gemini": ("gemini",),
                      "antigravity:claude/gpt": ("claude", "gpt")}.get(pool, ())


def resolve_tier(s: Session, pool: str, tier: Literal["lead", "sub"]) -> tuple[str, str, str, str]:
    """返回 (agent, model, effort, source)，source 为 pin / catalog / fallback。"""
    pref_effort = "high" if tier == "lead" else "medium"
    pol = s.get(PoolPolicy, pool)
    pinned_model = (pol.lead_model if tier == "lead" else pol.sub_model) if pol else None
    pinned_effort = (pol.lead_effort if tier == "lead" else pol.sub_effort) if pol else None
    if pinned_model and not is_disabled(s, pinned_model):
        return POOL_AGENT.get(pool, pool), pinned_model, pinned_effort or pref_effort, "pin"

    rows = [
        r for r in s.scalars(select(ModelCatalog).where(ModelCatalog.pool == pool, ModelCatalog.available.is_(True), ModelCatalog.disabled.is_(False)))
        if r.model_id not in BARE_ALIASES and not r.is_small and not SKIP_AUTO_RE.search(r.model_id)
    ]
    if rows:
        best = max(rows, key=lambda r: _rank_key(pool, tier, r))
        return best.agent, best.model_id, _pick_effort(best.efforts or [], pref_effort), "catalog"

    ag, m, eff = FALLBACK_CATALOG[pool][tier]
    return ag, m, eff, "fallback"


def snapshot(s: Session, pool: str | None = None, include_all: bool = False) -> dict:
    """返回各池当前生效主副模型与模型库条目清单（供 CLI 与看板共用）。"""
    effective = []
    for p in POOLS:
        if pool and p != pool:
            continue
        la, lm, le, ls = resolve_tier(s, p, "lead")
        sa, sm, se, ss = resolve_tier(s, p, "sub")
        effective.append({
            "pool": p,
            "lead": {"agent": la, "model": lm, "effort": le, "source": ls},
            "sub": {"agent": sa, "model": sm, "effort": se, "source": ss},
        })
    q = select(ModelCatalog).order_by(ModelCatalog.pool, ModelCatalog.agent, ModelCatalog.model_id)
    if pool:
        q = q.where(ModelCatalog.pool == pool)
    rows = [
        {
            "agent": r.agent,
            "model": r.model_id,
            "pool": r.pool,
            "family": r.family,
            "label": r.label,
            "efforts": r.efforts or [],
            "available": r.available,
            "disabled": r.disabled,
            "small": r.is_small,
            "updatedAt": r.updated_at,
        }
        for r in s.scalars(q)
        if include_all or r.available
    ]
    return {
        "effective": effective,
        "items": rows,
        "count": len(rows),
        "updatedAt": meta["at"] or max((r["updatedAt"] for r in rows), default=0),
        "error": meta["error"],
    }


@command
def model_list(actor: Actor, pool: str | None = None, include_all: bool = False) -> dict:
    """查看当前模型库及各额度池自动/钉选的生效主副模型。"""
    from . import monitor

    if pool:
        _check_pool_name(pool)
    monitor.ensure_models()
    with read() as s:
        return snapshot(s, pool=pool, include_all=include_all)


@command
def model_refresh(actor: Actor, entries: list[dict] | None = None) -> dict:
    """手动立即刷新本机可用模型库（支持 CLI 传入实测结果或服务端直接调用 Orca）。"""
    if entries is not None:
        if not entries:
            raise Refused("未发现可用模型，保留原有模型库快照")
        stat = sync_entries(entries)
    else:
        stat = refresh_models()
        if not stat.get("ok"):
            raise Refused(f"刷新模型库失败：{stat.get('error')}")
    with tx() as s:
        log(s, "_platform", f"刷新模型库：共 {stat['total']} 个（新增 {stat['added']}，下线 {stat['removed']}）",
            source=actor.source, actor=actor.label)
        snap = snapshot(s)
    return {**stat, "effective": snap["effective"]}


@command
def model_pin(actor: Actor, pool: str, lead_model: str | None = None, lead_effort: str | None = None,
              sub_model: str | None = None, sub_effort: str | None = None, clear: bool = False) -> dict:
    """手动钉选或清除某额度池的默认主力（lead）/ 副力（sub）模型。"""
    _check_pool_name(pool)
    if not clear and not any((lead_model, lead_effort, sub_model, sub_effort)):
        raise Refused("请指定 --lead / --sub 模型或使用 --clear 恢复自动选型")
    with tx() as s:
        row = s.get(PoolPolicy, pool) or PoolPolicy(pool=pool, min_remaining_pct=DEFAULT_MIN_REMAINING, window_policy="all")
        if clear:
            row.lead_model = row.lead_effort = row.sub_model = row.sub_effort = None
            msg = f"清除额度池 {pool} 的模型钉选，恢复自动选型"
        else:
            for m in (lead_model, sub_model):
                if m and is_disabled(s, m):
                    raise Refused(f"模型 {m} 已禁用，不能钉选")
            if lead_model is not None:
                row.lead_model = lead_model.strip() or None
            if lead_effort is not None:
                row.lead_effort = lead_effort.strip() or None
            if sub_model is not None:
                row.sub_model = sub_model.strip() or None
            if sub_effort is not None:
                row.sub_effort = sub_effort.strip() or None
            msg = f"钉选额度池 {pool}：lead={row.lead_model or '自动'} · sub={row.sub_model or '自动'}"
        row.updated_at = now()
        s.add(row)
        log(s, "_platform", msg, source=actor.source, actor=actor.label)
        s.flush()
        la, lm, le, ls = resolve_tier(s, pool, "lead")
        sa, sm, se, ss = resolve_tier(s, pool, "sub")
    bump()
    return {"pool": pool, "lead": {"agent": la, "model": lm, "effort": le, "source": ls},
            "sub": {"agent": sa, "model": sm, "effort": se, "source": ss}}


@command
def model_toggle(actor: Actor, model: str, disabled: bool, agent: str | None = None) -> dict:
    """手动禁用或重新启用指定模型。"""
    with tx() as s:
        q = select(ModelCatalog).where(ModelCatalog.model_id == model)
        if agent:
            q = q.where(ModelCatalog.agent == agent.lower())
        rows = list(s.scalars(q))
        if not rows:
            raise Refused(f"模型库中没有 {model}", next="先运行 ap models refresh 同步模型库")
        for r in rows:
            r.disabled = disabled
            r.updated_at = now()
        log(s, "_platform", f"{'禁用' if disabled else '启用'}模型 {model}", source=actor.source, actor=actor.label)
    bump()
    return {"model": model, "disabled": disabled, "affected": len(rows)}
