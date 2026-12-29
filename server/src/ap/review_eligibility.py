"""闸舵 macOS 审查资格纯函数。由调用方从平台可信记录构造整个 context，禁止透传 Worker 自报值。

evaluate(context) 接收 JSON 映射。每次传入当前事实，不沿用预测、授权或上次选择。

* project 固定 gatehelm；task、commit（预测时为基线）、requirements_hash、policy_version
  为非空字符串。risk 为 low/medium/high，role 为审查所需角色（通常 qa），now_ms 为非负整数。
  mode 默认 strict，另有 shadow（严格执行，另给分级试算）、tiered。change_types 是完整列表，
  普通变更用 []，可叠加 new_cases、migration、review_policy，未知类别要求补查。
* phase 为 predict 或 review。builders 是完整的实现、返修记录列表，kind 为 build/fix，
  started 必须为布尔值，未启动跳过。已启动者必须有身份与采集的 actual_model。
  predict 额外要求 planned_builder 身份。review 必须有实际参与者，忽略计划。
* 身份字段为 trusted=true、model、session（规范会话 ID，预测时为独立会话的预留标识），
  可选 family 与 actual_model 必须一致。一次派工有多份参与记录时逐条传入。
* snapshot 为同一次可信快照，含 trusted=true、observed_ms、expires_ms（毫秒，左闭右开）、
  complete（候选目录是否完整）、catalog（规范模型名到别名列表，含实现者；规范名用来查找和展示，
  参与者及能力约束按家族、型号线和基础版本核对。忽略大小写，连字符、下划线、小数点和空白等价。
  型号前按工具、供应商、家族的顺序各至多出现一次，各位可以省略。允许工具加供应商加家族，
  例如 antigravity:anthropic/claude-opus-5-8，也允许匹配的供应商加家族或任一单独前缀。
  冒号、斜线及正文分隔符两侧的词一起按顺序检查。同名的 claude 仅在第一个明确命名空间占工具位，
  正文中的 claude 占家族位，例如 claude:claude-opus-5-8。各位置须有独立词义，归并后家族一致。
  局部名称异常时隔离该拼写及其未经核实的绑定。规范名和每条关联别名单独确定影响范围，再合并
  其型号线线索。命名空间破坏型号边界或无法限定影响范围时，依赖目录唯一性的短名须补采。
  登记和实采均应用同一规则，参与者身份不明时整项补采。凭完整身份
  独立核实的合格异族仍可入选。目录存疑时无法证明没有可用异族，不能据此回退或进入裁决。型号线及
  版本位置须有平台现有路由、兜底、轻模型或停用目录的依据，例如 opus-5-7 与 gpt-6.3-astra。
  前缀位置多出的数字属于局部拼写问题。即使前缀异常或所属规范名损坏，可辨认的真实版本和日期
  仍须通过整份快照的格式门禁，去掉异常前缀后的线索仅用于格式检查。数字在该型号线支持的位置
  组成版本，各段为一至四位十进制数字，多位段无前导零。后置版本的
  首段数字也可紧接型号线。可在首段前加一次明确的 v 标记，例如 opus-v5-7 或 opus-v-5-7。
  已知型号线可在前置或后置版本的另一端确定版本范围。范围内按词位顺序诊断数字和标记，
  进入版本范围后，夹入的前缀词或未知词不能移动起点或遮蔽已明确的格式错误。格式诊断不会核实身份。
  前置版本后的同家族型号线即使附有错位标记，仍保留原版本范围供检查。
  重复或夹入的家族、供应商、型号线及版本内的其他词要求补采。
  优先从末尾识别一枚以分隔符引出的完整日历日期（YYYYMMDD 或 YYYY-MM-DD），再核对基础身份。
  日期须占独立词位。紧贴已识别型号线的日期属于错位。明确标记后的完整 ISO 日期形数字在日后
  紧跟未知词时仍按错位诊断。未知词内部的数字不参与日期判定。
  多枚或位置异常返回 date_stamp_ambiguous，无效日历日期返回 alias_invalid，错误的 v 标记返回
  version_marker_invalid。无版本规范身份须已有平台依据，可凭同一基础身份的合法日期名直接回查。
  同线有版本和无版本同时登记时，两个身份均须有独立的平台型号依据。身份重复、版本数字串相同而
  分段不同、无法证实有版本和无版本为不同型号，均返回 catalog_identity_conflict。目录别名只指定
  目标。省略版本的同线短名（例如 opus）须在当前目录唯一，已有独立完整型号依据的缩写（例如
  g4n 对应 gemini-4-neon）须绑定该型号。裸发布通道、版本词、任意缩写或拼接词要求补采。内置
  规范身份及其合法日期名不能绑定其他基础型号，身份冲突无法证明异族不可用）、
  pools（池 ID 到 {available: bool}，已按全部适用额度窗口、暂停和下限算出）和 candidates。
  池可另附 observed_ms 和 expires_ms，须同时有效。快照或池的 error、conflict 表示采集异常、
  矛盾，未知可用性传 null，不能填 false。
  candidates 按同等条件下的推荐优先级排列，每项含身份、唯一 id、pool、roles（字符串列表，
  必须包括 qa 和任务角色）、independent、capable、available 三个布尔值，分别证明上下文隔离、
  通过当前能力与禁用检查、模型本身可用。模型与池的可用性分别核对。选择前按规范会话核对跨记录
  的身份、实采与独立性，区分会话证据冲突与一般不可用：同会话矛盾时阻断全部相关候选且不附带
  可信关系，未澄清前禁止推导同族回退或高风险裁决，同时保留对其他合格独立异族的正常选择。
* reviewer 缺省或 null 为自动，否则是完整候选集中的 id，手选不改变候选集。

仅顶层 decision=allow 可进入对应阶段下一步。deny 为排除，recheck 须补采或刷新，
require_grant 仅提示裁决并列出 evidence_required。返回 reasons、policy_version、约束来源 sources、
恢复条件 recovery、候选逐项结论 candidates 和选中的 reviewer（如有）。shadow 只供对账。
"""

