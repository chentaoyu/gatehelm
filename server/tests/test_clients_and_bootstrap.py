"""路径解耦、客户端探测与受管规则块、全局命令、版本检查、隐私扫描。所有写入都在临时用户目录里。"""
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import httpx
import pytest
from conftest import SH, Platform

from ap import clients, config
from ap.config import Refused
from ap.core import COMMANDS, Actor

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "server" / "src"
CLAUDE = ".claude/CLAUDE.md"


def python(code, cwd, **env):
    keep = {k: v for k, v in os.environ.items() if k not in ("AP_HOME", "AP_WEB", "AP_TOOLKITS", "XDG_DATA_HOME")}
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=cwd, env=keep | {"PYTHONPATH": str(SRC)} | env)
    assert r.returncode == 0, r.stderr
    return r.stdout.splitlines()


def rules(home, name=CLAUDE, data=None):
    path = home / name
    if data is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return path


# ---------- 品牌与路径 ----------

def test_brand_matches_package_metadata():
    meta = tomllib.loads((REPO / "server/pyproject.toml").read_text())["project"]
    assert (meta["name"], meta["version"]) == ("gatehelm", config.APP_VERSION) == ("gatehelm", "1.0.0")
    assert meta["scripts"] == {"ap": "ap.cli:app", "gatehelm": "ap.cli:app"}
    lock = tomllib.loads((REPO / "server/uv.lock").read_text())["package"]
    assert [x["version"] for x in lock if x["name"] == "gatehelm"] == [config.APP_VERSION]
    assert config.REPO_URL.endswith(config.REPO_SLUG) and config.LATEST_JSON_URL.startswith(config.REPO_URL)


def test_paths_follow_environment_then_repo(tmp_path):
    show = "from ap import config as c; print(c.ROOT, c.DATA, c.WEB, c.TOOLKITS, sep='\\n')"
    assert python(show, tmp_path) == [str(REPO), str(REPO / "data"), str(REPO / "web/dist"), str(REPO / "toolkits")]
    assert python(show, tmp_path, AP_HOME="/a", AP_WEB="/b", AP_TOOLKITS="/c") == ["/a", "/a/data", "/b", "/c"]


@pytest.mark.parametrize("platform,xdg,want", [
    ("darwin", None, "Library/Application Support/Gatehelm"),
    ("linux", None, ".local/share/gatehelm"),
    ("linux", "xdg", "xdg/gatehelm"),
])
def test_installed_copy_uses_user_data_dir(tmp_path, monkeypatch, platform, xdg, want):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(config.sys, "platform", platform)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    if xdg:
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / xdg))
    assert config.default_home(tmp_path / "lib") == tmp_path / want


# ---------- 探测 ----------

def test_probe_reports_tiers_and_never_writes(tmp_path, monkeypatch):
    home, tools = tmp_path / "user", tmp_path / "bin"
    home.mkdir()
    tools.mkdir()
    for name in ("claude", "my-orca"):
        (tools / name).write_text("#!/bin/sh\n")
        (tools / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(tools))
    monkeypatch.setenv("ORCA_CLI_COMMAND", str(tools / "my-orca"))
    rows = {x["id"]: x for x in clients.probe_clients(home)}
    assert {k: v["tier"] for k, v in rows.items()} == {
        "orca": 1, "claude": 1, "codex": 1, "antigravity": 1, "opencode": 2, "dsh": 2, "gemini": 3, "cursor": 3, "windsurf": 3, "aider": 3,
        "git": 0, "uv": 0, "docker": 0, "kubectl": 0}
    assert all(set(x) == {"id", "name", "tier", "category", "installed", "binaryPath", "configPath", "supportsProvision", "provisioned", "installHint", "summary"}
               for x in rows.values())
    assert {x["category"] for x in rows.values()} == {"agent", "runtime", "tool"}
    assert rows["claude"]["installed"] and rows["claude"]["binaryPath"] == str(tools / "claude")
    assert rows["orca"]["binaryPath"] == str(tools / "my-orca")
    assert {k: v["configPath"] for k, v in rows.items() if v["supportsProvision"]} == {
        "claude": str(home / CLAUDE), "codex": str(home / ".codex/AGENTS.md"), "antigravity": str(home / ".gemini/AGENTS.md"),
        "opencode": str(home / ".config/opencode/AGENTS.md"), "gemini": str(home / ".gemini/GEMINI.md")}
    assert not any(x["provisioned"] for x in rows.values()) and list(home.iterdir()) == []


