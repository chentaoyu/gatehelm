"""审查资格。推荐、派出、登记和关闭共用同一判断。

闸舵普通交付要求独立派工，允许同型号。清单、迁移和其他项目沿用跨家族约束。
"""
import re
import subprocess
import tomllib
from typing import NamedTuple

from . import git as g
from .config import Refused, parse_config
from .db import Dispatch, Project, Task

RULE = "跨模型审查 v1"
GATEHELM = "gatehelm"
INDEPENDENT = "闸舵独立审查 v2"
MIGRATION = "闸舵迁移跨模型审查 v2"
GATEHELM_RULES = (INDEPENDENT, MIGRATION)
# 新增模型家族时在这里登记。认不出的名字一律按家族未知处理，不按工具猜
FAMILIES = {
    "claude": ("claude", "anthropic", "opus", "sonnet", "haiku", "fable"),
    "gpt": ("gpt", "chatgpt", "openai", "codex", r"o\d"),
    "gemini": ("gemini", "google"),
    "deepseek": ("deepseek",),
    "grok": ("grok", "xai"),
}
NAMES = {family: re.compile(rf"(?:^|[\s/.:_-])(?:{'|'.join(names)})(?![a-z])") for family, names in FAMILIES.items()}


class Who(NamedTuple):
    """还没有派工记录的候选，字段与 Dispatch 同名。"""
    tool: str
    model: str
    family: str = ""
    usage: dict | None = None
    n: int | None = None


# ---------- 哪些项目适用 ----------

