"""一次派工一次决策。候选在服务端计算，成功随派工提交，拒绝在原事务回滚后单独记录。"""
from dataclasses import dataclass, field

from . import review_policy, routing
from .config import Refused
from .core import dispatches, get
from .db import Event, Task, WriteTimeout, now, read, tx
from .dispatch_quota import Snapshot, snapshot

TOOLS = {"claude": "Claude", "codex": "Codex", "antigravity": "Antigravity"}
DEFAULTS = ("", "默认", "未提供")


def clean(value, limit=200):
    from .report import _clean

    # 只对明确选取的短字段做脱敏，不把异常上下文、任务书或执行器响应作为理由。
    return " ".join(_clean(value).split())[:limit] if value else None


def _safe(value):
    if isinstance(value, dict):
        return {k: clean(v, 300) if k == "legacyReason" else _safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_safe(v) for v in value]
    return clean(value) if isinstance(value, str) else value


# 0014 的任务已经有派工记录 JSON，基线不再消费它。沿用同一数据库版本，
# 与原操作共用串行写事务。D / E 号来自数据库，启动与审查另占新键，不改快照或事件。
AUDIT = "dispatchAuditV1"


def entries(t):
    if t is None or t.approval is None:
        return {}
    if not isinstance(t.approval, dict) or not isinstance(t.approval.get(AUDIT, {}), dict):
        raise Refused("派工记录格式异常，已保留原数据，请核实")
    return t.approval.get(AUDIT, {})


def _append(t, key, value):
    records = entries(t)
    if key in records:
        raise Refused(f"派工记录 {key} 已存在，不能覆盖")
    t.approval = {**(t.approval or {}), AUDIT: {**records, key: value}}


