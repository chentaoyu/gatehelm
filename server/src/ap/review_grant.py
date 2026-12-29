"""普通高风险任务的一次性替代审查。纯函数 check(context)，不读库、不签发凭证。

输入为 JSON 对象，由服务端在同一事务内构造，绝不能从请求反序列化整个 context。
仅适配层能确认主会话租约、风险和强制规则（含交付时锁定规则）、完整实现历史、
当前候选资格与可用性、派工归属、实际模型、证据来源和正式测试有效性。哈希仅作
关联与一致性检查，不证明来源。此入口只决定替代审查这一步，不替代原有其他门禁。

各阶段都传 stage、now_ms、project、task、commit、requirements_hash、tests_hash、
policy_version、risk=high、mode=ordinary、generation（正整数，返修、改要求或重开
均递增，即使内容相同）、risk_ids（非空风险标识列表）、builders、reviewer。
身份仅取 {id, family, model}，使用稳定主体标识和已解析别名的规范值。builders 按
参与者及每个实际模型逐一列出，reviewer 为平台选定的审查者及预期模型。
必传 builders_complete、identities_verified、reviewer_eligible 为真，
force_cross_family、has_test_cases、has_qualified_cross_family 为假。
grant、dispatch 均必传，由服务端从现有记录投影下述返回字段，确认不存在才传 null。

阶段与 effect（只有 decision=allow 可执行，reuse 仅返回原结果，严禁再次派出）：
* issue 由已鉴权的 actor={role:"main", id:...} 提供 reason、expires_ms、
  grant_id（服务端唯一且重试稳定）和 plan（见 review_evidence）。保存返回的 grant。
* dispatch 提供预分配的 dispatch_id。一次性写回 grant 和返回的 dispatch 关联字段，
  派出只能使用锁定的 reviewer。无裁决时返回 require_grant 及所需计划项。
* accept 提供 dispatch_id、原派工加 actual_models（完整实测列表）及 review
  （见 review_evidence）。核收同时保存返回的 grant、dispatch 与原始审查证据。
* close 传入同一套已核收记录和 formal_run，重新验证后方可继续原有关闭流程。
所有时刻是毫秒整数，有效区间 [issued_ms, expires_ms)。策略或事实过期时重新裁决。

原子性约定：调用方按任务串行化，锁内重读最新事实，按原状态、代次和 grant_id
条件更新，确保一份裁决只对应一个派工号，派工号也不能复用。关联记录与状态同事务
提交后再启动 Worker。竞争失败、响应丢失或重启时按原号重读双方记录重放原阶段，
reuse 不启动进程。单边记录、重复关联或启动结果不明须冻结并核对实际派工，不能
把已消费裁决恢复成未使用。返修或作废保留历史并推进代次，新裁决用新号。
"""

import hashlib
import json
from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from .review_evidence import (
    Facts,
    Invalid,
    milliseconds,
    requirements,
    text,
    validate_formal,
    validate_plan,
    validate_review,
)

type Record = dict[str, Any]


def _digest(record: Facts) -> str:
    encoded = json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _identity(who: object) -> dict[str, str]:
    if not isinstance(who, Mapping) or set(who) != {"id", "family", "model"}:
        raise Invalid("missing_identity")
    result = {}
    for key in ("id", "family", "model"):
        value = who.get(key)
        if not text(value) or value.casefold() in ("unknown", "default", "未知", "默认", "未提供"):
            raise Invalid(f"invalid_identity:{key}")
        result[key] = value
    return result


