"""Agent 客户端：只读探测、写入受管规则块、安装全局命令、检查新版本。"""
import asyncio
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
from pathlib import Path

import httpx

from . import updater
from .config import (
    APP_VERSION,
    DATA,
    LATEST_JSON_URL,
    PORT,
    REPO_URL,
    ROOT,
    TOOLKITS,
    WEB,
    WEBSITE_URL,
    Refused,
    install_mode,
)
from .core import Actor, command, require_manager

BEGIN_MARK = "<!-- gatehelm:begin -->"
END_MARK = "<!-- gatehelm:end -->"
SHIM_MARK = "# gatehelm-shim"
SHIM_MARKS = (SHIM_MARK, "# gatehelm-managed")  # 后一个是桌面 App 早期写入的标记，只识别，不再写
SHIMS = ("ap", "gatehelm")
INSTALL_CMD = "curl -fsSL https://chentaoyu.github.io/gatehelm/install.sh | bash"

RULES = f"""{BEGIN_MARK}
## Gatehelm（闸舵）接入规则

已导入的项目由主会话通过 `ap` 自主推进，在会话里汇报，看板只读。遵守项目的 AGENTS.md 或 CLAUDE.md。

- 本机常驻安装版，全局 `ap` 指向安装版，找不到时检查或重装安装版。源码的 `server/.venv/bin/ap` 默认连接调试实例，不能管理真实项目。Gatehelm 合入后须发布安装包，等本机 App 自动更新并重启才生效。
- 派工、确认配置信任、合入和部署由主会话按证据自行决定并记录依据，无需用户确认。旧文档要求用户在平台上授权或点按钮的说法不再适用，项目的业务、数据和安全约束仍然有效。
- Worker 只用任务书里的专用命令，在指定目录和范围内交付或审查，不增加用例。
- 主会话先运行 `ap resume 项目 --claim`，复述目标和边界，先查主题再拆单。用 `ap checkpoint 项目 --doing 进度 --next 下一步` 存盘。用户说“停”就用 `ap pause 项目`，继续时再运行一次。
- 立项时给需要看结果的验收标准标上 `[界面]`、`[接口]` 或 `[数据]`，新页面先由主会话出设计稿。主会话可查看验收附件，在汇报里展示关键截图和返回结果，其他截图、录像和完整日志仍不读。
- 用户报告的问题，立项时用 `--problem` 写明在哪里、怎么操作、看到什么。上线后在原页面或接口按原操作复验至少 3 次，用 `ap topic recheck` 如实登记，全部通过才算解决。手动重试成功不能代替首次成功。
- 除用户本轮明确要求外，主会话不改业务或平台代码。只有主会话能设计和写入新增用例，交付附清单，另一家模型逐条审查。
- 依赖完成且范围无冲突后用 `ap dispatch 任务 --auto` 派工，派出后结束本轮等唤醒，不轮询。实现与审查分开，用 `ap dispatch 任务 --review --auto` 派另一家模型。实质修订要求后旧审查和测试作废。确认信任、跳过集成验证、调低风险、跳过额度检查和回答 Worker 都须记录原因。
- 审查通过后优先用 `ap finish 任务 --risk-left 剩余风险` 正式测试、验收、关闭、集成并合入。测试证明不了的逐条加 `--note 序号=依据`。补缺后重试，仍可分步执行。只经平台部署，未验证提交不能上生产。
- 迁移默认不备份。唯一需征询用户意见的是迁移备份。只有会删除或改写数据且无法退回的迁移，才先问用户是否备份，得到答复并处理后再执行。每次交付后用 `ap report 项目` 汇报决定、命令、实测、风险、回退和下一步。
{END_MARK}"""

