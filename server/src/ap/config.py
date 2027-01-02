"""产品信息、路径、端口与项目配置。"""
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from collections import deque
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from threading import Lock

APP_NAME, APP_VERSION = "Gatehelm", "1.5.11"
REPO_SLUG = "chentaoyu/gatehelm"
REPO_URL = "https://github.com/chentaoyu/gatehelm"
WEBSITE_URL = "https://chentaoyu.github.io/gatehelm/"
LATEST_JSON_URL = "https://github.com/chentaoyu/gatehelm/releases/latest/download/latest.json"


def is_source_checkout(root: Path | None = None) -> bool:
    """是否从源码仓库运行（另设 AP_HOME 仍按源码计；安装包 runtime 带 VERSION 且无源码特征）。"""
    base = pkg_root if root is None else root
    if not (base / "server" / "pyproject.toml").is_file() or (base / "VERSION").is_file():
        return False
    return (base / ".git").exists() or (base / "web" / "src").is_dir()


def install_mode(root: Path | None = None) -> str:
    """运行方式：源码仓库运行为 source，安装包运行为 installed。"""
    return "source" if is_source_checkout(root) else "installed"


def default_home(pkg_root: Path) -> Path:
    """源码调试数据与仓库根目录的存量数据隔离，安装版用系统的应用数据目录。"""
    if is_source_checkout(pkg_root):
        return pkg_root / ".debug"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "gatehelm"


pkg_root = Path(__file__).resolve().parents[3]
ROOT = Path(os.environ.get("AP_HOME") or default_home(pkg_root))
TOOLKITS = Path(os.environ.get("AP_TOOLKITS") or (pkg_root / "toolkits"))
WEB = Path(os.environ.get("AP_WEB") or (pkg_root / "web" / "dist"))
DATA, REPOS, PROJECTS = ROOT / "data", ROOT / "repos", ROOT / "projects"
# 旧命令只指定 AP_HOME，仍须连 7430。与桌面 App 的 Config::detect 一致。
PORT = int(os.environ.get("AP_PORT") or (7431 if not os.environ.get("AP_HOME") and is_source_checkout() else 7430))
URL = f"http://127.0.0.1:{PORT}"
USES = {"pytest", "playwright", "hygiene"}
DELIVERY_MODES = ("merge_only", "local_service", "docker_compose", "kubernetes", "package_release", "custom_command")
MODE_TEXT = {
    "merge_only": ("纯代码合并主线", "测试通过并合入主分支即交付，不配置部署环境"),
    "local_service": ("本地服务", "用本地命令启动或重启服务，并做健康检查"),
    "docker_compose": ("Docker Compose", "构建镜像并用本机 Compose 启动"),
    "kubernetes": ("Kubernetes 集群", "构建镜像并滚动更新已有 Deployment"),
    "package_release": ("客户端 / 发包发布", "构建并发布安装包或软件包，发布前核对生产条件"),
    "custom_command": ("自定义命令", "用项目自己的部署与退回命令"),
}
_parse_lock = Lock()  # 避免并发首次读取同一份配置时重复解析
MAX_CONFIG = 32 * 1024      # 看板可读写的 project.yaml 上限（字符）
PLACEHOLDER = "待填写"
SCHEMA_GUIDE = """project.yaml 的字段：
- id、name、delivery_mode（merge_only、local_service、docker_compose、kubernetes、package_release、custom_command）
- tests：project（测试在仓库里，须写 test_files）或 platform（测试由平台保存）
- verify：非空列表，每步有 name，并且只能填 cmd（参数数组）或 use（pytest、playwright、hygiene）之一。验证在全新检出的目录里运行，需要先装依赖
  可选 group（非空字符串，如 web）：任务和集成验证中，同组按列表顺序执行，失败后跳过本组后续步骤；不同组同时执行，互不取消。
  未写 group 的步骤共用一个串行组，失败仍继续；全部省略时保持原行为。安装依赖和使用它的步骤须同组且安装在前，各档位都要选齐依赖。
  各组共享检出目录，请勿并发写同一文件（包括 report 路径）。检出、准备测试框架在各组之前，收集结果在全部组结束后。
- verification_scope：可选目标映射（knownTargets、rules、max_parallel），verify 步骤可用 target 绑定检查
- risk_high、instructions：路径列表
- services：{名称: {image（不带标签）, context, file, target, paths}}
- environments：merge_only 不写。每个环境有 use（docker、kubernetes、command）
  docker：file 指向 Compose 文件；kubernetes：context、namespace、workloads {服务名: [deployment/名称:容器名]}
  command：deploy 与 rollback（步骤列表）、baseline；生产环境（production: true）须有 health（url 或 cmd）
要求：命令必须是仓库里实际存在、可以运行的命令；不能写任何密钥；不能留占位内容。"""


