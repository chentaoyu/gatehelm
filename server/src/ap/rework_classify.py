"""重复阻断、需求变更与基础设施失败的纯分类与追踪引擎。复用结构化交接与首败类别，不按次数自动判模型差。"""
import re
from collections.abc import Callable

from . import limits
from .config import Refused, digest
from .dispatch_redaction import _clean

REWORK_AUDIT = "reworkAuditV1"
REWORK_VERSION = "v1"
DEFAULT_THRESHOLD = 2
MIN_THRESHOLD, MAX_THRESHOLD = 2, 20

CATEGORIES = (
    "repeat_blocker",
    "new_problem",
    "requirement_change",
    "old_baseline",
    "fixture_failure",
    "infra_failure",
    "no_evidence",
    "case_handoff",
    "performance_negative",
    "out_of_scope_suggestion",
)

CATEGORY_LABELS = {
    "repeat_blocker": "重复阻断",
    "new_problem": "新问题",
    "requirement_change": "需求变化",
    "old_baseline": "旧基线",
    "fixture_failure": "夹具故障",
    "infra_failure": "基础设施失败",
    "no_evidence": "无证据",
    "case_handoff": "用例交接",
    "performance_negative": "性能负面结论",
    "out_of_scope_suggestion": "范围外建议",
}

EXPLICIT_RETURN_CATEGORIES = frozenset({
    "blocker",
    "requirement_change",
    "old_baseline",
    "fixture_failure",
    "infra_failure",
    "no_evidence",
    "performance_negative",
})

FIRST_FAILURE_TO_CATEGORY = {
    "assertion": "blocker",
    "business": "blocker",
    "baseline": "old_baseline",
    "fixture": "fixture_failure",
    "environment": "infra_failure",
    "resource": "infra_failure",
    "external": "infra_failure",
    "unknown": "no_evidence",
}

PASS_STATUSES = frozenset({"passed", "reused"})
PENDING_STATUSES = frozenset({"prepared", "reserved"})
NON_EVIDENCE_PLACEHOLDERS = frozenset({"无", "暂无", "none", "null", "n/a", "na", "-", "--", "todo", "tbd"})

SUGGESTIONS_TEMPLATE = (
    {"action": "check_approach", "label": "核查方案", "detail": "复核当前实现方案、前置假设与验收口径是否存在偏差"},
    {"action": "split_task", "label": "拆分任务", "detail": "若问题耦合或改动过大，拆分为更小可验证的子任务"},
    {"action": "switch_assignee", "label": "换人", "detail": "可切换执行者或改由主会话介入定位，不自动否定原模型"},
)
POLICY_NOTE = "仅提示主会话核查，不按次数自动判定模型能力差"

_FULLWIDTH_MAP = str.maketrans("：，；（）【】“”‘’", ":,;()[]\"\"''")
_PATH_LINE_RE = re.compile(r"([a-zA-Z0-9_./-]+\.[a-zA-Z0-9_]+):L?\d+(?:-\d+)?(?::\d+)?")
_CN_LINE_RE = re.compile(r"第\s*\d+(?:\s*[-~至到]\s*\d+)?\s*行")
_L_TOKEN_RE = re.compile(r"(?<![a-zA-Z0-9_])#?L\d+(?:-L?\d+)?(?![a-zA-Z0-9_])")
_SPACE_RE = re.compile(r"\s+")


def clean_text(value: str | None, limit: int = 300) -> str:
    if not value:
        return ""
    return _SPACE_RE.sub(" ", _clean(str(value))).strip()[:limit]


def check_threshold(threshold: int) -> int:
    if not isinstance(threshold, int) or isinstance(threshold, bool) or not MIN_THRESHOLD <= threshold <= MAX_THRESHOLD:
        raise Refused(f"rework_threshold 须在 {MIN_THRESHOLD} 到 {MAX_THRESHOLD} 之间的整数")
    return threshold


def normalize_blocker_key(source: str, text: str, explicit_key: str | None = None) -> str:
    """将问题证据规范化为稳定的阻断键，忽略行号偏移和空白差异，保留文件路径与问题语义。"""
    if explicit_key is not None and explicit_key.strip():
        raw = clean_text(explicit_key, 160).translate(_FULLWIDTH_MAP).lower()
        return f"key:{raw}"
    cleaned = clean_text(text, 400).translate(_FULLWIDTH_MAP)
    cleaned = _PATH_LINE_RE.sub(r"\1", cleaned)
    cleaned = _CN_LINE_RE.sub(" ", cleaned)
    cleaned = _L_TOKEN_RE.sub(" ", cleaned)
    cleaned = _SPACE_RE.sub(" ", cleaned).strip().lower()
    if not cleaned:
        return ""
    prefix = f"{source}:"
    if len(cleaned) <= 140:
        return prefix + cleaned
    return f"{prefix}{cleaned[:128]}#{digest(cleaned.encode())[:8]}"