APPS = Path("/Applications")
DSH_APP = "DeepSeek Harness.app"
# config 是相对用户目录的全局规则文件。没有 config 的客户端只探测，不写入
CLIENTS = [
    {"id": "orca", "name": "Orca", "tier": 1, "category": "runtime", "bins": ["orca"], "apps": ["Orca.app/Contents/Resources/bin/orca"], "env": "ORCA_CLI_COMMAND",
     "hint": "安装 Orca 后才能自动派出 Worker：https://www.onorca.dev", "summary": "多 Agent 运行环境，负责启动和唤醒 Worker"},
    {"id": "claude", "name": "Claude Code", "tier": 1, "bins": ["claude"], "config": ".claude/CLAUDE.md",
     "hint": "npm install -g @anthropic-ai/claude-code", "summary": "可做主会话，也可经 Orca 受管派工"},
    {"id": "codex", "name": "Codex", "tier": 1, "bins": ["codex"], "config": ".codex/AGENTS.md",
     "hint": "npm install -g @openai/codex", "summary": "可做主会话，也可经 Orca 受管派工"},
    {"id": "antigravity", "name": "Antigravity", "tier": 1, "bins": ["agy", "antigravity"], "apps": ["Antigravity.app"], "config": ".gemini/AGENTS.md",
     "hint": "从 https://antigravity.google 安装", "summary": "可做主会话，也可经 Orca 受管派工"},
    {"id": "opencode", "name": "OpenCode", "tier": 2, "bins": ["opencode"], "config": ".config/opencode/AGENTS.md",
     "hint": "npm install -g opencode-ai", "summary": "可做主会话；模型经 Orca 动态发现"},
    {"id": "dsh", "name": "DeepSeek Harness", "tier": 2, "bins": ["dsh"], "apps": [f"{DSH_APP}/Contents/Resources/runtime/cli/bin/dsh", DSH_APP],
     "hint": "安装 DeepSeek Harness 桌面版", "summary": "模型经 Orca 动态发现；不写入全局规则"},
    {"id": "gemini", "name": "Gemini CLI", "tier": 3, "bins": ["gemini"], "config": ".gemini/GEMINI.md",
     "hint": "npm install -g @google/gemini-cli", "summary": "在终端里做主会话"},
    {"id": "cursor", "name": "Cursor", "tier": 3, "bins": ["cursor", "cursor-agent"], "apps": ["Cursor.app"],
     "hint": "从 https://cursor.com 安装", "summary": "在内置终端里使用 ap；全局规则须在 Cursor 设置里手动添加"},
    {"id": "windsurf", "name": "Windsurf", "tier": 3, "bins": ["windsurf"], "apps": ["Windsurf.app"],
     "hint": "从 https://windsurf.com 安装", "summary": "在内置终端里使用 ap；全局规则须在 Windsurf 设置里手动添加"},
    {"id": "aider", "name": "Aider", "tier": 3, "bins": ["aider"],
     "hint": "uv tool install aider-chat", "summary": "在终端里使用 ap；项目规则用 --read AGENTS.md 载入"},
    {"id": "git", "name": "Git", "tier": 0, "category": "tool", "bins": ["git"], "hint": "xcode-select --install", "summary": "必需：项目副本和提交核对"},
    {"id": "uv", "name": "uv", "tier": 0, "category": "tool", "bins": ["uv"], "hint": "brew install uv", "summary": "必需：安装后台依赖和运行 Python 测试"},
    {"id": "docker", "name": "Docker", "tier": 0, "category": "tool", "bins": ["docker"], "hint": "安装 Docker Desktop", "summary": "可选：构建镜像和部署到本机 Docker"},
    {"id": "kubectl", "name": "kubectl", "tier": 0, "category": "tool", "bins": ["kubectl"], "hint": "brew install kubectl", "summary": "可选：部署到 Kubernetes"},
]


# ---------- 探测 ----------

def _which(name: str, home: Path) -> str | None:
    # 桌面 App 启动的服务可能没有终端里的 PATH，补查常见目录
    extra = os.pathsep.join(map(str, (home / ".local/bin", "/opt/homebrew/bin", "/usr/local/bin")))
    return shutil.which(name) or shutil.which(name, path=extra)


def _locate(c: dict, home: Path) -> str:
    chosen = os.environ.get(c["env"]) if c.get("env") else None
    names = [*([chosen] if chosen else []), *c["bins"]]
    found = next((x for x in (_which(n, home) for n in names) if x), None)
    return found or next((str(APPS / a) for a in c.get("apps", []) if (APPS / a).exists()), "")


def _marks(data: bytes) -> tuple[int, int] | None:
    """受管块的起止位置，没有则返回 None。标记残缺或重复时拒绝，避免误删用户内容。"""
    begin, end = BEGIN_MARK.encode(), END_MARK.encode()
    if not data.count(begin) and not data.count(end):
        return None
    a, b = data.find(begin), data.find(end)
    if data.count(begin) != 1 or data.count(end) != 1 or b < a:
        raise Refused("规则文件里的 gatehelm 标记不完整或重复，没有修改",
                      next=f"手动删除多余的 {BEGIN_MARK} 或 {END_MARK} 后重试")
    return a, b + len(end)


def _rule_status(path: Path) -> tuple[bool, bool]:
    """是否已接入，以及受管规则块是否需要更新。"""
    try:
        data = path.read_bytes()
        if _marks(data):
            return True, _with_block(data) != data
    except (OSError, Refused):
        pass
    return False, False