class Refused(Exception):
    """操作被拒绝。missing 说明缺什么，next 说明下一步做什么。"""

    def __init__(self, message: str, missing: list[str] | None = None, next: str | None = None):
        super().__init__(message)
        self.message, self.missing, self.next = message, missing or [], next


def config_path(project: str) -> Path:
    return PROJECTS / project / "project.yaml"

def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

def parse_config(text: str) -> dict:
    with _parse_lock:
        cfg = _parsed_config(text)
    return deepcopy(cfg)

@lru_cache(maxsize=64)
def _parsed_config(text: str) -> dict:
    import yaml
    try:
        cfg = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise Refused("项目配置不是有效的 YAML") from e
    if not isinstance(cfg, dict):
        raise Refused("项目配置为空")
    if cfg.get("tests") not in ("platform", "project"):
        raise Refused("项目配置的 tests 须为 platform 或 project")
    if not isinstance(cfg.get("verify"), list) or not cfg["verify"]:
        raise Refused("项目配置没有验证步骤", next=f"编辑 {config_path(cfg.get('id', '<项目>'))} 的 verify")
    for s in cfg["verify"]:
        ok = isinstance(s, dict) and s.get("name") and (s.get("use") in USES) != bool(s.get("cmd"))
        if not ok or (s.get("cmd") and not (isinstance(s["cmd"], list) and all(isinstance(x, str) for x in s["cmd"]))):
            raise Refused("每个验证步骤须有 name，并且只能填 use（pytest、playwright 或 hygiene）或 cmd（参数数组）之一")
        if "group" in s and (not isinstance(s["group"], str) or not s["group"].strip() or s["group"] != s["group"].strip()):
            raise Refused(f"步骤 {s['name']} 的 group 须为首尾无空白的非空字符串")
        for key in ("path", "serve", "requirements"):
            if s.get(key) and (Path(s[key]).is_absolute() or ".." in Path(s[key]).parts):
                raise Refused(f"步骤 {s['name']} 的 {key} 须为项目内的相对路径")
    if cfg["tests"] == "project" and not cfg.get("test_files"):
        raise Refused("测试代码在项目里时，须用 test_files 写明测试文件")
    check_rules(cfg)
    check_verify_profiles(cfg)
    check_verification_scope(cfg)
    check_delivery(cfg)
    check_delivery_mode(cfg)
    return cfg

def checked_config(text: str) -> dict:
    """parse_config 之外，结构异常和占位内容也一律拒绝。"""
    try:
        cfg = parse_config(text)
        flat = json.dumps(cfg, ensure_ascii=False, default=str)
    except Refused:
        raise
    except Exception as e:
        raise Refused(f"项目配置结构不正确：{type(e).__name__}") from e
    if PLACEHOLDER in flat:
        raise Refused(f"项目配置里还有“{PLACEHOLDER}”占位内容", next="填写真实的命令后再试")
    return cfg

def read_config(project: str) -> str:
    path = config_path(project)
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""

def write_config(project: str, text: str) -> None:
    """原子写入。覆盖前把原文件留一份 project.yaml.bak。"""
    path = config_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and path.read_bytes() != text.encode():
        shutil.copyfile(path, path.with_name("project.yaml.bak"))
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".project.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)

TRUST_FIELDS = {"changed": "配置改动", "removedSteps": "删除步骤", "changedCommands": "改动命令",
                "shorterTimeouts": "缩短超时", "reducedHealth": "减少健康检查"}

def trust_changes(previous: str | None, cfg: dict) -> dict:
    """只记录配置项路径和检查变化，命令参数和环境变量可能含密钥。"""
    old = parse_config(previous) if previous else {}
    changes = {key: [] for key in TRUST_FIELDS}

    def compare(a, b, path):
        if a == b:
            return
        if path.startswith("verify_profiles.") and path.endswith(".steps") and isinstance(a, list):
            changes["removedSteps"].extend(f"{path}.{key}" for key in a if key not in (b or []))
        if isinstance(a, list) and all(isinstance(x, dict) and x.get("name") for x in a):
            current = {x["name"]: x for x in b or [] if isinstance(x, dict)}
            for step in a:
                key = f"{path}.{step['name']}"
                if step["name"] not in current:
                    changes["removedSteps"].append(key)
                else:
                    compare(step, current[step["name"]], key)
        if not isinstance(a, dict):
            changes["changed"].append(path)
            return
        b = b if isinstance(b, dict) else {}
        probe = re.fullmatch(r"environments\.[^.]+\.health", path)
        if probe and any(a.get(k) != b.get(k) for k in ("url", "cmd", "contains")):
            changes["changedCommands"].append(path)
        elif (a.get("cmd") or str(a.get("use")) in USES) and (a.get("cmd"), a.get("use")) != (b.get("cmd"), b.get("use")):
            changes["changedCommands"].append(path)
        health = a.get("health")
        if isinstance(health, dict) and health and (not b.get("health") or health.get("contains") and not b["health"].get("contains")):
            changes["reducedHealth"].append(path + ".health")
        timeout = {"services": 1800, "environments": 300}.get(path.partition(".")[0], 600) if path.count(".") == 1 else 600
        for field, default in (("timeout_s", timeout), ("wait_s", 60)):
            if field in a or field in b:
                try:
                    was, now = int(a.get(field, default)), int(b.get(field, default))
                except (TypeError, ValueError):
                    continue
                if now < was:
                    changes["shorterTimeouts"].append(f"{path}.{field} {was} → {now}")
        for k in sorted(a.keys() | b.keys(), key=str):
            compare(a.get(k), b.get(k), f"{path}.{k}" if path else str(k))
    compare(old, cfg, "")
    return changes

