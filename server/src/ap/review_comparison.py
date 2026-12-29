"""Compare two externally evaluated review decisions for one stage.

compare(context) accepts the same mapping as review_rollout.resolve, with an
analytics-issued UUIDv4 string in sample_id. Reuse it across stages of one
sample. Each policy snapshot supplies decision, binding (from snapshot_binding
for the actual evaluation inputs), evaluated_at_ms and optional duration_ms.
The operation now_ms, snapshot binding["now_ms"], and evaluated_at_ms must
each be a valid millisecond int (not bool or float) and all equal.
A snapshot may supply selection_id at recommend/dispatch or evidence_id at
receive/close. Omit the field for unknown, or use null for known absence.
Snapshot identifiers are opaque references from the trusted evaluator.

The result contains only the sample UUID, enums, booleans, time, reason
codes, and policy_version_id: a deterministic redacted SHA-256 identifier
derived solely from the effective trusted policy_version (via
policy_version_id), covering included, excluded, invalidated, default strict,
and invalid-config fallback outcomes without exposing raw version text or
project/task/identity/credential fields. Missing observations remain null.
A sample with two valid decisions has status "included", even if an individual
comparison dimension is unknown. "excluded" covers unsuitable history or
missing input, and "invalidated" covers unusable snapshots. Observations never
authorize workflow operations.
"""

import hashlib
from collections.abc import Mapping
from typing import Any, TypeGuard
from uuid import UUID

DECISIONS = ("allow", "deny", "require_grant", "recheck")
STATES = {"recommend": "idle", "dispatch": "idle", "receive": "running", "close": "received"}
SUBJECT = ("project", "task", "commit", "requirements_hash")
RISKS = ("low", "medium", "high")
STRICT_VERSION = "strict-v1"
MODES = ("strict", "shadow", *RISKS)
_POLICY_VERSION_DOMAIN = "gatehelm.review.policy_version.v1:"