def extract_first_failure(run, steps: list) -> dict | None:
    """优先复用 verification_scope 记录的 firstFailure，再回退到 Run.failures 首项类别。"""
    if run is None or run.status != "失败":
        return None
    for x in sorted(steps, key=lambda item: item.i):
        history = (x.spec or {}).get("scope_attempts") or []
        first = next((a for a in history if a.get("status") not in PASS_STATUSES | PENDING_STATUSES), None)
        if first:
            raw_cat = str(first.get("status") or "unknown")
            failures = first.get("failures") or []
            primary = failures[0] if failures and isinstance(failures[0], dict) else {}
            name = clean_text(primary.get("name") or x.name, 200)
            msg = clean_text(primary.get("message") or "", 300)
            return {
                "run": f"RUN-{run.n}",
                "step": x.i,
                "stepName": clean_text(x.name, 100),
                "attempt": first.get("attempt", 1),
                "firstFailureCategory": raw_cat,
                "reworkCategory": FIRST_FAILURE_TO_CATEGORY.get(raw_cat, "no_evidence"),
                "failureName": name,
                "message": msg,
                "exitCode": first.get("exitCode"),
                "commit": run.commit,
                "at": run.finished_at or run.started_at,
            }
    failures = run.failures or []
    if failures and isinstance(failures[0], dict):
        primary = failures[0]
        raw_cat = str(primary.get("category") or "unknown")
        return {
            "run": f"RUN-{run.n}",
            "step": primary.get("step"),
            "stepName": "",
            "attempt": primary.get("attempt", 1),
            "firstFailureCategory": raw_cat,
            "reworkCategory": FIRST_FAILURE_TO_CATEGORY.get(raw_cat, "no_evidence"),
            "failureName": clean_text(primary.get("name") or "", 200),
            "message": clean_text(primary.get("message") or "", 300),
            "exitCode": None,
            "commit": run.commit,
            "at": run.finished_at or run.started_at,
        }
    return {
        "run": f"RUN-{run.n}",
        "step": None,
        "stepName": "",
        "attempt": 1,
        "firstFailureCategory": "unknown",
        "reworkCategory": "no_evidence",
        "failureName": "",
        "message": "",
        "exitCode": None,
        "commit": run.commit,
        "at": run.finished_at or run.started_at,
    }


def validate_suggestions(suggestions: list[str] | None) -> list[str]:
    if not suggestions:
        return []
    out: list[str] = []
    for i, item in enumerate(suggestions, 1):
        if not isinstance(item, str) or not item.strip():
            raise Refused(f"第 {i} 条范围外建议不能为空")
        limits.check((f"第 {i} 条 --suggestion", item, limits.FINDING))
        cleaned = clean_text(item, limits.FINDING)
        if cleaned:
            out.append(cleaned)
    return out


def validate_experiment(experiment: dict | None, *, run_lookup: Callable[[str], object] | None = None) -> dict | None:
    """校验性能实验结论：允许有证据的负面结论，拒绝无证据或把负面/未通过实验虚报为达标。"""
    if experiment is None:
        return None
    if not isinstance(experiment, dict):
        raise Refused("性能实验结论（experiment）须为对象")
    kind = str(experiment.get("kind") or "performance").strip().lower()
    if kind != "performance":
        raise Refused("experiment.kind 目前仅支持 performance")
    conclusion = str(experiment.get("conclusion") or "").strip().lower()
    if conclusion not in ("negative", "positive"):
        raise Refused("性能实验结论须指明 conclusion 为 negative 或 positive")
    raw_met = experiment.get("targetMet") if "targetMet" in experiment else experiment.get("target_met")
    if not isinstance(raw_met, bool):
        raise Refused("性能实验结论须以布尔值明确标注 targetMet（true 或 false）")
    raw_evidence = experiment.get("evidence")
    if not isinstance(raw_evidence, str) or not raw_evidence.strip():
        raise Refused("性能实验结论必须附带可核查的实测证据（evidence）")
    limits.check(("experiment.evidence", raw_evidence, limits.REVIEW_NOTE))
    evidence = clean_text(raw_evidence, limits.REVIEW_NOTE)
    if len(evidence) < 4 or evidence.lower() in NON_EVIDENCE_PLACEHOLDERS:
        raise Refused("性能实验证据不足，不能使用占位文本代替实测数据")
    if conclusion == "negative" and raw_met:
        raise Refused("性能实验负面结论不能虚报为达标（targetMet 须为 false）")
    if conclusion == "positive" and not raw_met:
        raise Refused("未达标的性能实验不能标为正向结论，请使用 conclusion=negative 且 targetMet=false")
    run_ref = experiment.get("run")
    run_id = None
    if run_ref is not None and str(run_ref).strip():
        run_id = str(run_ref).strip().upper()
        if run_lookup is not None:
            run_obj = run_lookup(run_id)
            if raw_met and getattr(run_obj, "status", None) != "通过":
                raise Refused(f"引用的运行 {run_id} 未通过，性能实验不能虚报为达标")
    out: dict = {
        "kind": "performance",
        "conclusion": conclusion,
        "targetMet": raw_met,
        "claimedMet": raw_met,
        "evidence": evidence,
    }
    if run_id:
        out["run"] = run_id
    for field in ("baseline", "measured", "target", "metric", "note"):
        val = experiment.get(field)
        if val is not None and str(val).strip():
            out[field] = clean_text(str(val), 200)
    return out