def declared_mode(text: str) -> str:
    """配置解析不了时，尽量读出写明的交付形态。"""
    import yaml
    try:
        cfg = yaml.safe_load(text)
        mode = cfg.get("delivery_mode") if isinstance(cfg, dict) else None
    except (yaml.YAMLError, ValueError, RecursionError):
        mode = None
    return mode if mode in DELIVERY_MODES else "merge_only"

def state_fields(text: str, cfg: dict | None) -> dict:
    """看板项目卡片里与配置有关的字段。"""
    error = None
    if cfg is None and text:
        try:
            parse_config(text)
        except Refused as e:
            error = e.message
    return {"deliveryMode": infer_delivery_mode(cfg) if cfg else declared_mode(text), "configYaml": text[:MAX_CONFIG], "configError": error}


def kept_config(path: Path) -> tuple[str, list[str]]:
    """导入时已有配置文件：保留不覆盖，按它的内容报告交付形态。"""
    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        return infer_delivery_mode(checked_config(text)), ["已有 project.yaml，保留原文件，没有按这次的参数生成"]
    except Refused as e:
        return declared_mode(text), [f"已有 project.yaml，保留原文件，但它还不能通过校验：{e.message}"]


def check_options(delivery_mode: str | None, env_url: str | None) -> None:
    if delivery_mode and delivery_mode not in DELIVERY_MODES:
        raise Refused(f"交付形态须为 {'、'.join(DELIVERY_MODES)} 之一")
    if env_url and not env_url.startswith(("http://", "https://")):
        raise Refused("环境地址须以 http:// 或 https:// 开头")


def referenced_files(cfg: dict) -> list[str]:
    """配置里引用的相对路径。只提示，不阻塞。"""
    out = list(cfg.get("instructions") or [])
    services = cfg.get("services") or {}
    for e in (cfg.get("environments") or {}).values():
        if e["use"] == "docker":
            out.append(e.get("file", "compose.yaml"))
        steps = [*(e.get("before") or []), *(e.get("deploy") or []), *(e.get("rollback") or [])]
        out += [a for x in steps for a in x.get("cmd") or [] if re.fullmatch(r"\S+/\S+\.sh", a)]
    built = {s for e in (cfg.get("environments") or {}).values() if e["use"] != "command"
             for s in (e.get("workloads") or e.get("services", services))}
    out += [services[s].get("file") or str(Path(services[s].get("context", ".")) / "Dockerfile") for s in built]
    for step in cfg["verify"]:
        out += [a for a in step.get("cmd") or [] if re.fullmatch(r"\S+/\S+\.sh", a)]
        out += [step[k] for k in ("requirements", "serve") if step.get(k)]
    return [p for p in dict.fromkeys(out) if isinstance(p, str) and not Path(p).is_absolute() and ".." not in Path(p).parts]


def check_delivery_mode(cfg: dict) -> None:
    """delivery_mode 可省略（存量配置按环境推断）；写了就须是已知形态。"""
    if "delivery_mode" not in cfg:
        return
    if cfg["delivery_mode"] not in DELIVERY_MODES:
        raise Refused(f"delivery_mode 须为 {'、'.join(DELIVERY_MODES)} 之一")
    if cfg["delivery_mode"] == "merge_only" and cfg.get("environments"):
        raise Refused("delivery_mode 为 merge_only 时不应配置 environments，请清空 environments 或改选对应部署形态")


def infer_delivery_mode(cfg: dict | None) -> str:
    """交付形态：显式写明的优先，否则按 environments 的类型推断。"""
    cfg = cfg or {}
    if cfg.get("delivery_mode"):
        return cfg["delivery_mode"]
    envs = cfg.get("environments")
    if not envs:
        return "merge_only"
    uses = {e.get("use") for e in envs.values() if isinstance(e, dict)}
    if "kubernetes" in uses:
        return "kubernetes"
    return "docker_compose" if "docker" in uses else "custom_command"