@dataclass
class Request:
    tool: str
    model: str
    family: str
    pool: str
    effort: str
    role: str
    route_reason: str
    retry_of: str | None
    auto: bool
    manual: bool
    reason: str | None
    quota_waived: str | None
    review: bool
    quota: Snapshot = field(init=False)
    trace: dict = field(default_factory=dict, init=False)

    def perform(self, create, actor, task, quota_pools, quota_at, quota_failed):
        with read() as s:
            pid = get(s, Task, task, "任务").project
        if (self.manual and not self.auto) or self.quota_waived is not None:
            self.quota = Snapshot("none", None, [], "directory" if self.manual else "waived")
        else:
            # 旧派工不传窗口，由本机重新查询。仅旧只读试算允许无时间的窗口。
            self.quota = snapshot(quota_pools, quota_at if quota_pools is None else quota_at or 0, quota_failed)
        try:
            with read() as s:
                self.choose(s, get(s, Task, task, "任务"))
            return create(actor, task, self)
        except WriteTimeout:
            raise
        except Refused as exc:
            # 门禁缺项只取已知的检查原因，不持久化 git 的输出或业务正文。
            detail = exc.missing[:5] if exc.message == "不能派工" else []
            message = exc.message.removeprefix("没有派工：")
            if message.startswith("Git 操作失败："):
                message = "Git 操作失败"
            reason = clean("；".join([message, *detail]))
            with tx(bounded=True) as s:
                event = Event(project=pid, task=task, time=now(), actor="门禁", category="管理", source="observed",
                              text=f"拒绝派工：{reason}")
                s.add(event)
                s.flush()
                _append(get(s, Task, task, "任务"), f"E-{event.seq}",
                        _safe({**self.trace, "result": "rejected", "rejection": reason}))
            raise

    def record(self, t, d):
        _append(t, f"D-{d.n}", _safe(self.trace))

    def receipt(self, d):
        return {**(self.trace["selected"] or {}), "route_reason": d.route_reason}

    def choose(self, s, t):
        """建目录前预检，写入时按最新策略、模型目录及审查资格重新选择。"""
        from .workers import model_family

        ds = dispatches(s, t.id)
        previous = ds[-1] if ds else None
        override = None if self.model in DEFAULTS else self.model
        mode = "directory" if self.manual else "auto" if self.auto else "specified"
        self.trace = {
            "mode": mode, "kind": "审查" if self.review else "返修" if previous else "实现",
            "previousDispatch": f"D-{previous.n}" if previous else None, "retryOf": self.retry_of,
            "requested": {"agent": self.tool.lower() or None, "model": override, "effort": self.effort or None,
                          "pool": self.pool or None, "family": self.family or None},
            "manualReason": clean(self.reason), "quotaWaived": clean(self.quota_waived),
            "legacyReason": clean(self.route_reason, 300), "selected": None,
        }
        if self.auto and override:
            # 原推荐与覆盖后的可行候选分开。覆盖后的池仍须独立通过全部硬条件。
            baseline = {}
            try:
                routing.recommend(s, t.id, review=self.review, role=self.role, quota=self.quota, trace=baseline)
            except Refused:
                pass
            self.trace["beforeOverride"] = baseline.get("recommendation")
        try:
            rec = routing.recommend(s, t.id, review=self.review, role=self.role, quota=self.quota,
                                    override=override if self.auto else None, trace=self.trace)
        except Refused as exc:
            self.trace["recommendationError"] = exc.message
            # 不能确定审查规则时须保留门禁拒绝，只有普通候选落空可以继续核对手选。
            if self.auto or "reviewPolicy" not in self.trace:
                self.trace.setdefault("reviewPolicy", None)
                raise
            rec = None
        if self.reason is not None and not self.reason.strip():
            raise Refused("手选理由不能为空")
        if self.manual and self.review:
            raise Refused("仅建目录不能独立审查")
        if self.quota_waived is not None and (self.auto or self.manual or not self.quota_waived.strip()):
            raise Refused("跳过额度检查仅用于指定执行器，须写明原因")
        if self.auto and self.tool:
            raise Refused("自动派工不能同时指定执行器")
        agent = rec["agent"] if self.auto else self.tool.lower()
        model = rec["model"] if self.auto else self.model
        effort = self.effort or (rec["effort"] if self.auto else "")
        if agent not in TOOLS:
            raise Refused("未知执行器")
        pool = routing.pool_of(agent, model)
        self.trace["targetPool"] = pool
        if self.pool and self.pool != pool:
            raise Refused("指定额度池与最终执行器和模型不一致")
        if any(len(x) > 128 or clean(x) != x for x in (model, effort, self.role, self.family) if x):
            raise Refused("模型、家族、角色或推理强度格式不正确")
        routing.require_model(s, agent, model, pool, t.risk)
        rule = self.trace["reviewPolicy"]
        family = review_policy.named(model) or ("" if rule else model_family(agent, model))
        if self.family and family and (review_policy.named(self.family) or self.family) != family:
            raise Refused("指定家族与最终模型不一致")
        who = review_policy.Who(agent, model, self.family or family)
        if self.review:
            review_policy.check_reviewer(rule, t, ds, who)
        else:
            review_policy.check_builder(rule, who)
        target = next(e for e in self.trace["candidates"] if e["pool"] == pool)
        if target["paused"] or not (self.manual or self.quota_waived):
            if bad := routing.quota_failure(pool, self.trace["candidates"]):
                raise Refused(f"没有派工：{bad[0]}", bad[1], "换一个执行器或模型，或用 ap pool list 检查额度池")
        if not self.manual:
            self.trace["selected"] = {"agent": agent, "model": model if model not in DEFAULTS else None, "family": family,
                                      "effort": effort or None, "pool": pool}
        why = rec["reason"] if self.auto else clean(self.route_reason, 300)
        if not self.auto and self.trace["manualReason"]:
            why = f"手动指定，{self.trace['manualReason']}"
        if rule and self.review:
            why = " · ".join(x for x in ((why or "").removesuffix(f" · {rule}")[:200], rule) if x)
        return dict(tool=TOOLS[agent], model=model, family=family, pool=None if self.manual else pool,
                    effort=effort or None, role=self.role or None, route_reason=clean(why, 300))


def _start_quota(decision, pool):
    saved = decision["quota"]
    windows = [{"name": pool, "windows": c["windows"]} for c in decision["candidates"] if c["pool"] == pool]
    error = saved["status"] if saved["status"] in ("waived", "directory") else None
    return Snapshot(saved["source"], saved["at"], windows, error)