def probe_clients(home: Path | None = None) -> list[dict]:
    """列出支持的客户端和基础工具的安装、接入情况。只读，不启动任何程序。"""
    home = home or Path.home()
    rows = []
    for c in CLIENTS:
        binary, config = _locate(c, home), home / c["config"] if c.get("config") else None
        provisioned, needs_update = _rule_status(config) if config else (False, False)
        rows.append({"id": c["id"], "name": c["name"], "tier": c["tier"], "category": c.get("category", "agent"), "installed": bool(binary), "binaryPath": binary,
                     "configPath": str(config or ""), "supportsProvision": bool(config), "provisioned": provisioned, "needsUpdate": needs_update,
                     "installHint": c["hint"], "summary": c["summary"]})
    return rows


def first_project_steps() -> list[dict]:
    steps = []
    if not any(c["provisioned"] for c in probe_clients()):
        steps.append({"do": "ap clients --enable 编号", "why": "先运行 ap clients 找到当前客户端的编号，写入接入规则后再读一遍"})
    steps.append({"do": "ap import 项目路径", "why": "导入当前项目，再核对项目配置并确认信任"})
    return steps


def clients_overview(home: Path | None = None) -> dict:
    items = probe_clients(home)
    agents = [x for x in items if x["category"] == "agent"]
    return {"clients": items, "summary": {
        "agents": len(agents), "installed": sum(x["installed"] for x in agents), "provisioned": sum(x["provisioned"] for x in agents),
        "orcaReady": any(x["id"] == "orca" and x["installed"] for x in items),
        "missingTools": [x["id"] for x in items if x["category"] == "tool" and not x["installed"]]}}


# ---------- 受管规则块 ----------

def _write(path: Path, data: bytes, mode: int) -> None:
    """先写同目录的临时文件再替换，中途失败时原文件不变。"""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _with_block(old: bytes) -> bytes:
    nl = b"\r\n" if b"\r\n" in old else b"\n"
    block = RULES.encode().replace(b"\n", nl)
    if at := _marks(old):
        return old[:at[0]] + block + old[at[1]:]
    return (old + nl if old else b"") + block + nl


def _without_block(old: bytes) -> bytes:
    """与 _with_block 相反：去掉受管块和写入时加的前后各一个换行，其余一字不动。"""
    if not (at := _marks(old)):
        return old
    nl = b"\r\n" if b"\r\n" in old else b"\n"
    head, tail = old[:at[0]], old[at[1]:].removeprefix(nl)
    trimmed = head.removesuffix(nl)
    # 块后面有用户后来加的内容时，保留分隔两段的换行
    return (trimmed if not tail or trimmed.endswith(nl) else head) + tail


def provision_clients(client_ids: list[str], enable: bool = True, home: Path | None = None) -> list[dict]:
    """给指定的客户端写入或移除受管规则块。全部检查通过后才开始写。"""
    if not client_ids:
        raise Refused("请至少指定一个要配置的客户端")
    home, known = home or Path.home(), {c["id"]: c for c in CLIENTS}
    if bad := [x for x in client_ids if x not in known]:
        raise Refused(f"不认识的客户端：{'、'.join(map(str, bad))}", next="用 ap clients 查看支持的客户端")
    if bad := [x for x in client_ids if not known[x].get("config")]:
        raise Refused(f"不支持写入规则的客户端：{'、'.join(bad)}", next="只能指定 supportsProvision 为 true 的客户端")
    plan = []
    for cid in dict.fromkeys(client_ids):
        shown = home / known[cid]["config"]
        path = shown.resolve()  # 规则文件可能是指向 dotfiles 的链接，改真实文件，保留链接
        try:
            old, mode = (path.read_bytes(), path.stat().st_mode & 0o777) if path.exists() else (None, 0o644)
        except OSError as e:
            raise Refused(f"读不到 {shown}：{e.strerror}") from e
        plan.append((cid, shown, path, old, _with_block(old or b"") if enable else _without_block(old or b""), mode))
    done = []
    for cid, shown, path, old, new, mode in plan:
        changed = new != (old or b"")
        backup = path.with_name(path.name + ".gatehelm.bak") if changed and old is not None else None
        if changed:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                if backup:
                    _write(backup, old, 0o600)
                _write(path, new, mode)
            except OSError as e:
                raise Refused(f"写入 {shown} 失败：{e.strerror}", [f"已处理：{'、'.join(x['id'] for x in done) or '无'}"]) from e
        done.append({"id": cid, "configPath": str(shown), "changed": changed, "provisioned": enable, "backup": str(backup) if backup else None})
    return done