def check_rules(cfg: dict) -> None:
    rules = cfg.get("rules")
    if rules is None:
        return
    if not isinstance(rules, list):
        raise Refused("rules 须为规则列表")
    for idx, r in enumerate(rules, 1):
        what = f"rules[{idx}]"
        check_keys(r, {"match", "read", "notes"}, what)
        check_paths(r.get("match"), f"{what} 的 match")
        if not r.get("match"):
            raise Refused(f"{what} 须填写非空 match 路径模式")
        if r.get("read") is not None:
            check_paths(r.get("read"), f"{what} 的 read")
            for p in r["read"]:
                inside(p, f"{what} 的 read")
        if r.get("notes") is not None:
            check_paths(r.get("notes"), f"{what} 的 notes")


def check_verification_scope(cfg: dict) -> None:
    from .change_scope import hash_target_rules

    settings = cfg.get("verification_scope", {})
    check_keys(settings, {"knownTargets", "rules", "max_parallel"}, "verification_scope")
    limit = settings.get("max_parallel", 8)
    if type(limit) is not int or not 1 <= limit <= 8:
        raise Refused("verification_scope.max_parallel 须为 1 到 8 的整数")
    targets = settings.get("knownTargets", [])
    if "rules" in settings or "knownTargets" in settings:
        hash_target_rules({"trusted": True, "source": "project.yaml/verification_scope",
                           "knownTargets": targets, "rules": settings.get("rules")})
    names = set()
    for step in cfg["verify"]:
        if "retry_once" in step and type(step["retry_once"]) is not bool:
            raise Refused("verify 步骤的 retry_once 须为布尔值")
        if "target" in step:
            t = step["target"]
            if not isinstance(t, str) or t not in targets:
                raise Refused("verify 步骤的 target 须在 verification_scope.knownTargets 中声明")
            names.add(t)
    if missing := set(targets) - names:
        raise Refused("目标缺少 verify 步骤", sorted(missing))
    if targets and all(step.get("target") for step in cfg["verify"]):
        raise Refused("配置目标验证时须保留适用于空范围的通用检查")


def check_verify_profiles(cfg: dict) -> None:
    profiles = cfg.get("verify_profiles")
    if profiles is None:
        return
    if not isinstance(profiles, dict):
        raise Refused("verify_profiles 须按档位名填写")
    known = {s["name"] for s in cfg["verify"]}
    for name, p in profiles.items():
        if not isinstance(name, str) or not name or name == "default":
            raise Refused("verify_profiles 的档位名不能为 default 或空")
        what = f"verify_profiles.{name}"
        check_keys(p, {"match", "steps", "trial_only"}, what)
        if "trial_only" in p and not isinstance(p["trial_only"], bool):
            raise Refused(f"{what} 的 trial_only 须为 true 或 false")
        if name == "full" and p.get("trial_only"):
            raise Refused("verify_profiles.full 作为全量默认档位不能标记为 trial_only")
        check_paths(p.get("match"), f"{what} 的 match")
        check_paths(p.get("steps"), f"{what} 的 steps")
        if not p.get("match") or not p.get("steps"):
            raise Refused(f"{what} 须同时写明非空 match 和 steps")
        missing = [st for st in p["steps"] if st not in known]
        if missing:
            raise Refused(f"{what} 引用了未在 verify 中定义的步骤：{'、'.join(missing)}")


# ---------- 构建与部署 ----------

NAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?")
IMAGE = re.compile(r"[a-z0-9]+([._/-][a-z0-9]+)*")
WINDOW = re.compile(r"([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d")


def inside(value, what: str) -> None:
    if not isinstance(value, str) or Path(value).is_absolute() or ".." in Path(value).parts:
        raise Refused(f"{what} 须为项目内的相对路径")


def check_keys(d, allowed: set[str], what: str) -> None:
    """不认识的字段直接拒绝，避免写错字段名却以为已经生效。"""
    if not isinstance(d, dict):
        raise Refused(f"{what} 的格式不正确")
    if extra := set(d) - allowed:
        raise Refused(f"{what} 有不认识的字段：{'、'.join(sorted(map(str, extra)))}")


def check_steps(steps, what: str, uses: bool = False) -> None:
    for x in steps if isinstance(steps, list) else [None]:
        check_keys(x, {"name", "cmd", "timeout_s", "repeatable", *({"use", "path"} if uses else set())}, f"{what} 的步骤")
        cmd = x.get("cmd")
        if not x.get("name") or bool(cmd) == bool(uses and x.get("use") in USES) or (cmd and not (isinstance(cmd, list) and all(isinstance(c, str) for c in cmd))):
            raise Refused(f"{what} 的每一步须有 name 和 cmd（参数数组）{'，或 use' if uses else ''}")