from collections.abc import Mapping

from .review_candidates import (
    SESSION_CONFLICTS,
    Incomplete,
    Record,
    check_snapshot,
    index_models,
    inspect_candidates,
    participants,
    text,
    timestamp,
)
from .review_policy import GATEHELM

FORCED = ("new_cases", "migration", "review_policy")
RECOVERY = {
    "allow": [],
    "recheck": ["补齐可信身份、任务和候选信息，刷新无冲突的额度快照后重算"],
    "deny": ["按排除理由换用合格的独立审查者，或在异族模型恢复后重算"],
    "require_grant": ["提交当前任务、实现记录和完整候选快照供独立裁决，裁决前不可派工"],
}


def _validate(ctx: Record) -> None:
    for key in ("project", "task", "commit", "requirements_hash", "policy_version", "role"):
        if not text(ctx.get(key)):
            raise Incomplete(f"invalid_{key}")
    if ctx.get("phase") not in ("predict", "review") or not timestamp(ctx.get("now_ms")):
        raise Incomplete("invalid_phase_or_time")
    if ctx.get("risk") not in ("low", "medium", "high"):
        raise Incomplete("invalid_risk")
    if ctx.get("mode", "strict") not in ("strict", "shadow", "tiered"):
        raise Incomplete("invalid_mode")
    if ctx.get("reviewer") is not None and not text(ctx["reviewer"]):
        raise Incomplete("invalid_reviewer")
    changes = ctx.get("change_types")
    if not isinstance(changes, list) or any(change not in FORCED for change in changes):
        raise Incomplete("change_types_unknown")


def _result(decision: str, reasons: list[str], reviewer: str | None = None) -> dict:
    result = {"decision": decision, "reasons": reasons, "reviewer": reviewer, "recovery": list(RECOVERY[decision])}
    if decision == "require_grant":
        result["evidence_required"] = [
            "project",
            "task",
            "commit",
            "requirements_hash",
            "policy_version",
            "risk",
            "role",
            "phase",
            "change_types",
            "builders",
            "reviewer",
            "snapshot",
            "now_ms",
        ]
    return result


