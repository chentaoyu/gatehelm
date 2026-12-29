"""Select a review decision without executing or persisting any workflow action.

resolve(context) consumes a platform-assembled mapping:
* project, task, commit, requirements_hash, risk, now_ms and stage
  (recommend, dispatch, receive, close) describe the current operation.
* trusted_config comes from the confirmed project configuration. It contains
  project, policy_version and mode (strict, shadow, low, medium, high).
  Missing or invalid configuration selects strict-v1. Issue a new version for
  every policy/configuration change, including rollback, and never reuse it.
  The optional top-level policy_version and mode assert the caller's view;
  stale assertions require reloading and reevaluation.
* builders and reviewer are normalized identity observations from the platform;
  each has an opaque id and a confirmed family or null when unknown.
* history is the durable platform projection. state is idle, running, received
  or closed. Idle certifies there is no live or accepted review and no retained
  dispatch authorization. Running/received include dispatch_id, original
  policy_version, commit, requirements_hash, reviewer_id, original authority
  (strict/candidate), and an opaque authorization_id or null. Use explicit nulls
  for legacy dispatches with no recorded authorization, and null policy_version
  if the old version is unknown. original_decision is optional historical data.
* strict and candidate are trusted snapshots, each with lane, decision,
  evaluated_at_ms and exact binding from snapshot_binding. Candidate dispatch
  allow may identify one proposed authorization with new_authorization_id.
  Build snapshots from the facts actually evaluated by each policy, using a
  shared now_ms for the stage; now_ms, binding["now_ms"], and evaluated_at_ms
  must each be a valid millisecond int (not bool or float) and all equal.
  Evaluate both snapshots without effects and preserve raw facts in the caller's records.

Only allow authorizes the requested stage. A grant request is never an allow.
On an enabled tier the candidate snapshot is authoritative; an unusable
candidate falls back to a valid strict snapshot. Strict and shadow both
authorize solely from strict. Later stages reevaluate the existing dispatch
with its original authority reference and cannot acquire a second grant.
The caller must load authoritative inputs, serialize state checks with writes,
and atomically persist the selected dispatch and authorization before starting work.
compare(context) is a separate, redacted observation with no workflow authority;
it records policy_version_id (via policy_version_id) for the effective trusted
policy_version without exposing raw version strings.
"""

from collections.abc import Mapping
from typing import Any

from .review_comparison import DECISIONS, RISKS, configuration, snapshot_binding, snapshot_problem
from .review_comparison import compare as compare
from .review_comparison import policy_version_id as policy_version_id


def _decision(
    decision: str, reasons: list[str], version: str, mode: str, **details: Any,
) -> dict[str, Any]:
    return {"decision": decision, "reasons": reasons, "policy_version": version, "mode": mode, **details}


def _history_problem(reason: str, history: object, stage: object) -> str:
    if reason != "history_stage_mismatch" or not isinstance(history, Mapping):
        return reason
    if stage in ("recommend", "dispatch") and history.get("state") in ("running", "received"):
        return "review_already_dispatched"
    return reason


def resolve(context: Mapping[str, Any]) -> dict[str, Any]:
    """Authorize only the requested stage and return machine-readable reasons."""
    if not isinstance(context, Mapping):
        version, mode, _ = configuration({})
        return _decision("deny", ["invalid_context"], version, mode)
    version, mode, reasons = configuration(context)
    history = context.get("history")
    if isinstance(history, Mapping) and history.get("state") == "closed":
        original = history.get("original_decision")
        return _decision("deny", [*reasons, "historical_closed"], version, mode,
                         historical_decision=original if original in DECISIONS else None)

    binding, problem = snapshot_binding(context)
    if binding is None:
        reason = _history_problem(problem or "invalid_context", history, context.get("stage"))
        if reason == "stale_config_view":
            return _decision("recheck", [*reasons, reason], version, mode,
                             evidence_required=["current_config", "current_snapshot"])
        if reason == "dispatch_subject_mismatch":
            return _decision("recheck", [*reasons, reason], version, mode,
                             evidence_required=["matching_dispatch_subject", "current_snapshot"])
        return _decision("deny", [*reasons, reason], version, mode)

    stage, risk = binding["stage"], binding["risk"]
    lane = "candidate" if mode in RISKS and RISKS.index(risk) <= RISKS.index(mode) else "strict"
    now_ms = context["now_ms"]
    snapshot = context.get(lane)
    issue = snapshot_problem(snapshot, lane, binding, now_ms)
    if lane == "candidate" and issue:
        reasons.append(f"candidate_{issue}_fallback_strict")
        lane, snapshot = "strict", context.get("strict")
        issue = snapshot_problem(snapshot, lane, binding, now_ms)
    if issue:
        return _decision("recheck", [*reasons, f"{lane}_{issue}"], version, mode,
                         lane=lane, evidence_required=["current_snapshot"])

    decision = snapshot["decision"]
    if binding["dispatch_id"] is not None:
        if decision == "require_grant":
            return _decision("recheck", [*reasons, "existing_dispatch_requires_revalidation"], version, mode,
                             lane=lane, evidence_required=["current_snapshot_bound_to_existing_dispatch"])
        if binding["original_policy_version"] != version:
            reasons.append("existing_dispatch_evaluated_under_current_policy")

    details: dict[str, Any] = {"lane": lane}
    if decision == "require_grant":
        details["evidence_required"] = ["candidate_grant"]
    elif decision == "recheck":
        details["evidence_required"] = ["current_snapshot"]
    elif decision == "allow" and stage in ("recommend", "dispatch"):
        details["reviewer_id"] = binding["reviewer"]["id"]
        if snapshot.get("new_authorization_id") is not None:
            details["new_authorization_id"] = snapshot["new_authorization_id"]
    return _decision(decision, [*reasons, f"{lane}_{decision}"], version, mode, **details)
