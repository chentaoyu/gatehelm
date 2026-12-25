"""Agent 客户端：只读探测、经用户勾选后写入受管规则块、安装全局命令、检查新版本。"""
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
from pathlib import Path

import httpx

from .config import APP_VERSION, LATEST_JSON_URL, REPO_URL, ROOT, TOOLKITS, WEB, WEBSITE_URL, Refused
from .core import Actor, command

BEGIN_MARK = "<!-- gatehelm:begin -->"
END_MARK = "<!-- gatehelm:end -->"
SHIM_MARK = "# gatehelm-shim"
SHIM_MARKS = (SHIM_MARK, "# gatehelm-managed")  # 后一个是桌面 App 早期写入的标记，只识别，不再写
SHIMS = ("ap", "gatehelm")
INSTALL_CMD = "curl -fsSL https://chentaoyu.github.io/gatehelm/install.sh | bash"

RULES = f"""{BEGIN_MARK}
## Gatehelm（闸舵）接入规则

本机用 Gatehelm 统一管理多个项目的任务、派工、验证和发布。用户要求推进已导入的项目时，按下面的规则使用全局命令 `ap`（与 `gatehelm` 等价）。项目自己的 AGENTS.md 或 CLAUDE.md 优先。

- **接班**：新会话先运行 `ap resume <项目> --claim`，读取检查点、在途任务和下一步。服务没有运行时用 `ap up`，异常时用 `ap doctor` 自检。
- **主控不越位**：主会话只做需求对齐、拆单、派工和验收，不自己改业务代码，除非用户当轮明确要求。
- **异构审查**：实现和审查由不同的 Worker 完成，审查者使用不同的模型家族，不能自写自审。
- **流程**：`ap add` 建任务 → `ap dispatch <任务> --auto` 派工 → `ap test <任务> --wait` 验证 → `ap dispatch <任务> --review --auto` 审查 → `ap accept`、`ap close` 验收 → `ap release <项目> <环境>` 发布。
- **被拒绝时**：按返回的 `missing` 和 `next` 补齐，不绕过门禁。你是被派出的 Worker 时，只用任务书里给的专用命令。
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


def _provisioned(path: Path) -> bool:
    try:
        return _marks(path.read_bytes()) is not None
    except (OSError, Refused):
        return False


def probe_clients(home: Path | None = None) -> list[dict]:
    """列出支持的客户端和基础工具的安装、接入情况。只读，不启动任何程序。"""
    home = home or Path.home()
    rows = []
    for c in CLIENTS:
        binary, config = _locate(c, home), home / c["config"] if c.get("config") else None
        rows.append({"id": c["id"], "name": c["name"], "tier": c["tier"], "category": c.get("category", "agent"), "installed": bool(binary), "binaryPath": binary,
                     "configPath": str(config or ""), "supportsProvision": bool(config), "provisioned": bool(config and _provisioned(config)),
                     "installHint": c["hint"], "summary": c["summary"]})
    return rows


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
    """给勾选的客户端写入或移除受管规则块。全部检查通过后才开始写。"""
    if not client_ids:
        raise Refused("请至少勾选一个要配置的客户端")
    home, known = home or Path.home(), {c["id"]: c for c in CLIENTS}
    if bad := [x for x in client_ids if x not in known]:
        raise Refused(f"不认识的客户端：{'、'.join(map(str, bad))}", next="用 ap clients 查看支持的客户端")
    if bad := [x for x in client_ids if not known[x].get("config")]:
        raise Refused(f"不支持写入规则的客户端：{'、'.join(bad)}", next="只能勾选 supportsProvision 为 true 的客户端")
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
        if changed:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                _write(path, new, mode)
            except OSError as e:
                raise Refused(f"写入 {shown} 失败：{e.strerror}", [f"已处理：{'、'.join(x['id'] for x in done) or '无'}"]) from e
        done.append({"id": cid, "configPath": str(shown), "changed": changed, "provisioned": enable})
    return done


# ---------- 全局命令 ----------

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


def install_cli_shim(bin_dir: Path | None = None) -> dict:
    """安装全局命令 ap 和 gatehelm，指向当前运行的这一份。已设置的环境变量优先。"""
    folder = bin_dir or Path.home() / ".local" / "bin"
    if taken := [str(folder / x) for x in SHIMS if os.path.lexists(folder / x) and not _ours(folder / x)]:
        raise Refused("已有同名命令，不是由 Gatehelm 安装的，没有覆盖", taken, "确认不再需要后移走这些文件，再重试")
    lines = ["#!/bin/sh", SHIM_MARK]
    for key, value in (("AP_HOME", ROOT), ("AP_WEB", WEB), ("AP_TOOLKITS", TOOLKITS)):
        lines.append(f'[ -n "${{{key}:-}}" ] || {key}={shlex.quote(str(Path(value).absolute()))}')
    # 字节码缓存放到数据目录，避免往已签名的 App 包里写文件
    lines.append('[ -n "${PYTHONPYCACHEPREFIX:-}" ] || PYTHONPYCACHEPREFIX="$AP_HOME/pycache"')
    # -P：不从当前目录导入模块，避免在项目里运行时加载到项目自己的同名文件
    lines += ["export AP_HOME AP_WEB AP_TOOLKITS PYTHONPYCACHEPREFIX", f'exec {shlex.quote(sys.executable)} -P -m ap "$@"', ""]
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
_latest: dict[tuple[str, str], tuple[float, dict]] = {}


def semver(text: str) -> tuple[int, int, int]:
    m = SEMVER.fullmatch(str(text).strip())
    if not m:
        raise ValueError(f"版本号格式不正确：{str(text)[:40]}")
    return int(m[1]), int(m[2]), int(m[3])


def check_latest_version(url: str = LATEST_JSON_URL, current: str = APP_VERSION, force: bool = False) -> dict:
    """查询最新版本。成功的结果缓存 1 小时，失败的缓存 5 分钟；任何失败都写进 error，不抛出。"""
    hit = _latest.get((url, current))
    if hit and not force and time.monotonic() < hit[0]:
        return hit[1]
    r = {"current": current, "latest": None, "hasUpdate": False, "releaseUrl": f"{REPO_URL}/releases", "websiteUrl": WEBSITE_URL, "notes": "",
         "installCmd": INSTALL_CMD, "checkedAt": int(time.time() * 1000), "error": None}
    try:
        got = httpx.get(url, timeout=5, follow_redirects=True)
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
    except httpx.HTTPStatusError as e:
        r["error"] = "还没有发布版本" if e.response.status_code == 404 else f"查询失败：HTTP {e.response.status_code}"
    except httpx.TimeoutException:
        r["error"] = "查询超时"
    except Exception as e:
        r["error"] = f"查询失败：{str(e)[:120] or type(e).__name__}"
    _latest[(url, current)] = (time.monotonic() + (TTL_FAILED if r["error"] else TTL_OK), r)
    return r


# ---------- 看板操作 ----------

def _user_only(actor: Actor, what: str) -> None:
    if actor.kind != "user":
        raise Refused(f"只有用户能{what}", next="请用户在看板里操作")


@command
def clients_provision(actor: Actor, client_ids: list[str], enable: bool = True) -> dict:
    """按用户在看板上的勾选，写入或移除各客户端的全局规则。"""
    _user_only(actor, "修改客户端的全局规则")
    return {"ok": True, "results": provision_clients(client_ids, enable), **clients_overview()}


@command
def install_cli(actor: Actor) -> dict:
    """安装全局命令。"""
    _user_only(actor, "安装全局命令")
    return {"ok": True, **install_cli_shim()}