def _candidate(c: Facts) -> Record:
    keys = ("project", "task", "commit", "requirements_hash", "tests_hash", "policy_version", "risk", "mode")
    candidate = {key: c.get(key) for key in keys}
    if not all(map(text, candidate.values())):
        raise Invalid("missing_candidate")
    if c["risk"] != "high" or c["mode"] != "ordinary":
        raise Invalid("ineligible_task")
    if (
        c["project"].casefold() == "gatehelm"
        or c.get("force_cross_family") is not False
        or c.get("has_test_cases") is not False
    ):
        raise Invalid("cross_family_required")
    if c.get("has_qualified_cross_family") is not False:
        raise Invalid("cross_family_not_excluded")
    if c.get("reviewer_eligible") is not True or c.get("identities_verified") is not True:
        raise Invalid("unverified_reviewer_or_models")
    generation = c.get("generation")
    if type(generation) is not int or generation < 1:
        raise Invalid("invalid_generation")
    roster = c.get("builders")
    if c.get("builders_complete") is not True or not isinstance(roster, list) or not roster:
        raise Invalid("incomplete_builders")
    builders = sorted(map(_identity, roster), key=lambda b: (b["id"], b["family"], b["model"]))
    reviewer = _identity(c.get("reviewer"))
    families = {}
    seen = set()
    for builder in builders:
        model = builder["model"].casefold()
        pair = (builder["id"], model)
        if pair in seen:
            raise Invalid("duplicate_builder")
        seen.add(pair)
        if families.setdefault(model, builder["family"]) != builder["family"]:
            raise Invalid("conflicting_model_family")
        if builder["id"] == reviewer["id"] or model == reviewer["model"].casefold():
            raise Invalid("reviewer_not_independent")
    if reviewer["family"] not in families.values():
        raise Invalid("not_same_family")
    return dict(
        candidate,
        generation=generation,
        builders=builders,
        reviewer=reviewer,
        evidence_requirements=requirements(c.get("risk_ids")),
    )


def _issue(c: Facts, candidate: Record) -> Record:
    actor = c.get("actor")
    if not isinstance(actor, Mapping) or actor.get("role") != "main" or not text(actor.get("id")):
        raise Invalid("main_required")
    if not text(c.get("grant_id")) or not text(c.get("reason")):
        raise Invalid("missing_grant_id_or_reason")
    expires = c.get("expires_ms")
    if not milliseconds(expires) or expires <= c["now_ms"]:
        raise Invalid("invalid_expiry")
    plan = validate_plan(c.get("plan"), candidate["evidence_requirements"])
    grant = dict(
        id=c["grant_id"],
        issued_by=actor["id"],
        issuer_role="main",
        reason=c["reason"],
        issued_ms=c["now_ms"],
        expires_ms=expires,
        candidate=candidate,
        candidate_hash=_digest(candidate),
        plan=plan,
    )
    return dict(grant, grant_hash=_digest(grant), state="issued")


def _restore(c: Facts, candidate: Record) -> Record:
    """按原始签发字段重建不可变部分，不接受缺字段、未预期的状态或单边关联。"""
    grant = c["grant"]
    if not isinstance(grant, Mapping) or grant.get("issuer_role") != "main":
        raise Invalid("invalid_grant")
    issued = grant.get("issued_ms")
    expires = grant.get("expires_ms")
    if not milliseconds(issued) or not milliseconds(expires) or not issued <= c["now_ms"] < expires:
        raise Invalid("grant_out_of_time", "recheck")
    if grant.get("candidate_hash") != _digest(candidate) or grant.get("candidate") != candidate:
        raise Invalid("candidate_changed", "recheck")
    original = _issue(
        dict(
            actor={"id": grant.get("issued_by"), "role": grant["issuer_role"]},
            grant_id=grant.get("id"),
            reason=grant.get("reason"),
            now_ms=issued,
            expires_ms=expires,
            plan=grant.get("plan"),
        ),
        candidate,
    )
    state = grant.get("state")
    if state == "issued":
        if c["dispatch"] is not None:
            raise Invalid("orphan_dispatch", "recheck")
    elif state in ("consumed", "accepted"):
        consumed = grant.get("consumed_ms")
        if not milliseconds(consumed) or not issued <= consumed <= c["now_ms"] or not text(grant.get("dispatch_id")):
            raise Invalid("invalid_consumption", "recheck")
        original.update(state=state, dispatch_id=grant["dispatch_id"], consumed_ms=consumed)
        if state == "accepted":
            accepted = grant.get("accepted_ms")
            if (
                not milliseconds(accepted)
                or not consumed <= accepted <= c["now_ms"]
                or not text(grant.get("review_hash"))
            ):
                raise Invalid("invalid_acceptance", "recheck")
            original.update(accepted_ms=accepted, review_hash=grant["review_hash"])
    else:
        raise Invalid("invalid_grant_state", "recheck")
    if _digest(grant) != _digest(original):
        raise Invalid("grant_changed", "recheck")
    return original