# ---------- 受管规则块 ----------

@pytest.mark.parametrize("original", [
    b"", b"# mine\n", b"# mine", b"# mine\n\n\n", b"a\r\nb\r\n", b"\xff\xfe raw \x00 bytes\n", "中文规则\n\n- 一\n".encode(),
], ids=["empty", "normal", "no_final_newline", "blank_tail", "crlf", "not_utf8", "chinese"])
def test_provision_round_trip_keeps_user_content(tmp_path, original):
    path = rules(tmp_path, data=original)
    path.chmod(0o600)
    first = clients.provision_clients(["claude"], home=tmp_path)
    assert first == [{"id": "claude", "configPath": str(path), "changed": True, "provisioned": True}]
    text = path.read_bytes()
    assert text.startswith(original) and text.count(clients.BEGIN_MARK.encode()) == text.count(clients.END_MARK.encode()) == 1
    assert "ap resume <项目> --claim".encode() in text
    assert next(x for x in clients.probe_clients(tmp_path) if x["id"] == "claude")["provisioned"]
    # 重复写入不变
    assert not clients.provision_clients(["claude"], home=tmp_path)[0]["changed"] and path.read_bytes() == text
    assert clients.provision_clients(["claude"], enable=False, home=tmp_path)[0]["changed"]
    assert path.read_bytes() == original and path.stat().st_mode & 0o777 == 0o600
    assert [x.name for x in path.parent.iterdir()] == ["CLAUDE.md"]  # 没有留下临时文件


def test_old_block_is_updated_in_place(tmp_path):
    path = rules(tmp_path, data=f"before\n\n{clients.BEGIN_MARK}\n旧规则\n{clients.END_MARK}\nafter\n".encode())
    clients.provision_clients(["claude"], home=tmp_path)
    assert path.read_text() == f"before\n\n{clients.RULES}\nafter\n"
    clients.provision_clients(["claude"], enable=False, home=tmp_path)
    assert path.read_text() == "before\nafter\n"


def test_provision_creates_missing_files_but_removal_does_not(tmp_path):
    clients.provision_clients(["codex", "gemini", "codex"], home=tmp_path)
    assert (tmp_path / ".codex/AGENTS.md").read_text() == (tmp_path / ".gemini/GEMINI.md").read_text() == clients.RULES + "\n"
    assert not (tmp_path / ".claude").exists() and not (tmp_path / ".gemini/AGENTS.md").exists()  # 没勾选的不动
    assert not clients.provision_clients(["claude"], enable=False, home=tmp_path)[0]["changed"]
    assert not (tmp_path / ".claude").exists()


def test_provision_follows_symlinked_dotfiles(tmp_path):
    real = rules(tmp_path, "dotfiles/claude.md", b"mine\n")
    link = tmp_path / CLAUDE
    link.parent.mkdir()
    link.symlink_to(real)
    clients.provision_clients(["claude"], home=tmp_path)
    assert link.is_symlink() and clients.BEGIN_MARK in real.read_text()