def _build_alert(blocker_key: str, label: str, occs: list[dict], req: str, threshold: int) -> dict:
    count = len(occs)
    req_short = req[:12] if req else "未知"
    reason = f"同一阻断项（{label[:80]}）在当前要求版本 {req_short} 下已连续出现 {count} 次，建议核查根因后再决定下一步"
    return {
        "triggered": True,
        "threshold": threshold,
        "blockerKey": blocker_key,
        "blockerLabel": label,
        "consecutiveCount": count,
        "requirementsDigest": req,
        "reason": reason,
        "autoPenalizeModel": False,
        "policyNote": POLICY_NOTE,
        "suggestions": [dict(item) for item in SUGGESTIONS_TEMPLATE],
        "occurrences": occs,
    }


def empty_alert(req: str, threshold: int = DEFAULT_THRESHOLD, blocker_key: str | None = None,
                label: str | None = None, count: int = 0) -> dict:
    return {
        "triggered": False,
        "threshold": threshold,
        "blockerKey": blocker_key,
        "blockerLabel": label,
        "consecutiveCount": count,
        "requirementsDigest": req,
        "reason": None,
        "autoPenalizeModel": False,
        "policyNote": POLICY_NOTE,
        "suggestions": [],
        "occurrences": [],
    }


def _occurrence(item: dict, key: str, label: str) -> dict:
    return {
        "id": item.get("id"),
        "at": item.get("at"),
        "kind": item.get("kind"),
        "dispatch": item.get("dispatch"),
        "reviewDispatch": item.get("reviewDispatch"),
        "run": (item.get("evidence") or {}).get("run"),
        "commit": (item.get("commit") or "")[:7] or None,
        "blockerKey": key,
        "blockerLabel": label,
        "evidence": item.get("evidence"),
    }


def _run_num(ref: str | None) -> int | None:
    if not ref or not isinstance(ref, str):
        return None
    m = re.fullmatch(r"RUN-(\d+)", ref.strip().upper())
    return int(m[1]) if m else None


def _blocker_channel(item: dict) -> str:
    kind = item.get("kind") or ""
    ev = item.get("evidence") or {}
    source = ev.get("source") if isinstance(ev, dict) else ""
    if kind == "review_changes" or source in ("review_finding", "open_finding"):
        return "review"
    if kind == "run_failure" or source == "run_first_failure":
        return "test"
    return "manual"


def _clear_passed_test_streaks(
    active_streaks: dict[str, dict],
    run_n: int | None,
    passed_steps: set[str] | None = None,
) -> dict[str, dict]:
    """正式运行通过（或前序步骤通过）后，清除对应编号之前的测试阻断连续计数。"""
    kept: dict[str, dict] = {}
    for key, info in active_streaks.items():
        if info["channel"] != "test":
            kept[key] = info
            continue
        last_run = _run_num(info["occurrences"][-1].get("run")) if info["occurrences"] else None
        is_newer = run_n is None or last_run is None or run_n > last_run
        if not is_newer:
            kept[key] = info
            continue
        if passed_steps is None:
            continue
        if info.get("stepName") and info["stepName"] in passed_steps:
            continue
        kept[key] = info
    return kept


