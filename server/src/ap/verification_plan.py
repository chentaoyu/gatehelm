"""验证计划：按风险和实际改动选档，排出要执行的步骤。"""
from .config import Refused, digest, file_matches


def _default_steps(cfg: dict) -> list[dict]:
    """全量默认档位：若 verify_profiles.full 已声明则按其去重选步，否则运行 verify 全部步骤。"""
    prof = (cfg.get("verify_profiles") or {}).get("full")
    if not prof:
        return cfg["verify"]
    wanted = set(prof["steps"])
    return [s for s in cfg["verify"] if s["name"] in wanted]


def select_profile(cfg: dict, task_risk: str, changed_files: set[str], requested: str | None = None, *, trial: bool = False) -> tuple[str, list[dict], str]:
    """按风险等级与实际改动路径选择验证档位：高风险强制全量，跨模块自动升档，只升不降；trial_only 档位仅试跑生效。"""
    profiles = cfg.get("verify_profiles") or {}
    full = _default_steps(cfg)
    if requested == "default":
        return "default", full, "显式要求全量默认档位"
    if task_risk == "high":
        if requested:
            raise Refused("高风险任务禁止降档，只能执行全量 default 档位", next="去掉 --profile 或改用 --profile default")
        return "default", full, "高风险任务强制全量默认档位"
    if requested:
        prof = profiles.get(requested)
        if not prof:
            usable = [n for n, p in profiles.items() if trial or not p.get("trial_only")]
            raise Refused(f"项目未定义验证档位：{requested}", next=f"可选：default{('、' + '、'.join(usable)) if usable else ''}")
        if prof.get("trial_only") and not trial:
            raise Refused(
                f"档位 {requested} 只用于试跑（trial_only），不能用于正式测试",
                next="去掉 --profile 按正式规则选档，或加 --trial 试跑",
            )
        if changed_files:
            outside = sorted(f for f in changed_files if not any(file_matches(f, pat) for pat in prof["match"]))
            if outside:
                raise Refused(f"改动超出档位 {requested} 允许范围，禁止降档", outside[:5], "改用 --profile default 运行全量验证")
        wanted = set(prof["steps"])
        return requested, [s for s in cfg["verify"] if s["name"] in wanted], f"显式选择档位 {requested}"
    if profiles and changed_files:
        candidates = [(name, prof) for name, prof in profiles.items() if name != "full" and (trial or not prof.get("trial_only"))]
        if trial:
            candidates = [x for x in candidates if x[1].get("trial_only")] + [x for x in candidates if not x[1].get("trial_only")]
        for name, prof in candidates:
            if all(any(file_matches(f, pat) for pat in prof["match"]) for f in changed_files):
                wanted = set(prof["steps"])
                return name, [s for s in cfg["verify"] if s["name"] in wanted], f"改动全部命中 {name}"
    reason = "没有文件变更" if not changed_files else "没有可用轻档位覆盖全部改动"
    return "default", full, f"{reason}，执行全量默认档位"


def guard_runtime(cfg: dict, project: str, base: str, sha: str, steps: list[dict]) -> list[dict]:
    """改动会进入某个服务的镜像时，只有卫生检查的档位不够，升回全量默认档。没写 paths 的服务视为包含全部文件。"""
    from .deploy_gates import touched
    if any(x.get("use") != "hygiene" for x in steps):
        return steps
    paths = [y for x in (cfg.get("services") or {}).values() for y in x.get("paths") or ["**"]]
    return _default_steps(cfg) if touched(project, base, sha, paths) else steps


def profile_hash(whole: str, cfg: dict, steps: list[dict]) -> str:
    """运行记录的配置摘要。全量档位沿用整份配置的摘要，其他档位带上实际步骤，两者不会相同。"""
    names = [x["name"] for x in steps]
    return whole if names == [x["name"] for x in _default_steps(cfg)] else digest(f"{whole}:{'|'.join(names)}".encode())


def plan(cfg: dict, verify_steps: list[dict] | None = None, base: str | None = None) -> list[dict]:
    selected = verify_steps if verify_steps is not None else cfg["verify"]
    uses = [s["use"] for s in selected if s.get("use") in ("pytest", "playwright")]
    steps = [{"name": "取出指定提交", "do": "checkout"}]
    if uses:
        steps.append({"name": "准备测试框架", "do": "toolkit", "uses": sorted(set(uses))})
    for s in selected:
        item = {**s, "do": "run", "test": bool(s.get("use") or s.get("report"))}
        if s.get("use") == "hygiene" and base:
            item.setdefault("base", base)
        if item.get("target") and not item.get("scope_env"):
            item.setdefault("group", f"target:{item['target']}")
        steps.append(item)
    return [*steps, {"name": "保存结果", "do": "collect"}]