@pytest.mark.parametrize("ids", [[], ["claude", "nope"], ["claude", "orca"], ["claude", "cursor"], ["../../etc"]])
def test_provision_refuses_and_writes_nothing(tmp_path, ids):
    for enable in (True, False):
        with pytest.raises(Refused):
            clients.provision_clients(ids, enable, home=tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("body", [
    f"{clients.BEGIN_MARK}\nmine\n", f"mine\n{clients.END_MARK}\n", f"{clients.END_MARK}\n{clients.BEGIN_MARK}\n", f"{clients.RULES}\nmine\n{clients.RULES}\n",
], ids=["no_end", "no_begin", "reversed", "twice"])
def test_damaged_marks_are_left_alone(tmp_path, body):
    path = rules(tmp_path, data=body.encode())
    for enable in (True, False):
        with pytest.raises(Refused):
            clients.provision_clients(["codex", "claude"], enable, home=tmp_path)
    assert path.read_text() == body and not (tmp_path / ".codex").exists()


def test_failed_replace_keeps_original(tmp_path, monkeypatch):
    path = rules(tmp_path, data=b"mine\n")

    def broken(*_):
        raise PermissionError(13, "denied")
    monkeypatch.setattr(clients.os, "replace", broken)
    with pytest.raises(Refused):
        clients.provision_clients(["claude"], home=tmp_path)
    assert path.read_bytes() == b"mine\n" and [x.name for x in path.parent.iterdir()] == ["CLAUDE.md"]


# ---------- 权限与接口 ----------

@pytest.mark.parametrize("kind", ["agent", "worker"])
def test_only_user_may_touch_home(tmp_path, monkeypatch, kind):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name, args in (("clients_provision", {"client_ids": ["claude"]}), ("install_cli", {})):
        with pytest.raises(Refused, match="只有用户"):
            COMMANDS[name](Actor(kind), **args)
    assert list(tmp_path.iterdir()) == []


@pytest.fixture
def desk(tmp_path):
    """真实服务，用户目录换成临时目录。"""
    x = Platform(tmp_path / "home")
    x.user = tmp_path / "user"
    x.user.mkdir()
    x.env["HOME"] = str(x.user)
    x.ap("up")
    yield x
    x.ap("down")


def test_api_and_cli(desk):
    def get(path):
        r = httpx.get(desk.url + path, trust_env=False)
        assert r.status_code == 200, r.text
        return r.json()

    meta = get("/api/meta")
    assert meta == {"name": "Gatehelm", "version": "1.0.0", "repoUrl": config.REPO_URL, "websiteUrl": config.WEBSITE_URL, "home": str(desk.home),
                    "cliInstalled": False, "cliInPath": False, "cliBinDir": str(desk.user / ".local/bin")}
    assert desk.ap("version")["version"] == "1.0.0"
    listed = get("/api/clients")
    assert listed["summary"]["provisioned"] == 0 and len(desk.ap("clients")["clients"]) == len(listed["clients"]) == 14

    # 主会话的令牌不能改用户目录，看板可以
    token = {"Authorization": f"Bearer {(desk.home / 'data/token').read_text()}"}
    for name, args in (("clients_provision", {"client_ids": ["claude"]}), ("install_cli", {})):
        r = httpx.post(f"{desk.url}/api/do/{name}", json=args, headers=token, trust_env=False)
        assert r.status_code == 409 and "只有用户" in r.json()["error"]
        assert httpx.post(f"{desk.url}/api/do/{name}", json=args, trust_env=False).status_code == 401
    assert not (desk.user / CLAUDE).exists() and not (desk.user / ".local").exists()

    assert desk.web("clients_provision", client_ids=[]).status_code == 409
    r = desk.web("clients_provision", client_ids=["claude"])
    assert r.status_code == 200 and r.json()["results"][0]["changed"] and get("/api/clients")["summary"]["provisioned"] == 1
    assert clients.BEGIN_MARK in (desk.user / CLAUDE).read_text()
    assert desk.web("clients_provision", client_ids=["claude"], enable=False).status_code == 200
    assert (desk.user / CLAUDE).read_text() == ""
    assert desk.web("install_cli").json()["installed"] and get("/api/meta")["cliInstalled"]


# ---------- 全局命令 ----------

def test_cli_shim_runs_from_any_directory(tmp_path, monkeypatch):
    bin_dir, project = tmp_path / "my bin", tmp_path / "project"
    monkeypatch.setattr(clients, "ROOT", tmp_path / "it's home")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    r = clients.install_cli_shim(bin_dir)
    assert r["installed"] and not r["inPath"] and str(bin_dir) in r["pathHint"]
    assert r["binDir"] == str(bin_dir) and r["paths"] == [str(bin_dir / "ap"), str(bin_dir / "gatehelm")]
    # 当前目录里有同名模块时也不会加载它
    (project / "ap").mkdir(parents=True)
    (project / "ap/__init__.py").write_text("raise SystemExit('loaded project code')\n")
    base = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(SRC)}
    for path in r["paths"]:
        assert Path(path).stat().st_mode & 0o777 == 0o755
        out = subprocess.run([path, "version"], capture_output=True, text=True, cwd=project, env=base)
        assert out.returncode == 0 and str(tmp_path / "it's home") in out.stdout, out.stderr
    out = subprocess.run([r["paths"][0], "version"], capture_output=True, text=True, cwd=project, env=base | {"AP_HOME": str(tmp_path / "other")})
    assert str(tmp_path / "other") in out.stdout  # 已设置的环境变量优先
    monkeypatch.setenv("PATH", f"/usr/bin:{bin_dir}")
    again = clients.install_cli_shim(bin_dir)
    assert again["inPath"] and again["pathHint"] == ""


