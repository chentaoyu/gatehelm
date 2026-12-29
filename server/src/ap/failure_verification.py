"""根据退出与测试证据分类。信息不足的步骤不能证明业务失败或验证成功。"""


def classify(spec: dict, code: int, counts: dict | None, error: Exception | None, external: bool) -> str:
    reason = getattr(error, "code", "")
    if code == 0:
        return "passed"
    if code == 124 or reason in ("replay_denied", "reservation_failed", "reservation_unconfirmed"):
        return "unknown"
    if reason in ("git_diff_failed", "non_ancestor_base", "invalid_commit_sha", "invalid_commit_object", "baseline_mismatch"):
        return "baseline"
    if reason.endswith("_mismatch") or reason in ("git_error", "incomplete_execution_gate"):
        return "environment"
    if error and getattr(error, "errno", None) in (12, 23, 24, 28):
        return "resource"
    if external:
        return "external"
    if code == 127 or spec["do"] == "checkout":
        return "environment"
    if spec.get("test"):
        if not counts or not counts["total"] or not (counts["passed"] or counts["failed"]):
            return "fixture"
        if counts.get("errors"):
            return "fixture"
        if counts["failed"]:
            return "assertion"
    return "environment" if error or code < 0 else "business"