def reference(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable() and value == value.strip()


def policy_version_id(version: str) -> str:
    """Return a stable, redacted digest identifying a trusted policy version."""
    if not reference(version):
        raise ValueError("invalid policy version")
    digest = hashlib.sha256(f"{_POLICY_VERSION_DOMAIN}{version}".encode()).hexdigest()
    return f"sha256:{digest}"


def configuration(context: Mapping[str, Any]) -> tuple[str, str, list[str]]:
    config = context.get("trusted_config")
    if config is None:
        return STRICT_VERSION, "strict", []
    if (
        not isinstance(config, Mapping)
        or not reference(config.get("project"))
        or config["project"] != context.get("project")
        or not reference(config.get("policy_version"))
        or config.get("mode") not in MODES
        or (config["policy_version"] == STRICT_VERSION and config["mode"] != "strict")
    ):
        return STRICT_VERSION, "strict", ["invalid_config_fallback_strict"]
    return config["policy_version"], config["mode"], []


def timestamp(value: object) -> TypeGuard[int]:
    return type(value) is int and 0 <= value <= 2**53 - 1


def _actor(actor: object) -> dict[str, str] | None:
    if not isinstance(actor, Mapping) or not reference(actor.get("id")):
        return None
    family = actor.get("family")
    if not reference(family) or family.casefold() == "unknown":
        return None
    return {"id": actor["id"], "family": family}


def _subject_problem(context: Mapping[str, Any]) -> str | None:
    if any(not reference(context.get(key)) for key in SUBJECT):
        return "invalid_subject"
    stage = context.get("stage")
    if not isinstance(stage, str) or stage not in STATES or context.get("risk") not in RISKS:
        return "invalid_stage_or_risk"
    if not timestamp(context.get("now_ms")):
        return "invalid_time"
    return None


def snapshot_binding(context: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """Build the exact JSON binding from a trusted workflow observation.

    Policy version and mode come from trusted_config. Builders and reviewer
    are platform-normalized {id, family} maps, with null for unknown family.
    IDs refer to platform facts. For in-flight work, history also binds the
    existing dispatch and its original authorization, if any.
    """
    if not isinstance(context, Mapping):
        return None, "invalid_context"
    problem = _subject_problem(context)
    if problem:
        return None, problem
    history = context.get("history")
    if not isinstance(history, Mapping):
        return None, "missing_history"
    state = history.get("state")
    if state == "closed":
        return None, "historical_closed"
    if state != STATES[context["stage"]]:
        return None, "history_stage_mismatch"
    version, mode, _ = configuration(context)
    if context.get("policy_version", version) != version or context.get("mode", mode) != mode:
        return None, "stale_config_view"
    builders = context.get("builders")
    if not isinstance(builders, (list, tuple)) or not builders:
        return None, "missing_builders"
    actors = [_actor(actor) for actor in builders]
    reviewer = _actor(context.get("reviewer"))
    if reviewer is None or any(actor is None for actor in actors):
        return None, "identity_unknown"
    builder_facts = sorted((actor for actor in actors if actor is not None), key=lambda actor: actor["id"])
    if len({actor["id"] for actor in builder_facts}) != len(builder_facts):
        return None, "duplicate_builder"

    dispatch = history.get("dispatch_id")
    authority = history.get("authority")
    authorization = history.get("authorization_id")
    original_version = history.get("policy_version")
    if original_version is not None and not reference(original_version):
        return None, "invalid_history"
    if state == "idle":
        if any(value is not None for value in (dispatch, authority, authorization, original_version)):
            return None, "invalid_history"
    elif (
        not reference(dispatch)
        or "authority" not in history
        or "authorization_id" not in history
        or authority not in (None, "strict", "candidate")
        or (authority is not None and original_version is None)
        or (authorization is not None and (authority != "candidate" or not reference(authorization)))
    ):
        return None, "invalid_dispatch_authority"
    if state != "idle" and (
        history.get("commit") != context["commit"]
        or history.get("requirements_hash") != context["requirements_hash"]
        or history.get("reviewer_id") != reviewer["id"]
    ):
        return None, "dispatch_subject_mismatch"
    return {
        **{key: context[key] for key in (*SUBJECT, "stage", "risk", "now_ms")},
        "policy_version": version,
        "mode": mode,
        "builders": builder_facts,
        "reviewer": reviewer,
        "dispatch_id": dispatch,
        "authority": authority,
        "authorization_id": authorization,
        "original_policy_version": original_version,
    }, None


def snapshot_problem(
    snapshot: object, lane: str, binding: Mapping[str, Any], now_ms: int,
) -> str | None:
    """Check provenance, shape, and exact operation timestamp. Eligibility stays with the evaluator."""
    if snapshot is None:
        return "snapshot_missing"
    if not isinstance(snapshot, Mapping) or snapshot.get("decision") not in DECISIONS:
        return "invalid_snapshot"
    snap_binding = snapshot.get("binding")
    if (
        snapshot.get("lane") != lane
        or not isinstance(binding, Mapping)
        or not isinstance(snap_binding, Mapping)
        or snap_binding != binding
    ):
        return "snapshot_binding_mismatch"
    binding_now = binding.get("now_ms")
    snap_now = snap_binding.get("now_ms")
    at = snapshot.get("evaluated_at_ms")
    if (
        not timestamp(now_ms)
        or not timestamp(binding_now)
        or not timestamp(snap_now)
        or not timestamp(at)
        or not (now_ms == binding_now == snap_now == at)
    ):
        return "invalid_snapshot_time"
    if lane == "strict" and snapshot["decision"] == "require_grant":
        return "invalid_snapshot"
    authorization = snapshot.get("new_authorization_id")
    if authorization is not None and (
        lane != "candidate"
        or binding.get("stage") != "dispatch"
        or snapshot["decision"] != "allow"
        or not reference(authorization)
    ):
        return "invalid_new_authorization"
    return None


def _sample_id(value: object) -> str | None:
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        sample = UUID(value)
    except ValueError:
        return None
    return value if sample.version == 4 and str(sample) == value else None


def _observation(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    duration = snapshot.get("duration_ms")
    return {
        "decision": snapshot["decision"],
        "evaluated_at_ms": snapshot["evaluated_at_ms"],
        "duration_ms": duration if timestamp(duration) and duration <= snapshot["evaluated_at_ms"] else None,
    }


def _different(strict: Mapping[str, Any], candidate: Mapping[str, Any], key: str) -> bool | None:
    if key not in strict or key not in candidate:
        return None
    left, right = strict[key], candidate[key]
    if any(value is not None and not reference(value) for value in (left, right)):
        return None
    return left != right


def compare(context: Mapping[str, Any]) -> dict[str, Any]:
    """Return one redacted comparison suitable for subsequent aggregation."""
    if not isinstance(context, Mapping):
        context = {}
    sample = _sample_id(context.get("sample_id"))
    stage = context.get("stage")
    observed = context.get("now_ms")
    version, mode, _ = configuration(context)
    result: dict[str, Any] = {
        "sample_id": sample,
        "stage": stage if isinstance(stage, str) and stage in STATES else None,
        "risk": context.get("risk") if context.get("risk") in RISKS else None,
        "observed_at_ms": observed if timestamp(observed) else None,
        "mode": mode,
        "policy_version_id": policy_version_id(version),
        "status": "excluded",
        "exclusion_reasons": [],
        "invalidation_reasons": [],
        "strict": None,
        "candidate": None,
        "decision_differs": None,
        "selection_differs": None,
        "evidence_differs": None,
    }
    binding, problem = snapshot_binding(context)
    if sample is None or binding is None:
        if sample is None:
            result["exclusion_reasons"].append("invalid_sample_id")
        if problem:
            result["exclusion_reasons"].append(problem)
        return result

    for lane in ("strict", "candidate"):
        snapshot = context.get(lane)
        issue = snapshot_problem(snapshot, lane, binding, observed)
        if issue == "snapshot_missing":
            result["exclusion_reasons"].append(f"{lane}_{issue}")
        elif issue:
            result["invalidation_reasons"].append(f"{lane}_{issue}")
        else:
            result[lane] = _observation(snapshot)
    if result["invalidation_reasons"]:
        result["status"] = "invalidated"
    elif not result["exclusion_reasons"]:
        result["status"] = "included"
        strict, candidate = context["strict"], context["candidate"]
        result["decision_differs"] = strict["decision"] != candidate["decision"]
        if stage in ("recommend", "dispatch"):
            result["selection_differs"] = _different(strict, candidate, "selection_id")
        else:
            result["evidence_differs"] = _different(strict, candidate, "evidence_id")
    return result