def _dispatch(grant: Facts) -> Record:
    return dict(
        id=grant["dispatch_id"],
        kind="review",
        grant_id=grant["id"],
        grant_hash=grant["grant_hash"],
        reviewer=grant["candidate"]["reviewer"],
        bound_ms=grant["consumed_ms"],
        state="running",
    )


def _reconcile(c: Facts, grant: Record) -> Record:
    dispatch = c["dispatch"]
    expected = _dispatch(grant)
    if grant["state"] == "accepted":
        expected.update(state="accepted", review_hash=grant["review_hash"], accepted_ms=grant["accepted_ms"])
    if not isinstance(dispatch, Mapping):
        raise Invalid("dispatch_mismatch", "recheck")
    if grant["dispatch_id"] != c.get("dispatch_id"):
        raise Invalid("dispatch_replay", "recheck")
    if c["stage"] != "dispatch" or "actual_models" in dispatch:
        models = dispatch.get("actual_models")
        if not isinstance(models, list) or not models or any(m != expected["reviewer"]["model"] for m in models):
            raise Invalid("actual_model_mismatch", "recheck")
        expected["actual_models"] = models
    if _digest(dispatch) != _digest(expected):
        raise Invalid("dispatch_mismatch", "recheck")
    return expected


def _transition(c: Facts, candidate: Record) -> Record:
    stage = c["stage"]
    if c["grant"] is None:
        if c["dispatch"] is not None:
            raise Invalid("orphan_dispatch", "recheck")
        if stage != "issue":
            raise Invalid("missing_grant", "require_grant" if stage == "dispatch" else "recheck")
        return dict(effect="issue", grant=_issue(c, candidate))

    grant = _restore(c, candidate)
    if stage == "issue":
        retry = _issue({**c, "now_ms": grant["issued_ms"]}, candidate)
        if retry != grant:
            raise Invalid("grant_conflict", "recheck")
        return dict(effect="reuse", grant=grant)

    if grant["state"] == "issued":
        if stage != "dispatch" or not text(c.get("dispatch_id")):
            raise Invalid("dispatch_required")
        grant.update(state="consumed", dispatch_id=c["dispatch_id"], consumed_ms=c["now_ms"])
        return dict(effect="dispatch", grant=grant, dispatch=_dispatch(grant))

    dispatch = _reconcile(c, grant)
    if stage == "dispatch":
        if grant["state"] != "consumed":
            raise Invalid("dispatch_finished", "recheck")
        return dict(effect="reuse", grant=grant, dispatch=dispatch)

    review = c.get("review")
    validate_review(review, grant, grant.get("accepted_ms", c["now_ms"]))
    review_hash = _digest(review)
    if grant["state"] == "consumed":
        if stage != "accept":
            raise Invalid("acceptance_required")
        grant.update(state="accepted", review_hash=review_hash, accepted_ms=c["now_ms"])
        dispatch.update(state="accepted", review_hash=review_hash, accepted_ms=c["now_ms"])
        return dict(effect="accept", grant=grant, dispatch=dispatch)
    if grant["review_hash"] != review_hash:
        raise Invalid("review_changed", "recheck")
    if stage == "accept":
        return dict(effect="reuse", grant=grant, dispatch=dispatch)
    validate_formal(c.get("formal_run"), grant, c["now_ms"])
    return dict(effect="close", grant=grant, dispatch=dispatch)


def check(context: Facts) -> Record:
    """返回 decision、reasons、policy_version，已知时包含候选、计划要求和允许的操作。"""
    version = context.get("policy_version") if isinstance(context, Mapping) else None
    result = {"policy_version": version if text(version) else None}
    try:
        if not isinstance(context, Mapping) or context.get("stage") not in ("issue", "dispatch", "accept", "close"):
            raise Invalid("invalid_stage")
        if not milliseconds(context.get("now_ms")) or "grant" not in context or "dispatch" not in context:
            raise Invalid("missing_time_or_records")
        candidate = _candidate(context)
        result.update(
            candidate=candidate,
            candidate_hash=_digest(candidate),
            evidence_requirements=candidate["evidence_requirements"],
        )
        transition = _transition(context, candidate)
        return deepcopy(dict(result, decision="allow", reasons=[], **transition))
    except Invalid as error:
        return dict(result, decision=error.decision, reasons=[str(error)])
    except (TypeError, ValueError, RecursionError):
        return dict(result, decision="deny", reasons=["invalid_record"])