def test_cli_shim_never_overwrites_foreign_command(tmp_path):
    (tmp_path / "gatehelm").write_text("#!/bin/sh\necho mine\n")
    with pytest.raises(Refused) as e:
        clients.install_cli_shim(tmp_path)
    assert e.value.missing == [str(tmp_path / "gatehelm")]
    assert "mine" in (tmp_path / "gatehelm").read_text() and not (tmp_path / "ap").exists()


@pytest.mark.parametrize("mark,ours", [("# gatehelm-shim", True), ("# gatehelm-managed", True), ("# gatehelm-shimmy", False), ("echo '# gatehelm-shim'", False)])
def test_cli_shim_upgrades_both_marks(tmp_path, mark, ours):
    """后台和桌面 App 写的脚本互相认得，都能原地升级；不是独立标记行的不算。"""
    for name in clients.SHIMS:
        (tmp_path / name).write_text(f"#!/bin/sh\n{mark}\nexec old \"$@\"\n")
        (tmp_path / name).chmod(0o755)
    assert clients.shim_status(tmp_path)["installed"] is ours
    if not ours:
        with pytest.raises(Refused):
            clients.install_cli_shim(tmp_path)
        return
    assert clients.install_cli_shim(tmp_path)["installed"]
    for name in clients.SHIMS:
        text = (tmp_path / name).read_text()
        assert text.splitlines()[1] == "# gatehelm-shim" and "exec old" not in text and "gatehelm-managed" not in text
    assert sorted(x.name for x in tmp_path.iterdir()) == ["ap", "gatehelm"]


def test_cli_shim_keeps_bytecode_out_of_app_bundle(tmp_path, monkeypatch):
    bundle, home = tmp_path / "Gatehelm.app", tmp_path / "my home"
    shutil.copytree(SRC / "ap", bundle / "ap", ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(clients, "ROOT", home)
    clients.install_cli_shim(tmp_path / "bin")

    def run(**more):
        r = subprocess.run([tmp_path / "bin/ap", "version"], capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(bundle)} | more)
        assert r.returncode == 0, r.stderr
        return not list(bundle.rglob("*.pyc"))
    assert run() and list((home / "pycache").rglob("ap/cli.*.pyc"))
    assert run(AP_HOME=str(tmp_path / "other")) and list((tmp_path / "other/pycache").rglob("ap/cli.*.pyc"))  # 跟随实际的数据目录
    assert run(PYTHONPYCACHEPREFIX=str(tmp_path / "mine")) and list((tmp_path / "mine").rglob("ap/cli.*.pyc"))  # 已设置的优先


def test_install_cli_command(tmp_path):
    env = os.environ | SH | {"HOME": str(tmp_path), "AP_HOME": str(tmp_path / "data-home"), "PYTHONPATH": str(SRC)}
    run = lambda **more: subprocess.run([sys.executable, "-m", "ap", "install-cli"], capture_output=True, text=True, env=env | more)  # noqa: E731
    assert run(AP_TOKEN_FILE=str(tmp_path / "token")).returncode == 2 and not (tmp_path / ".local").exists()
    assert run().returncode == 0 and (tmp_path / ".local/bin/ap").exists()


# ---------- 新版本 ----------

@pytest.fixture
def feed(monkeypatch):
    """替换网络请求。feed(值) 设置下一次的返回，feed.calls 是请求次数。"""
    def serve(reply):
        serve.reply = reply
    serve.calls = 0

    def get(url, **kw):
        serve.calls += 1
        assert kw == {"timeout": 5, "follow_redirects": True}
        if isinstance(serve.reply, Exception):
            raise serve.reply
        return httpx.Response(request=httpx.Request("GET", url), **serve.reply)
    monkeypatch.setattr(clients.httpx, "get", get)
    monkeypatch.setattr(clients, "_latest", {})
    return serve


@pytest.mark.parametrize("latest,current,newer", [
    ("1.10.0", "1.9.0", True), ("1.9.0", "1.10.0", False), ("v2.0.0", "1.99.99", True), ("1.0.0", "1.0.0", False), ("1.0.10", "1.0.9", True),
])
def test_version_compares_as_integers(feed, latest, current, newer):
    feed({"status_code": 200, "json": {"version": latest}})
    r = clients.check_latest_version(current=current)
    assert r["hasUpdate"] is newer and r["error"] is None and r["latest"] == latest.lstrip("v") and r["current"] == current