def client_options(enable, disable, call):
    if enable and disable:
        raise Refused("--enable 和 --disable 只能选一个")
    if enable or disable:
        return {"results": call("clients_provision", client_ids=enable or disable, enable=bool(enable))["results"]}
    return clients_overview()


# ---------- 全局命令 ----------

def install_local(worker: bool, bin_dir: str | None) -> dict:
    if worker:
        raise Refused("Worker 不能安装全局命令")
    return {"ok": True, **install_cli_shim(Path(bin_dir).expanduser().absolute() if bin_dir else None)}


def _in_path(folder: Path) -> bool:
    return any(x and Path(x).expanduser().resolve() == folder.resolve() for x in os.environ.get("PATH", "").split(os.pathsep))


def _ours(path: Path) -> bool:
    try:
        head = path.read_bytes()[:200].decode(errors="replace").splitlines()
        return any(x in head for x in SHIM_MARKS)
    except OSError:
        return False


def shim_status(bin_dir: Path | None = None) -> dict:
    folder = bin_dir or Path.home() / ".local" / "bin"
    paths = [folder / x for x in SHIMS]
    ok = _in_path(folder)
    return {"installed": all(_ours(x) and os.access(x, os.X_OK) for x in paths), "binDir": str(folder), "paths": [str(x) for x in paths], "inPath": ok,
            "pathHint": "" if ok else f"把这一行加到 ~/.zshrc 或 ~/.bashrc，再重新打开终端：export PATH={shlex.quote(str(folder))}:\"$PATH\""}


# 更新期间可能没有虚拟环境，先用数据目录里的独立解释器入口等待。入口恰好已清理时直接放行。
UPDATE_GUARD = '''if [ -x "$AP_HOME/data/update-active" ]; then
  case "$1" in update|up|serve) exec "$AP_HOME/data/update-active" "$@" ;; esac
  "$AP_HOME/data/update-active" wait || [ ! -e "$AP_HOME/data/update-active" ] || exit 2
fi
'''


def install_cli_shim(bin_dir: Path | None = None) -> dict:
    """安装全局命令 ap 和 gatehelm，指向当前运行的这一份。已设置的环境变量优先。"""
    source = install_mode() == "source"
    if source and bin_dir is None:
        raise Refused("源码仅供调试，不能覆盖安装版的全局命令", next="请用 --bin-dir 指定独立的调试目录")
    folder = bin_dir or Path.home() / ".local" / "bin"
    if taken := [str(folder / x) for x in SHIMS if os.path.lexists(folder / x) and not _ours(folder / x)]:
        raise Refused("已有同名命令，不是由 Gatehelm 安装的，没有覆盖", taken, "确认不再需要后移走这些文件，再重试")
    lines = ["#!/bin/sh", SHIM_MARK]
    if source:
        # 下方会补 AP_HOME，须同时保留调试端口。调用者另给目录时由配置重新决定端口。
        lines.append(f'[ -n "${{AP_HOME:-}}" ] || export AP_PORT="${{AP_PORT:-{PORT}}}"')
    for key, value in (("AP_HOME", ROOT), ("AP_WEB", WEB), ("AP_TOOLKITS", TOOLKITS)):
        lines.append(f'[ -n "${{{key}:-}}" ] || {key}={shlex.quote(str(Path(value).absolute()))}')
    # 字节码缓存放到数据目录，避免往已签名的 App 包里写文件
    lines.append('[ -n "${PYTHONPYCACHEPREFIX:-}" ] || PYTHONPYCACHEPREFIX="$AP_HOME/pycache"')
    # -P：不从当前目录导入模块，避免在项目里运行时加载到项目自己的同名文件
    lines.append("export AP_HOME AP_WEB AP_TOOLKITS PYTHONPYCACHEPREFIX")
    if not source:
        lines.append(UPDATE_GUARD)
    lines += [f'exec {shlex.quote(sys.executable)} -P -m ap "$@"', ""]
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for x in SHIMS:
            _write(folder / x, "\n".join(lines).encode(), 0o755)
    except OSError as e:
        raise Refused(f"写入 {folder} 失败：{e.strerror}") from e
    return shim_status(folder)


# ---------- 新版本 ----------

SEMVER = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(?:[-+][0-9A-Za-z.+-]+)?")
TTL_OK, TTL_FAILED = 3600, 300
_latest: dict[tuple[str, str, str, str], tuple[float, dict]] = {}
_DIRECT = {"all://127.0.0.1": None, "all://localhost": None, "all://[::1]": None}