def check_delivery(cfg: dict) -> None:
    services, envs = cfg.get("services") or {}, cfg.get("environments") or {}
    if not isinstance(services, dict) or not isinstance(envs, dict):
        raise Refused("services 和 environments 须按名称填写")
    for name, x in services.items():
        what = f"服务 {name}"
        check_keys(x, {"image", "context", "file", "target", "args", "prepare", "timeout_s", "avoid", "paths"}, what)
        check_paths(x.get("paths"), f"{what} 的 paths")
        if not NAME.fullmatch(str(name)) or not IMAGE.fullmatch(str(x.get("image"))):
            raise Refused(f"{what} 的名称或 image 不正确，image 不带标签")
        for k in ("context", "file"):
            inside(x.get(k, "."), f"{what} 的 {k}")
        check_steps(x.get("prepare") or [], what)
        check_avoid(x, what)
    images = [x["image"] for x in services.values()]
    if len(images) != len(set(images)):
        raise Refused("services 里的 image 不能重复。多个工作负载用同一个镜像时，写在同一个服务的 workloads 里")
    for name, e in envs.items():
        what = f"环境 {name}"
        check_keys(e, {"name", "production", "url", "after", "use", "avoid", "before", "health", "smoke", "on_failure", "note",
                       "file", "project", "env_file", "context", "namespace", "node", "workloads", "deploy", "rollback", "baseline", "timeout_s", "block_paths",
                       "approve", "services", "settings", "migrate", "also"}, what)
        if not isinstance(e.get("also") or {}, dict) or any(not isinstance(v, str) for v in (e.get("also") or {}).values()):
            raise Refused(f"{what} 的 also 须写成 名称: Docker 容器名")
        if not NAME.fullmatch(str(name)) or e.get("use") not in ("docker", "kubernetes", "command"):
            raise Refused(f"{what} 须用 use 写明 docker、kubernetes 或 command")
        if e.get("after") and (e["after"] not in envs or e["after"] == name):
            raise Refused(f"{what} 的 after 须为另一个环境")
        if e.get("on_failure", "rollback") not in ("rollback", "stop"):
            raise Refused(f"{what} 的 on_failure 须为 rollback 或 stop")
        check_avoid(e, what)
        check_paths(e.get("block_paths"), f"{what} 的 block_paths")
        if "services" in e and (e["use"] == "kubernetes" or not isinstance(e["services"], list) or set(e["services"]) - set(services)):
            raise Refused(f"{what} 的 services 须为 services 里定义过的名称。K8s 用 workloads 写明")
        check_migrate(e, services, what)
        check_steps(e.get("before") or [], what)
        check_steps(e.get("smoke") or [], what, uses=True)
        health = e.get("health")
        if health:
            check_keys(health, {"url", "cmd", "contains", "wait_s"}, f"{what} 的 health")
            if bool(health.get("cmd")) == str(health.get("url") or "").startswith(("http://", "https://")):
                raise Refused(f"{what} 的 health 须在 url 和 cmd 中选一个")
        elif e.get("production"):
            raise Refused(f"{what} 缺少健康检查", [f"缺少健康检查，在 project.yaml 的 environments.{name}.health 设置 url 或 cmd"])
        if e["use"] == "kubernetes":
            if not e.get("context") or not NAME.fullmatch(str(e.get("namespace"))):
                raise Refused(f"{what} 须写明 context 和 namespace，不使用当前默认集群")
            load = e.get("workloads")
            if not isinstance(load, dict) or not load or set(load) - set(services):
                raise Refused(f"{what} 的 workloads 须按服务名填写，服务要在 services 里定义")
            for svc, items in load.items():
                for w in items if isinstance(items, list) and items else [None]:
                    if not re.fullmatch(r"deployment/[a-z0-9-]+(:[a-z0-9-]+)?", str(w)):
                        raise Refused(f"{what} 的 {svc} 须写成 [deployment/名称] 或 [deployment/名称:容器名]，不支持数据库等有状态服务")
            check_settings(e, what)
        elif e["use"] == "docker":
            inside(e.get("file", "compose.yaml"), f"{what} 的 file")
            if not services:
                raise Refused(f"{what} 用 docker 部署，须在 services 里写明要构建的镜像")
        else:
            for k in ("deploy", "rollback"):
                if not e.get(k):
                    raise Refused(f"{what} 用命令部署，须写明 deploy 和 rollback", [f"在 project.yaml 的 environments.{name} 补齐 {k} 步骤"])
                check_steps(e[k], what)


def check_paths(paths, what: str) -> None:
    if paths is not None and not (isinstance(paths, list) and all(isinstance(x, str) for x in paths)):
        raise Refused(f"{what} 须为路径列表")