def check_start(s, t, d, waiver):
    """每次发放请求各自核验。拒绝与对应事件一起提交，不更改已发放的身份。"""
    from .workers import START_UNKNOWN

    key = f"D-{d.n}"
    decision = entries(t).get(key)
    when = None
    pool = None
    quota = _start_quota(decision, d.pool) if decision else None
    check = "state"
    try:
        if d.state != "running" or d.ref:
            raise Refused("这次派工已经启动或结束")
        if decision:  # 升级前派工没有快照，不补造历史
            check = "mode"
            if decision["mode"] == "directory":
                raise Refused("仅建目录的派工不能启动 Worker")
            check = "model"
            routing.require_model(s, d.tool.lower(), d.model, d.pool, t.risk)
            check = "quota"
            when = now()
            if decision["quotaWaived"]:
                pool = routing.policies(s)[d.pool]
                if pool["paused"]:
                    raise Refused(f"{d.pool} 已暂停")
            else:
                evaluations = quota.evaluate(s, when)
                pool = next(e for e in evaluations if e["pool"] == d.pool)
                if bad := routing.quota_failure(d.pool, evaluations):
                    raise Refused(bad[0])
        check = "waiver"
        if waiver is not None and not waiver.strip():
            raise Refused("跳过额度检查须写明原因")
        check = "issued"
        if d.action == START_UNKNOWN:
            raise Refused("这次派工已发放任务书，请先核实启动结果", next=f"ap worker {key}")
    except Refused as exc:
        when = now() if when is None else when
        reason = clean(exc.message)
        event = Event(project=t.project, task=t.id, time=when, actor="门禁", category="管理", source="observed",
                      text=f"拒绝派工 {key} 发放前核验：{reason}")
        s.add(event)
        s.flush()
        _append(t, f"{key}:prepare:E-{event.seq}", _safe({
            "dispatch": key, "phase": check, "stage": "prepare_worker", "evaluatedAt": when,
            "result": "rejected", "rejection": reason, "targetPool": d.pool,
            "pool": pool or routing.policies(s).get(d.pool), "quota": quota.describe(when) if quota else None,
        }))
        return exc


def prepare_rejected(t, d):
    return any(key.startswith(f"D-{d.n}:prepare:") for key in entries(t))


def launched(t, d, result, ref, undelivered):
    records = entries(t)
    key = f"D-{d.n}"
    if key not in records:
        return True
    if records[key]["mode"] == "directory" or d.outcome == "未启动" or (d.state != "running" and result == "failed"):
        return False
    first = records.get(f"{key}:launch")
    slot = "launch"
    if first:
        if first["result"] != "unknown" or result == "unknown" or f"{key}:launchVerification" in records:
            return False
        slot = "launchVerification"
    _append(t, f"{key}:{slot}", {
        "result": "undelivered" if undelivered and result == "failed" else result,
        "ref": ref, "at": now()})
    return True


def verify_running(t, d):
    """Orca 已用原引用查到正在运行。保留首次未知，只追加一次核实。"""
    key = f"D-{d.n}"
    records = entries(t)
    initial = records.get(f"{key}:launch")
    if not initial or initial["result"] != "unknown" or initial["ref"] != d.ref or f"{key}:launchVerification" in records:
        return
    _append(t, f"{key}:launchVerification", {"result": "started", "ref": clean(d.ref, 128), "at": now(), "source": "monitor",
                                            "liveness": "live", "state": "running"})
    d.action = "已启动"


def reviewed(t, d, verdict):
    key = f"D-{d.n}"
    if key in entries(t):
        _append(t, f"{key}:verdict", verdict)


def report_row(t, d):
    records = entries(t)
    key = f"D-{d.n}"
    if key not in records:
        return None
    trace = dict(records[key])
    for name in ("launch", "verdict"):
        if f"{key}:{name}" in records:
            trace[name] = records[f"{key}:{name}"]
    if verified := records.get(f"{key}:launchVerification"):
        trace.update(launchInitial=trace["launch"], launch=verified)
    observed = (d.usage or {}).get("models") or []
    launch = trace.get("launch") or {}
    executed = (trace["mode"] != "directory" and d.outcome != "未启动"
                and launch.get("result") not in ("undelivered", "failed")
                and (launch.get("result") == "started" or bool(observed)))
    return {**trace, "dispatch": f"D-{d.n}", "result": {
        "state": d.state, "outcome": d.outcome, "startedAt": d.started_at, "finishedAt": d.finished_at,
        "ref": clean(d.ref, 128), "problem": clean(d.problem), "tokens": d.tokens,
        "executor": d.tool if executed else None, "verdict": trace.get("verdict"),
        "observedModels": ([clean(m, 128) for m in observed[:16] if isinstance(m, str)] or None) if executed else None,
    }}