def _candidate_result(item: dict, required: bool, foreign: bool, uncertain: bool, risk: str) -> dict:
    def verdict(decision: str, *reasons: str) -> dict:
        return {**item, "decision": decision, "reasons": list(reasons)}

    if item["status"] != "ready":
        return verdict("recheck" if item["status"] == "unknown" else "deny", *item["reasons"])
    relation = item["relation"]
    if relation == "cross_family":
        return verdict("allow", relation)
    if required:
        return verdict("deny", "cross_family_required")
    if foreign:
        return verdict("deny", "cross_family_available")
    if uncertain:
        return verdict("recheck", "no_cross_family_unproven")
    if risk == "high":
        return verdict("require_grant", "high_risk_same_family")
    return verdict("allow", relation, "no_eligible_cross_family")


def _choose(rows: list[dict], reviewer: str | None, complete: bool) -> dict:
    if reviewer is not None:
        choice = next((row for row in rows if row["id"] == reviewer), None)
        if choice is None:
            return _result("deny" if complete else "recheck", ["reviewer_not_listed"])
    else:
        # 同为低风险兜底时优先不同模型，最后才允许同一模型的新会话。
        usable = [row for row in rows if row["decision"] in ("allow", "require_grant")]
        if not usable:
            unknown = not complete or any(row["decision"] == "recheck" for row in rows)
            return _result(
                "recheck" if unknown else "deny", ["no_verified_reviewer" if unknown else "no_eligible_reviewer"]
            )
        choice = min(usable, key=lambda row: row["relation"] == "same_model")
    selected = choice["id"] if choice["decision"] in ("allow", "require_grant") else None
    return _result(choice["decision"], choice["reasons"], selected)


def _decide(ctx: Record, facts: list[dict], mode: str) -> dict:
    forced = [change for change in FORCED if change in ctx["change_types"]]
    required = mode == "strict" or bool(forced)
    complete = ctx["snapshot"].get("complete") is True
    foreign = any(row["status"] == "ready" and row["relation"] == "cross_family" for row in facts)
    session_conflict = any(
        row["status"] == "unknown" and bool(SESSION_CONFLICTS & set(row["reasons"])) for row in facts
    )
    uncertain = (
        not complete
        or session_conflict
        or any(row["status"] == "unknown" and row.get("relation", "cross_family") == "cross_family" for row in facts)
    )
    rows = [_candidate_result(row, required, foreign, uncertain, ctx["risk"]) for row in facts]
    result = _choose(rows, ctx.get("reviewer"), complete)
    if result["decision"] == "require_grant" and ctx["phase"] == "predict":
        result["evidence_required"].append("planned_builder")
    return {
        **result,
        "sources": [mode, ctx["risk"], *forced],
        "candidates": rows,
        "cross_family": "available" if foreign else "unknown" if uncertain else "unavailable",
    }


def evaluate(context: Record) -> dict:
    """无时钟、数据库、网络、派工或输入写入。相同快照得出相同结论。"""
    ctx = context if isinstance(context, Mapping) else {}
    version = ctx.get("policy_version")
    result = {"policy_version": version if text(version) else None, "sources": ["context"], "candidates": []}
    try:
        _validate(ctx)
        if ctx["project"] != GATEHELM:
            return {**result, **_result("deny", ["outside_gatehelm"]), "recovery": ["沿用原项目审查规则"]}
        snapshot = ctx.get("snapshot")
        check_snapshot(snapshot, ctx["now_ms"])
        index = index_models(snapshot.get("catalog"))
        builders = participants(ctx, index)
        facts = inspect_candidates(ctx, index, builders)
        # 只有独立核实的异族可以在目录存疑时继续，不从残缺目录推导异族不可用。
        if index.catalog_issue and not any(
            item["status"] == "ready" and item["relation"] == "cross_family" for item in facts
        ):
            raise Incomplete(index.catalog_issue)
    except Incomplete as exc:
        return {**result, **_result("recheck", [str(exc)])}

    mode = ctx.get("mode", "strict")
    result.update(
        phase=ctx["phase"],
        builder_models=sorted(index.canonical[model] for model in builders.models),
        builder_families=sorted(builders.families),
    )
    result.update(_decide(ctx, facts, "strict" if mode == "shadow" else mode))
    if mode == "shadow":
        result["shadow"] = _decide(ctx, facts, "tiered")
    return result
