"""替代审查的强化验证计划和核收证据。仅供 review_grant 使用，无持久化。

服务端从风险清单生成 positive、negative 和每个 risk:<标识>，plan 逐项给出验证方法。
review 来自派工对应的独立审查记录，含 dispatch_id、grant_id、candidate_hash、
reviewer_id、verdict=pass、completed_ms 和 checks。checks 以计划项为键，每项含
method（与计划一致）、passed=true、observed（实测结果）、ref（可追溯的证据定位符）。
negative 的 passed 表示观察到了预期拒绝。调用方必须先核验来源、附件归属及其内容，
不能把 Worker 提交的布尔值、链接或自报模型直接当作服务端事实。

formal_run 是已有正式流水线的当前有效记录，含 id、candidate_hash、trial=false、
passed=true、finished_ms。candidate_hash 由适配层根据运行时快照重算，不能用当前值回填。
"""

from collections.abc import Mapping
from typing import Any

type Facts = Mapping[str, Any]


class Invalid(ValueError):
    """校验失败，reason 为可序列化原因码。"""

    def __init__(self, reason: str, decision: str = "deny"):
        super().__init__(reason)
        self.decision = decision


def text(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def milliseconds(value: object) -> bool:
    return type(value) is int and value >= 0


def requirements(risks: object) -> list[str]:
    if not isinstance(risks, list) or not risks or not all(map(text, risks)) or len(set(risks)) != len(risks):
        raise Invalid("invalid_risk_ids")
    return ["positive", "negative", *(f"risk:{key}" for key in sorted(risks))]


def validate_plan(plan: object, required: list[str]) -> dict[str, str]:
    if not isinstance(plan, Mapping) or set(plan) != set(required) or not all(map(text, plan.values())):
        raise Invalid("incomplete_plan")
    if plan["positive"] == plan["negative"]:
        raise Invalid("indistinct_checks")
    return {key: plan[key] for key in required}


def validate_review(review: object, grant: Facts, now: int) -> None:
    """核收和关闭都按原计划逐项核验，审查者和实测模型另由派工记录交叉核对。"""
    if not isinstance(review, Mapping) or review.get("verdict") != "pass":
        raise Invalid("review_not_passed")
    if (
        review.get("dispatch_id") != grant["dispatch_id"]
        or review.get("grant_id") != grant["id"]
        or review.get("candidate_hash") != grant["candidate_hash"]
        or review.get("reviewer_id") != grant["candidate"]["reviewer"]["id"]
    ):
        raise Invalid("review_mismatch", "recheck")
    completed = review.get("completed_ms")
    if not milliseconds(completed) or not grant["consumed_ms"] <= completed <= now:
        raise Invalid("invalid_review_time")

    checks = review.get("checks")
    if not isinstance(checks, Mapping) or set(checks) != set(grant["plan"]):
        raise Invalid("incomplete_evidence")
    refs = set()
    for key, method in grant["plan"].items():
        item = checks[key]
        if (
            not isinstance(item, Mapping)
            or item.get("method") != method
            or item.get("passed") is not True
            or not text(item.get("observed"))
            or not text(item.get("ref"))
            or item["ref"] in refs
        ):
            raise Invalid(f"invalid_evidence:{key}")
        refs.add(item["ref"])


def validate_formal(run: object, grant: Facts, now: int) -> None:
    if (
        not isinstance(run, Mapping)
        or not text(run.get("id"))
        or run.get("trial") is not False
        or run.get("passed") is not True
        or run.get("candidate_hash") != grant["candidate_hash"]
    ):
        raise Invalid("formal_run_required")
    finished = run.get("finished_ms")
    if not milliseconds(finished) or not grant["accepted_ms"] <= finished <= now:
        raise Invalid("invalid_formal_time")