def check_migrate(e: dict, services: dict, what: str) -> None:
    m = e.get("migrate")
    if m is None:
        return
    check_keys(m, {"paths", "image", "before", "run", "avoid"}, f"{what} 的 migrate")
    check_paths(m.get("paths"), f"{what} 的 migrate.paths")
    if not m.get("paths") or not m.get("run"):
        raise Refused(f"{what} 的 migrate 须写明 paths 和 run")
    if m.get("image") and m["image"] not in services:
        raise Refused(f"{what} 的 migrate.image 须为 services 里的名称")
    check_steps(m.get("before") or [], f"{what} 的 migrate")
    check_steps(m["run"], f"{what} 的 migrate")
    check_avoid(m, f"{what} 的 migrate")


def check_settings(e: dict, what: str) -> None:
    known = {w for items in e["workloads"].values() for w in items}
    for w, values in (e.get("settings") or {}).items():
        if w not in known or not isinstance(values, dict):
            raise Refused(f"{what} 的 settings 须按 workloads 里的名称填写，{w} 不在其中")
        for k, v in values.items():
            if not re.fullmatch(r"[A-Z][A-Z0-9_]*", str(k)) or not isinstance(v, str):
                raise Refused(f"{what} 的 {w} 设置 {k} 须为大写变量名，值用引号写成文字")
            if re.search(r"PASSWORD|SECRET|TOKEN|DATABASE_URL|_KEY$", k):
                raise Refused(f"{what} 的 {k} 像是密钥，不能写进配置，应放在集群的 Secret 里")


def check_avoid(x: dict, what: str) -> None:
    if any(not WINDOW.fullmatch(str(w)) for w in x.get("avoid") or []):
        raise Refused(f"{what} 的 avoid 须写成 [\"19:15-20:30\"]，按本机时间")


def in_window(windows: list[str], at: str) -> str | None:
    """at 是 HH:MM。支持跨零点。返回命中的时间段。"""
    for w in windows:
        a, b = w.split("-")
        if (a <= at < b) if a <= b else (at >= a or at < b):
            return w
    return None


def file_matches(path: str, pattern: str) -> bool:
    """严格判断单个文件路径是否命中 glob 模式（支持 dir/** 与 *.ext）。"""
    from fnmatch import fnmatch

    p = path.strip().lstrip("./").rstrip("/")
    pat = pattern.strip().lstrip("./")
    if not p or not pat:
        return False
    if pat.endswith("/**"):
        prefix = pat[:-3].rstrip("/")
        return p == prefix or p.startswith(prefix + "/")
    if "/" not in pat:
        return fnmatch(p, pat) or fnmatch(Path(p).name, pat)
    return fnmatch(p, pat)


def scope_matches(scope_item: str, pattern: str) -> bool:
    """判断任务 scope 条目是否与规则 match 模式相交（兼容目录前缀）。"""
    if file_matches(scope_item, pattern):
        return True
    s = scope_item.strip().lstrip("./").rstrip("/")
    pat = pattern.strip().lstrip("./")
    if pat.endswith("/**"):
        prefix = pat[:-3].rstrip("/")
        return prefix.startswith(s + "/")
    if s.endswith("/**"):
        sp = s[:-3].rstrip("/")
        return file_matches(pat.rstrip("*").rstrip("/"), s) or pat.startswith(sp + "/")
    return False


# ---------- 派工范围重叠检查（对齐 git :(glob)） ----------

_GLOB_SPECIAL = frozenset("*?[\\")
_SLASH_BYTE = ord("/")
_SLASH_BIT = 1 << _SLASH_BYTE
_ANY_BYTE_MASK = (1 << 256) - 2  # 除 NUL(0x00) 外的全部单字节 0x01..0xFF
_NON_SLASH_MASK = _ANY_BYTE_MASK ^ _SLASH_BIT
_MAX_OVERLAP_STATES = 20_000


class _ByteNFA:
    """字节级 NFA（用 256 位掩码表示单字节转移），用于判定两个 git :(glob) 模式能否命中同一路径。"""

    def __init__(self) -> None:
        self.trans: list[list[tuple[int, int]]] = [[]]
        self.eps: list[list[int]] = [[]]
        self.accept: set[int] = set()

    def state(self) -> int:
        idx = len(self.trans)
        self.trans.append([])
        self.eps.append([])
        return idx

    def edge(self, src: int, mask: int, dst: int) -> None:
        self.trans[src].append((mask, dst))

    def eps_edge(self, src: int, dst: int) -> None:
        self.eps[src].append(dst)

    def compile(self) -> tuple[tuple[tuple[tuple[int, int], ...], ...], frozenset[int]]:
        """消除 ε 边，返回 (各状态的 (mask, dst) 转移表, 接受态集合)。"""
        eff_trans: list[tuple[tuple[int, int], ...]] = []
        eff_accept: set[int] = set()
        for s in range(len(self.trans)):
            closure = {s}
            stack = [s]
            while stack:
                u = stack.pop()
                for v in self.eps[u]:
                    if v not in closure:
                        closure.add(v)
                        stack.append(v)
            if closure & self.accept:
                eff_accept.add(s)
            merged: dict[int, int] = {}
            for u in closure:
                for mask, dst in self.trans[u]:
                    merged[dst] = merged.get(dst, 0) | mask
            eff_trans.append(tuple((m, d) for d, m in merged.items() if m))
        return tuple(eff_trans), frozenset(eff_accept)


