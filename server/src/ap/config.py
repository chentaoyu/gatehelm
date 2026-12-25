"""产品信息、路径、端口与项目配置。"""
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

import yaml

APP_NAME, APP_VERSION = "Gatehelm", "1.1.0"
REPO_SLUG = "chentaoyu/gatehelm"
REPO_URL = "https://github.com/chentaoyu/gatehelm"
WEBSITE_URL = "https://chentaoyu.github.io/gatehelm/"
LATEST_JSON_URL = "https://github.com/chentaoyu/gatehelm/releases/latest/download/latest.json"


def default_home(pkg_root: Path) -> Path:
    """没有设置 AP_HOME 时数据放在哪里：源码仓库里运行就用仓库目录，安装后用系统的应用数据目录。"""
    if (pkg_root / "server" / "pyproject.toml").is_file():
        return pkg_root
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "gatehelm"


pkg_root = Path(__file__).resolve().parents[3]
ROOT = Path(os.environ.get("AP_HOME") or default_home(pkg_root))
TOOLKITS = Path(os.environ.get("AP_TOOLKITS") or (pkg_root / "toolkits"))
WEB = Path(os.environ.get("AP_WEB") or (pkg_root / "web" / "dist"))
DATA, REPOS, PROJECTS = ROOT / "data", ROOT / "repos", ROOT / "projects"
PORT = int(os.environ.get("AP_PORT", "7430"))
URL = f"http://127.0.0.1:{PORT}"
USES = {"pytest", "playwright", "hygiene"}
DELIVERY_MODES = ("merge_only", "local_service", "docker_compose", "kubernetes", "package_release", "custom_command")
MODE_TEXT = {
    "merge_only": ("纯代码合并主线", "测试通过并合入主分支即交付，不配置部署环境"),
    "local_service": ("本地服务", "用本地命令启动或重启服务，并做健康检查"),
    "docker_compose": ("Docker Compose", "构建镜像并用本机 Compose 启动"),
    "kubernetes": ("Kubernetes 集群", "构建镜像并滚动更新已有 Deployment"),
    "package_release": ("客户端 / 发包发布", "构建并发布安装包或软件包，发布前须用户批准"),
    "custom_command": ("自定义命令", "用项目自己的部署与退回命令"),
}
MAX_CONFIG = 32 * 1024      # 看板可读写的 project.yaml 上限（字符）
PLACEHOLDER = "待填写"
SCHEMA_GUIDE = """project.yaml 的字段：
- id、name、delivery_mode（merge_only、local_service、docker_compose、kubernetes、package_release、custom_command）
- tests：project（测试在仓库里，须写 test_files）或 platform（测试由平台保存）
- verify：非空列表，每步有 name，并且只能填 cmd（参数数组）或 use（pytest、playwright、hygiene）之一。验证在全新检出的目录里运行，需要先装依赖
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
        for key in ("path", "serve", "requirements"):
            if s.get(key) and (Path(s[key]).is_absolute() or ".." in Path(s[key]).parts):
                raise Refused(f"步骤 {s['name']} 的 {key} 须为项目内的相对路径")
    if cfg["tests"] == "project" and not cfg.get("test_files"):
        raise Refused("测试代码在项目里时，须用 test_files 写明测试文件")
    check_rules(cfg)
    check_verify_profiles(cfg)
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


def declared_mode(text: str) -> str:
    """配置解析不了时，尽量读出写明的交付形态。"""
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
        check_keys(p, {"match", "steps"}, what)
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
        if e.get("approve") and (e["approve"] not in ("user", "agent") or not e.get("production")):
            raise Refused(f"{what} 的 approve 须为 user 或 agent，只用于生产环境")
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
            raise Refused(f"{what} 是生产环境，须写 health，用来确认部署后是否正常")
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
                    raise Refused(f"{what} 用命令部署，须写明 deploy 和 rollback")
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