def evaluate_diagnosis(
    entries: list[dict],
    suggestions: list[dict],
    experiments: list[dict],
    findings: list[dict],
    handoffs: list[dict],
    unlinked_runs: list[dict],
    current_req: str,
    threshold: int = DEFAULT_THRESHOLD,
    *,
    acceptance_passed: bool = False,
) -> dict:
    """按要求版本、通道与问题证据回放任务历史，计算连续重复阻断与各类分列统计。"""
    threshold = check_threshold(threshold)
    timeline: list[tuple[int, int, dict]] = []
    for idx, item in enumerate(entries):
        timeline.append((int(item.get("at") or 0), idx, dict(item)))
    base_idx = len(entries)
    for idx, hf in enumerate(handoffs):
        timeline.append((int(hf.get("at") or 0), base_idx + idx, dict(hf)))
    base_idx += len(handoffs)
    seen_run_commit_key: set[tuple[str | None, str]] = set()
    for idx, rf in enumerate(unlinked_runs):
        # 同一提交下重复正式失败同一断言只计一次，避免把单次交付的重跑误判为多次返修重复阻断。
        if rf.get("kind") == "run_failure" and not rf.get("trial") and rf.get("blockerKey"):
            dedup = (rf.get("commit"), str(rf["blockerKey"]))
            if dedup in seen_run_commit_key:
                continue
            seen_run_commit_key.add(dedup)
        timeline.append((int(rf.get("at") or 0), base_idx + idx, dict(rf)))
    timeline.sort(key=lambda pair: (pair[0], pair[1]))

    categories: dict[str, list[dict]] = {cat: [] for cat in CATEGORIES}
    history: list[dict] = []
    repeated_returns: list[dict] = []
    historical_blockers: list[dict] = []

    active_streaks: dict[str, dict] = {}
    streak_req: str | None = None

    for _, _, raw in timeline:
        item = dict(raw)
        kind = item.get("kind") or ""
        req = item.get("requirementsDigest") or current_req
        raw_cat = item.get("category") or ""

        if kind == "requirement_change" or raw_cat == "requirement_change":
            active_streaks = {}
            streak_req = req
            item["category"] = "requirement_change"
            item["consecutiveCount"] = 0
            item["repeatTriggered"] = False
            categories["requirement_change"].append(item)
            history.append(item)
            continue

        if kind == "review_pass":
            if streak_req is not None and req != streak_req:
                active_streaks = {}
                streak_req = req
            else:
                active_streaks = {k: v for k, v in active_streaks.items() if v["channel"] != "review"}
                streak_req = streak_req or req
            item["consecutiveCount"] = 0
            item["repeatTriggered"] = False
            history.append(item)
            continue

        if kind == "run_pass":
            if streak_req is not None and req != streak_req:
                active_streaks = {}
                streak_req = req
            else:
                run_n = item.get("runNum") or _run_num(item.get("id"))
                active_streaks = _clear_passed_test_streaks(active_streaks, run_n)
                streak_req = streak_req or req
            item["consecutiveCount"] = 0
            item["repeatTriggered"] = False
            history.append(item)
            continue

        if kind == "case_handoff" or raw_cat == "case_handoff":
            item["category"] = "case_handoff"
            item["consecutiveCount"] = 0
            item["repeatTriggered"] = False
            categories["case_handoff"].append(item)
            history.append(item)
            continue

        # 开发中未关联退回的试跑失败：仅分列展示，不打断审查或退回计数，也不触发重复阻断。
        if kind == "run_failure" and item.get("trial"):
            final_cat = (
                raw_cat
                if raw_cat in ("old_baseline", "fixture_failure", "infra_failure", "no_evidence", "performance_negative")
                else "new_problem"
            )
            item["category"] = final_cat
            item["consecutiveCount"] = 0
            item["repeatTriggered"] = False
            categories[final_cat].append(item)
            history.append(item)
            continue

        if item.get("passedSteps"):
            run_n = item.get("runNum") or _run_num((item.get("evidence") or {}).get("run"))
            active_streaks = _clear_passed_test_streaks(active_streaks, run_n, set(item["passedSteps"]))

        if raw_cat in ("old_baseline", "fixture_failure", "infra_failure", "no_evidence", "performance_negative"):
            item["consecutiveCount"] = 0
            item["repeatTriggered"] = False
            categories[raw_cat].append(item)
            if kind in ("send_back", "review_changes"):
                repeated_returns.append(item)
            history.append(item)
            continue

        # 阻断项：提取本轮涉及的 blockerKeys（支持单条或多条 finding）
        pairs: list[tuple[str, str]] = []
        raw_keys = item.get("blockerKeys")
        if isinstance(raw_keys, list) and raw_keys:
            raw_labels = item.get("blockerLabels") or []
            for i, key in enumerate(raw_keys):
                if key:
                    lbl = raw_labels[i] if i < len(raw_labels) and raw_labels[i] else (item.get("blockerLabel") or key)
                    pairs.append((str(key), clean_text(lbl, 200)))
        elif item.get("blockerKey"):
            pairs.append((str(item["blockerKey"]), clean_text(item.get("blockerLabel") or item["blockerKey"], 200)))

        if not pairs:
            item["category"] = "no_evidence"
            item["consecutiveCount"] = 0
            item["repeatTriggered"] = False
            categories["no_evidence"].append(item)
            if kind in ("send_back", "review_changes"):
                repeated_returns.append(item)
            history.append(item)
            continue

        if streak_req is not None and req != streak_req:
            active_streaks = {}
        streak_req = req

        channel = _blocker_channel(item)
        pair_keys = {k for k, _ in pairs}
        active_streaks = {
            k: v for k, v in active_streaks.items()
            if v["channel"] != channel or k in pair_keys
        }
        ev = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
        step_name = item.get("stepName") or ev.get("stepName") or ""
        for key, label in pairs:
            prev_info = active_streaks.get(key)
            prev_occs = prev_info["occurrences"] if prev_info else []
            occ = _occurrence(item, key, label)
            active_streaks[key] = {
                "channel": channel,
                "label": label,
                "stepName": step_name or (prev_info.get("stepName", "") if prev_info else ""),
                "occurrences": [*prev_occs, occ],
            }

        top_key = max((k for k, _ in pairs), key=lambda k: len(active_streaks[k]["occurrences"]))
        top_count = len(active_streaks[top_key]["occurrences"])
        triggered = top_count >= threshold
        final_cat = "repeat_blocker" if triggered else "new_problem"
        item["category"] = final_cat
        item["blockerKey"] = top_key
        item["blockerLabel"] = active_streaks[top_key]["label"]
        item["consecutiveCount"] = top_count
        item["repeatTriggered"] = triggered
        categories[final_cat].append(item)
        historical_blockers.append(item)
        if kind in ("send_back", "review_changes") or triggered:
            repeated_returns.append(item)
        history.append(item)

    for sg in suggestions:
        entry = {**sg, "category": "out_of_scope_suggestion", "blocking": False, "outOfScope": True}
        categories["out_of_scope_suggestion"].append(entry)

    # 补充历史阻断 finding（即使尚未进入 audit entries，也保证历史阻断可追溯）
    recorded_texts = {
        clean_text(t, 200)
        for b in historical_blockers
        for t in (b.get("findings") or ([b.get("blockerLabel")] if b.get("blockerLabel") else []))
    }
    for i, f in enumerate(findings or [], 1):
        if not isinstance(f, dict) or not f.get("blocking"):
            continue
        text = clean_text(f.get("text") or "", 200)
        if text and text not in recorded_texts:
            historical_blockers.append({
                "id": f"F-{i}",
                "kind": "finding",
                "category": "new_problem",
                "blockerKey": normalize_blocker_key("finding", text),
                "blockerLabel": text,
                "resolved": bool(f.get("resolution")),
                "resolution": clean_text(f.get("resolution") or "", 200) or None,
            })

    if acceptance_passed:
        active_streaks = {}

    # 当前生效的重复阻断提醒：必须属于当前要求版本 current_req
    alert = empty_alert(current_req, threshold)
    if active_streaks and streak_req == current_req:
        top_key = max(active_streaks, key=lambda k: len(active_streaks[k]["occurrences"]))
        top_info = active_streaks[top_key]
        occs = top_info["occurrences"]
        if len(occs) >= threshold:
            alert = _build_alert(top_key, top_info["label"], occs, current_req, threshold)
        else:
            alert = empty_alert(current_req, threshold, top_key, top_info["label"], len(occs))

    counts = {cat: len(categories[cat]) for cat in CATEGORIES}
    return {
        "version": REWORK_VERSION,
        "requirementsDigest": current_req,
        "threshold": threshold,
        "repeatBlocker": alert,
        "counts": counts,
        "categories": categories,
        "historicalBlockers": historical_blockers,
        "repeatedReturns": repeated_returns,
        "outOfScopeSuggestions": list(categories["out_of_scope_suggestion"]),
        "performanceConclusions": [dict(x) for x in experiments],
        "history": history,
    }