def semver(text: str) -> tuple[int, int, int]:
    m = SEMVER.fullmatch(str(text).strip())
    if not m:
        raise ValueError(f"版本号格式不正确：{str(text)[:40]}")
    return int(m[1]), int(m[2]), int(m[3])


async def _auto_latest(url: str, proxy: str | None) -> httpx.Response:
    # HTTPX 的超时按连接和每次读写分别计算，另限制包括重定向在内的总等待时间。
    async with asyncio.timeout(30), httpx.AsyncClient(timeout=30, follow_redirects=True, trust_env=False, proxy=proxy, mounts=_DIRECT) as client:
        return await client.get(url)


def check_latest_version(url: str = LATEST_JSON_URL, current: str = APP_VERSION, force: bool = False,
                         mode: str | None = None, *, auto: bool = False) -> dict:
    """查询最新版本。成功的结果缓存 1 小时，失败的缓存 5 分钟；任何失败都写进 error，不抛出。"""
    if url == LATEST_JSON_URL and (base := os.getenv("GATEHELM_BASE_URL")):
        url = base.rstrip("/") + "/latest/download/latest.json"
    run_mode = mode or install_mode()
    saved = updater.saved_proxy(DATA) if run_mode == "installed" else ""
    key = (url, current, run_mode, saved)
    hit = _latest.get(key)
    if hit and not force and time.monotonic() < hit[0]:
        return hit[1]
    r = {"current": current, "latest": None, "hasUpdate": False, "installMode": run_mode, "releaseUrl": f"{REPO_URL}/releases", "websiteUrl": WEBSITE_URL, "notes": "",
         "installCmd": "" if run_mode == "source" else INSTALL_CMD, "checkedAt": int(time.time() * 1000), "error": None}
    env_proxy = None
    try:
        env_proxy, proxy = updater.update_proxies(url, saved)
        if env_proxy:
            # httpx 自动加载环境会同时初始化未选中的 SOCKS 代理，还可能读取系统代理。
            proxy = env_proxy if "://" in env_proxy else f"http://{env_proxy}"
            if proxy.lower().startswith(("socks://", "socks4://", "socks4a://", "socks5://", "socks5h://")):
                raise Refused("查询失败：查询新版不支持 SOCKS 代理。请改用 HTTP 代理，或取消代理环境变量后用 ap update --proxy 设置")
        if auto:
            got = asyncio.run(_auto_latest(url, proxy))
        else:
            with httpx.Client(timeout=5, follow_redirects=True, trust_env=False, proxy=proxy, mounts=_DIRECT) as client:
                got = client.get(url)
        got.raise_for_status()
        data = got.json()
        if not isinstance(data, dict):
            raise ValueError("版本信息的格式不正确")
        new = semver(data.get("version") or data.get("tag_name") or "")
        latest = ".".join(map(str, new))
        link = str(data.get("releaseUrl") or data.get("html_url") or "")
        # 链接会显示在看板上，只接受本项目仓库的地址
        r |= {"latest": latest, "hasUpdate": new > semver(current), "notes": str(data.get("notes") or data.get("body") or "")[:4000],
              "releaseUrl": link if link.startswith(f"{REPO_URL}/") else f"{REPO_URL}/releases/tag/v{latest}"}
    except Refused as e:
        r["error"] = e.message
    except httpx.HTTPStatusError as e:
        r["error"] = "还没有发布版本" if e.response.status_code == 404 else f"查询失败：HTTP {e.response.status_code}"
    except (httpx.TimeoutException, TimeoutError):
        r["error"] = "查询超时"
    except Exception as e:
        # 代理地址解析错误和代理响应可能包含账号密码，不能写入更新记录。
        r["error"] = (f"查询失败：{type(e).__name__}，请检查环境代理和网络" if env_proxy
                      else f"查询失败：{str(e)[:120] or type(e).__name__}")
    _latest[key] = (time.monotonic() + (TTL_FAILED if r["error"] else TTL_OK), r)
    return r


# ---------- 客户端命令 ----------

@command
def clients_provision(actor: Actor, client_ids: list[str], enable: bool = True) -> dict:
    """写入或移除各客户端的全局规则。"""
    require_manager(actor)
    return {"ok": True, "results": provision_clients(client_ids, enable), **clients_overview()}


@command
def install_cli(actor: Actor) -> dict:
    """安装全局命令。"""
    require_manager(actor)
    return {"ok": True, **install_cli_shim()}