def _add_literal_bytes(nfa: _ByteNFA, start: int, data: bytes) -> int:
    cur = start
    for b in data:
        nxt = nfa.state()
        nfa.edge(cur, 1 << b, nxt)
        cur = nxt
    return cur


def _parse_byte_class(data: bytes, start: int) -> tuple[int, int] | None:
    """按字节解析 git wildmatch 的 [...] 字符类；遇到 POSIX 类、反斜杠、非 ASCII 区间或未闭合返回 None。"""
    n = len(data)
    j = start + 1
    if j >= n:
        return None
    neg = data[j] in (ord("!"), ord("^"))
    if neg:
        j += 1
    if j >= n:
        return None
    mask = 0
    first = True
    while j < n:
        b = data[j]
        if b == ord("]") and not first:
            if not neg and not mask:
                return None
            final = (_NON_SLASH_MASK & ~mask) if neg else (mask & _NON_SLASH_MASK)
            return (final, j + 1) if final else None
        first = False
        if b in (_SLASH_BYTE, ord("\\")):
            return None
        if b == ord("[") and j + 1 < n and data[j + 1] in (ord(":"), ord("."), ord("=")):
            return None
        if j + 2 < n and data[j + 1] == ord("-") and data[j + 2] != ord("]"):
            hi = data[j + 2]
            if hi in (_SLASH_BYTE, ord("\\")) or b > hi or b >= 0x80 or hi >= 0x80:
                return None
            for code in range(b, hi + 1):
                if code != _SLASH_BYTE:
                    mask |= 1 << code
            j += 3
        else:
            mask |= 1 << b
            j += 1
    return None