def test_version_reads_github_format_and_caches(feed):
    link = f"{config.REPO_URL}/releases/tag/v1.2.0"
    feed({"status_code": 200, "json": {"tag_name": "v1.2.0", "html_url": link, "body": "说明"}})
    r = clients.check_latest_version()
    assert (r["latest"], r["hasUpdate"], r["releaseUrl"], r["notes"]) == ("1.2.0", True, link, "说明")
    assert r["websiteUrl"] == config.WEBSITE_URL and r["installCmd"].endswith("install.sh | bash") and r["checkedAt"] > 0
    feed({"status_code": 200, "json": {"version": "1.3.0", "html_url": "https://evil.example/x"}})
    assert clients.check_latest_version()["latest"] == "1.2.0" and feed.calls == 1
    r = clients.check_latest_version(force=True)
    assert r["latest"] == "1.3.0" and feed.calls == 2 and r["releaseUrl"] == f"{config.REPO_URL}/releases/tag/v1.3.0"  # 不采用外部链接


@pytest.mark.parametrize("reply", [
    httpx.ConnectTimeout("slow"), httpx.ConnectError("offline"), OSError("no route"), {"status_code": 404}, {"status_code": 500}, {"status_code": 200, "text": "<html>"},
    {"status_code": 200, "json": ["1.2.0"]}, {"status_code": 200, "json": {}}, {"status_code": 200, "json": {"version": "latest"}},
], ids=["timeout", "offline", "os_error", "404", "500", "not_json", "list", "no_version", "bad_version"])
def test_version_failures_are_reported_not_raised(feed, reply):
    from fastapi.testclient import TestClient

    from ap import api
    feed(reply)
    r = TestClient(api.app, base_url=f"http://{next(iter(api.HOSTS))}").get("/api/update-check?force=1")
    assert r.status_code == 200 and r.json()["hasUpdate"] is False and r.json()["latest"] is None and r.json()["error"]


# ---------- 隐私 ----------

# 只用通用规则，不在这里写任何真实的名字、域名或地址。本机特有的词用环境变量 GATEHELM_PRIVATE_PATTERN（正则）补充
LEAKS = {
    "本机用户目录": re.compile(r"/Users/(?!(?:you|someone|user|name|example|Shared)(?![\w.-]))[\w.-]+"),
    "内网地址": re.compile(r"(?<![\d.])192\.168\.\d{1,3}\.\d{1,3}(?![\d.]*\d)"),
}


def leaks(text, extra=""):
    """返回 [(行号, 类型)]。不带原文，避免把私有内容写进测试日志。"""
    rules = LEAKS | ({"本机私有词": re.compile(extra, re.IGNORECASE)} if extra else {})
    return [(n, kind) for n, line in enumerate(text.splitlines(), 1) for kind, pat in rules.items() if pat.search(line)]


@pytest.mark.parametrize("text,found", [
    ("cd /Users/" + "alice/code", True), ("home: /Users/" + "bob", True), ("/Users/" + "you.know/x", True), ("http://192.168." + "7.8:80", True),
    ("/Users/you/project", False), ("/Users/someone", False), ("/Users/<name>/x", False), ("127.0.0.1 10.0.0.1", False), ("1.192.168." + "7.8", False),
])
def test_leak_rules(text, found):
    assert bool(leaks(text)) is found


def test_private_pattern_is_optional_and_never_printed():
    assert leaks("a\nAcme Corp") == [] and leaks("a\nAcme Corp", "acme") == [(2, "本机私有词")]


def test_no_private_data_in_tracked_files():
    extra = os.environ.get("GATEHELM_PRIVATE_PATTERN", "")
    names = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z"], capture_output=True, text=True, check=True).stdout.split("\0")
    files = [x for x in names if x and (REPO / x).is_file()]
    assert len(files) > 50
    found = [f"{x}:{n} {kind}" for x in files for n, kind in leaks((REPO / x).read_text(errors="replace"), extra)]
    assert not found, "\n".join(found)
    # 新增公开项目时在这里登记，防止误提交本机的私有项目配置
    assert {x.split("/")[1] for x in files if x.startswith("projects/")} == {"example-k8s", "market-daily"}
    sample = config.parse_config((REPO / "projects/example-k8s/project.yaml").read_text())
    assert sample["verify_profiles"]["docs_only"]["steps"] == ["卫生检查"]