def _main_package(p: Project) -> str | None:
    """主线上的包名。只读登记的原仓库，任务分支改不了。换项目编号重新导入也能认出。"""
    try:
        return tomllib.loads(g.git(p.path, "show", f"refs/heads/{p.branch}:server/pyproject.toml")).get("project", {}).get("name")
    except (Refused, OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        return None


def _declared(p: Project) -> bool:
    """只认主会话已确认的配置原文，不读工作树或待确认的配置。"""
    try:
        return parse_config(p.config or "").get("review_policy") == "cross_family"
    except Refused:
        return False


# 依据都来自平台登记的项目，不看工具名和自报内容。内置依据不能用项目配置关掉，其他项目可在配置里写 review_policy: cross_family 加入
SOURCES = (
    ("项目编号", lambda p: p.id == GATEHELM),
    ("已确认的项目配置", _declared),
    ("主线包名", lambda p: _main_package(p) == GATEHELM),
)


def _gatehelm_rule(p: Project, t: Task) -> str:
    """锁定实际改动的迁移文件。交付时新记录尚未写入，返修不能沿用上次的提交。"""
    if t.status not in ("running", "review", "accept"):
        return INDEPENDENT
    commit = g.git(g.worktree(t.id), "rev-parse", "HEAD")
    if t.status != "running":
        if commit != (t.delivery or {}).get("commit"):
            raise Refused("审查工作目录不是交付提交，请核实后重新审查")
        if (t.delivery or {}).get("reviewPolicy") == MIGRATION:
            return MIGRATION
    from .deploy_gates import touched

    paths = ["server/src/ap/migrations/versions/**"]
    for env in (parse_config(p.config or "").get("environments") or {}).values():
        paths.extend((env.get("migrate") or {}).get("paths", []))
    return MIGRATION if touched(p.id, t.base, commit, paths) else INDEPENDENT


def rule_for(p: Project, t: Task) -> str | None:
    """命中时返回规则名、版本和依据，写进派工、日志和拒绝原因。"""
    # 交付时锁定的强制规则不会因原仓库暂时不可读、改名或配置变化而失效。
    saved = (t.delivery or {}).get("reviewPolicy")
    if p.id == GATEHELM and t.status not in ("done", "archived", "cancelled"):
        if not saved or saved in (*GATEHELM_RULES, RULE, f"{RULE}（依据项目编号）"):
            return _gatehelm_rule(p, t)
    if saved:
        return saved
    return next((f"{RULE}（依据{source}）" for source, match in SOURCES if match(p)), None)


# ---------- 模型家族 ----------

def named(text: str | None) -> str:
    """从模型名或家族名认家族，认不出或同时像两家时返回空。"""
    value = (text or "").strip().lower()
    found = [family for family, name in NAMES.items() if name.search(value)]
    if len(found) != 1:
        return ""
    # 支持供应商/模型、工具:模型等前缀，不把未知模型后缀里的家族名当作证明。
    return found[0] if NAMES[found[0]].match(re.split(r"[/:]", value)[-1]) else ""


def identify(who: Dispatch | Who) -> tuple[str, str | None]:
    """返回 (家族, 问题)。对照登记的模型、声明的家族和平台从会话采集到的实际模型。"""
    known = named(who.model)
    actual = {named(m) for m in (who.usage or {}).get("models") or []}
    label = f"D-{who.n} " if who.n else ""
    if "" in actual or (not known and not actual):
        fix = f"用 ap worker D-{who.n} 采集实际模型后重试" if who.n else "用 --model 写明完整模型名"
        source = "采集到的模型" if "" in actual else f"{who.tool} · {who.model or '未提供'}"
        return "", f"{label}家族未知（{source}），{fix}"
    declared = named(who.family) or (who.family or "").strip().lower()
    if len(seen := actual | {x for x in (known, declared) if x}) > 1:
        real = f"，实际使用 {'、'.join(sorted(actual))}" if actual else ""
        return "", f"{label}家族不一致：模型 {who.model or '未提供'}，声明 {declared or '未提供'}{real}"
    return seen.pop(), None


def builder_families(ds: list[Dispatch]) -> set[str]:
    return {d.family for d in ds if d.kind != "审查" and d.outcome != "未启动"}


def builders(ds: list[Dispatch]) -> tuple[set[str], list[str]]:
    """全部实际参与实现的家族，以及认不清的派工。没启动的不算。"""
    families, problems = set(), []
    for d in ds:
        if d.kind == "审查" or d.outcome == "未启动":
            continue
        family, problem = identify(d)
        if problem:
            problems.append(f"实现者 {problem}")
        else:
            families.add(family)
    return families, problems if families or problems else ["没有实现派工，无法确认实现者的家族"]


# ---------- 资格判断 ----------

def _independence(t: Task, ds: list[Dispatch], who: Dispatch | Who) -> list[str]:
    """推荐时还没有审查派工。核收和关闭时核对执行器编号，以及返修后的派工顺序。"""
    qa = who if isinstance(who, Dispatch) else None
    if qa and (qa.kind != "审查" or qa.task != t.id or not qa.n or qa not in ds
               or qa.outcome == "未启动" or not (qa.ref or "").strip()):
        return ["没有可核实的本任务审查派工或执行器编号"]
    for d in ds:
        if d.kind == "审查" or d.outcome == "未启动":
            continue
        if d.task != t.id or not d.n or d.state != "finished" or not (d.ref or "").strip():
            return [f"实现派工 D-{d.n} 缺少可核实的执行身份"]
        if qa:
            if qa.n <= d.n:
                return [f"须在实现派工 D-{d.n} 之后另派审查"]
            if qa.ref.strip() == d.ref.strip() or (qa.token_hash and qa.token_hash == d.token_hash):
                return [f"审查与实现派工 D-{d.n} 使用同一执行身份"]
    return []


def _allow_same_family(rule: str | None, t: Task) -> bool:
    return t.project == GATEHELM and rule == INDEPENDENT and not (t.delivery or {}).get("testCases")


def objections(rule: str | None, t: Task, ds: list[Dispatch], who: Dispatch | Who) -> list[str]:
    """不能审查的理由，空列表表示合格。"""
    if not rule:
        strict = t.risk == "high" or (t.delivery or {}).get("testCases")
        return [f"实现者使用 {who.family}"] if strict and who.family in builder_families(ds) else []
    families, out = builders(ds)
    family, problem = identify(who)
    if problem:
        return [*out, f"审查者 {problem}"]
    if rule in GATEHELM_RULES:
        out.extend(_independence(t, ds, who))
        if _allow_same_family(rule, t):
            return out
    return [*out, f"审查者与实现者同族（{family}）"] if family in families else out


def advice(task: str, ds: list[Dispatch]) -> str:
    families, problems = builders(ds)
    if problems:
        return "先核实实现派工并补采模型。仍无法确认或家族冲突时，保留原记录并用明确模型另建任务重新实现"
    return f"换用 {'、'.join(sorted(families))} 以外的模型：ap dispatch {task} --review --auto，或用 --agent 和 --model 指定"


def check_reviewer(rule: str | None, t: Task, ds: list[Dispatch], who: Dispatch | Who) -> None:
    if not (why := objections(rule, t, ds, who)):
        return
    if not rule:
        raise Refused("高风险任务或附清单的交付须由不同模型家族审查", why)
    independent = _allow_same_family(rule, t)
    recovery = f"核实派工身份后另派独立会话：ap dispatch {t.id} --review --auto" if independent else advice(t.id, ds)
    if isinstance(who, Dispatch) and who.state == "running":
        recovery = f"主会话先核实 D-{who.n}，确认已停止后用 ap worker D-{who.n} --ended 原因 登记。{recovery}"
    message = "审查须由独立 Worker 完成" if independent else "审查须由不同模型家族完成"
    raise Refused(message, [*why, f"适用规则：{rule}"], recovery)


def check_builder(rule: str | None, who: Who) -> str:
    """实现者认不清，交付后就没人能审查，所以派工前先拦下。"""
    if not rule:
        return who.family
    family, problem = identify(who)
    if problem:
        raise Refused("不能派工，实现者的模型家族不明确", [problem, f"适用规则：{rule}"], "用 --model 写明与声明一致的完整模型名")
    return family


def check_verdict(rule: str | None, t: Task, ds: list[Dispatch], mine: Dispatch | None, exempt: str | None) -> None:
    """命中规则的项目每次核收都要核对，其余项目只在通过时核对。"""
    if exempt or not mine or mine.kind != "审查" or mine.task != t.id or mine.state != "running":
        if rule:
            required = "独立 Worker" if _allow_same_family(rule, t) else "另一家模型"
            raise Refused(f"审查须由平台派出的{required}完成，不能豁免或自行登记", [f"适用规则：{rule}"], f"ap dispatch {t.id} --review --auto")
        if (t.delivery or {}).get("testCases"):
            raise Refused("附清单的交付必须由独立异构审查 Worker 核对，不能豁免")
    if mine:
        check_reviewer(rule, t, ds, mine)
        if rule in GATEHELM_RULES:
            # 与核收同事务保存实际适用的版本，统计不必根据当前项目配置重判历史。
            t.delivery = {**t.delivery, "reviewPolicy": rule}


def review_gap(ds: list[Dispatch], t: Task) -> list[str]:
    """普通项目的关闭条件。计分和耗时统计也用它看历史任务，不按新规则追溯。"""
    saved = (t.delivery or {}).get("reviewPolicy")
    if t.project == GATEHELM and saved in GATEHELM_RULES:
        return close_gap(saved, ds, t)
    reviews = [d for d in ds if d.kind == "审查" and d.outcome == "已核收"]
    if t.risk == "high" or (t.delivery or {}).get("testCases"):
        return [] if any(not objections(None, t, ds, d) for d in reviews) else [("高风险任务" if t.risk == "high" else "附清单的交付") + "缺少不同模型家族的审查"]
    if reviews or (t.risk == "low" and t.exempt):
        return []
    return ["没有审查，也没写豁免理由" if t.risk == "low" else "缺少独立审查"]


def close_gap(rule: str | None, ds: list[Dispatch], t: Task) -> list[str]:
    """关闭时重新核对。命中规则的项目只认锁定当前测试的那次平台审查，之前要求返修的审查不算。"""
    if not rule:
        return review_gap(ds, t)
    review = t.test_review or {}
    if rule in GATEHELM_RULES:
        if t.exempt or not review.get("commit") or review["commit"] != (t.delivery or {}).get("commit"):
            return ["缺少当前提交的独立审查"]
        if (t.delivery or {}).get("reviewPolicy") in GATEHELM_RULES and "dispatch" not in review:
            return ["审查记录缺少派工编号"]
        if t.verified and (t.verified.get("hash") != review.get("hash") or t.verified.get("commit") != review["commit"]):
            return ["验证与审查的提交或测试摘要不一致"]
    # 旧版尚未关闭的交付没有结构化派工号，按当时的完整登记格式核对。
    qa = next((d for d in ds if d.kind == "审查" and d.state == "finished" and d.outcome == "已核收"
               and d.tests_hash and d.tests_hash == review.get("hash")
               and (review["dispatch"] == d.n if "dispatch" in review else review.get("by") == f"{d.tool} · D-{d.n}")), None)
    why = objections(rule, t, ds, qa) if qa else ["没有平台派出并通过的审查"]
    if rule in GATEHELM_RULES:
        if qa and review.get("by") != f"{qa.tool} · D-{qa.n}":
            why.append("审查登记与派工不一致")
        return [f"缺少合格的独立审查：{'；'.join(why)}。适用规则：{rule}"] if why else []
    return [f"缺少合格的跨模型审查：{'；'.join(why)}。适用规则：{rule}。{advice(t.id, ds)}"] if why else []