@lru_cache(maxsize=512)
def _compile_glob_nfa(pattern: str) -> tuple[tuple[tuple[tuple[int, int], ...], ...], frozenset[int]] | None:
    """将 git :(glob) 模式编译为字节级 NFA（覆盖 wildmatch、字面文件/目录前缀与前缀字面+后缀通配）；无法确定返回 None。"""
    if not isinstance(pattern, str) or "\x00" in pattern or pattern.startswith(("/", ":")):
        return None
    i, n = 0, len(pattern)
    in_bracket = False
    bracket_first = False
    while i < n:
        ch = pattern[i]
        if in_bracket:
            if ch == "/":
                return None
            if ch == "]" and not bracket_first:
                in_bracket = False
            else:
                bracket_first = False
            i += 1
        elif ch == "\\":
            if i + 1 >= n or pattern[i + 1] == "/":
                return None
            i += 2
        elif ch == "[":
            in_bracket = True
            bracket_first = True
            i += 2 if (i + 1 < n and pattern[i + 1] in ("!", "^")) else 1
        else:
            i += 1
    if in_bracket:
        return None

    raw_parts = pattern.split("/")
    dir_only = raw_parts[-1] in ("", ".")
    parts = [p for p in raw_parts if p not in ("", ".")]
    if ".." in parts:
        return None
    if not parts:
        nfa = _ByteNFA()
        nfa.edge(0, _ANY_BYTE_MASK, 0)
        nfa.accept.add(0)
        return nfa.compile()

    norm = "/".join(parts)
    has_glob = any(c in _GLOB_SPECIAL for c in norm)
    if dir_only and has_glob:
        return None

    nfa = _ByteNFA()
    norm_bytes = norm.encode("utf-8")
    if not has_glob:
        end = _add_literal_bytes(nfa, 0, norm_bytes)
        if not dir_only:
            nfa.accept.add(end)
        dir_state = nfa.state()
        nfa.edge(end, _SLASH_BIT, dir_state)
        nfa.edge(dir_state, _ANY_BYTE_MASK, dir_state)
        nfa.accept.add(dir_state)
        return nfa.compile()

    # 轨道 1：按 git wildmatch(WM_PATHNAME) 的字节级通配匹配
    w_start = nfa.state()
    w_cur = w_start
    seg_wild_starts: list[int] = [w_start]
    i, total = 0, len(norm_bytes)
    while i < total:
        b = norm_bytes[i]
        if b == ord("*"):
            j = i + 1
            while j < total and norm_bytes[j] == ord("*"):
                j += 1
            stars = j - i
            if stars >= 2 and j == total:
                # 末尾 ** 匹配任意字节序列（含 /），含 src/auth** 这类前缀加 ** 写法
                loop = nfa.state()
                nfa.eps_edge(w_cur, loop)
                nfa.edge(loop, _ANY_BYTE_MASK, loop)
                w_cur = loop
                i = j
            elif stars >= 2 and norm_bytes[j] == _SLASH_BYTE:
                # **/ 匹配空串，或匹配任意字节序列后跟 /（覆盖 a**/*.py、a**/b、**/a.py）
                loop = nfa.state()
                after = nfa.state()
                nfa.eps_edge(w_cur, after)
                nfa.eps_edge(w_cur, loop)
                nfa.edge(loop, _ANY_BYTE_MASK, loop)
                nfa.edge(loop, _SLASH_BIT, after)
                w_cur = after
                seg_wild_starts.append(w_cur)
                i = j + 1
            else:
                # 单个 * 或不以 / / 末尾结束的 **（如 src/**.py、src/a**b）仅匹配单段内字节
                loop = nfa.state()
                nfa.eps_edge(w_cur, loop)
                nfa.edge(loop, _NON_SLASH_MASK, loop)
                w_cur = loop
                i = j
        elif b == ord("?"):
            nxt = nfa.state()
            nfa.edge(w_cur, _NON_SLASH_MASK, nxt)
            w_cur = nxt
            i += 1
        elif b == ord("\\"):
            if i + 1 >= total or norm_bytes[i + 1] == _SLASH_BYTE:
                return None
            nxt = nfa.state()
            nfa.edge(w_cur, 1 << norm_bytes[i + 1], nxt)
            w_cur = nxt
            i += 2
        elif b == ord("["):
            parsed = _parse_byte_class(norm_bytes, i)
            if parsed is None:
                return None
            mask, i = parsed
            nxt = nfa.state()
            nfa.edge(w_cur, mask, nxt)
            w_cur = nxt
        elif b == _SLASH_BYTE:
            nxt = nfa.state()
            nfa.edge(w_cur, _SLASH_BIT, nxt)
            w_cur = nxt
            seg_wild_starts.append(w_cur)
            i += 1
        else:
            nxt = nfa.state()
            nfa.edge(w_cur, 1 << b, nxt)
            w_cur = nxt
            i += 1
    nfa.accept.add(w_cur)

    # 轨道 2：git diff 的字面文件/目录前缀匹配，以及目录边界处前缀字面 + 后缀通配（如 app/[id]、app/[id]/**）
    l_start = nfa.state()
    l_cur = l_start
    for idx, part in enumerate(parts):
        l_cur = _add_literal_bytes(nfa, l_cur, part.encode("utf-8"))
        if idx + 1 < len(parts):
            nxt = nfa.state()
            nfa.edge(l_cur, _SLASH_BIT, nxt)
            l_cur = nxt
            nfa.eps_edge(l_cur, seg_wild_starts[idx + 1])
    nfa.accept.add(l_cur)
    l_dir = nfa.state()
    nfa.edge(l_cur, _SLASH_BIT, l_dir)
    nfa.edge(l_dir, _ANY_BYTE_MASK, l_dir)
    nfa.accept.add(l_dir)

    nfa.eps_edge(0, w_start)
    nfa.eps_edge(0, l_start)
    return nfa.compile()


def _nfa_overlap(
    nfa_a: tuple[tuple[tuple[tuple[int, int], ...], ...], frozenset[int]],
    nfa_b: tuple[tuple[tuple[tuple[int, int], ...], ...], frozenset[int]],
) -> bool:
    """判断两个字节级 NFA 能否接受同一合法非空 Git 路径（无首尾 /、无 //）；状态超限时保守返回 True。"""
    trans_a, acc_a = nfa_a
    trans_b, acc_b = nfa_b
    start = (0, 0, False)
    seen = {start}
    queue = deque([start])
    while queue:
        sa, sb, seg_ne = queue.popleft()
        if seg_ne and sa in acc_a and sb in acc_b:
            return True
        if len(seen) > _MAX_OVERLAP_STATES:
            return True
        eb = trans_b[sb]
        if not eb:
            continue
        for ma, na in trans_a[sa]:
            for mb, nb in eb:
                both = ma & mb
                if not both:
                    continue
                if both & _NON_SLASH_MASK:
                    st = (na, nb, True)
                    if st not in seen:
                        seen.add(st)
                        queue.append(st)
                if seg_ne and (both & _SLASH_BIT):
                    st = (na, nb, False)
                    if st not in seen:
                        seen.add(st)
                        queue.append(st)
    return False


def scope_patterns_overlap(a: str, b: str) -> bool:
    """判断两个 git :(glob) 范围模式是否可能命中同一文件；无法确定时按重叠处理。"""
    na, nb = _compile_glob_nfa(a), _compile_glob_nfa(b)
    if na is None or nb is None:
        return True
    return _nfa_overlap(na, nb)


def scopes_overlap(scope_a: list[str], scope_b: list[str]) -> bool:
    """判断两组任务范围是否存在可能命中同一文件的模式对。"""
    return any(scope_patterns_overlap(a, b) for a in scope_a for b in scope_b)
