"""项目接入：指纹探测、6 种交付形态、接入接口与 Agent 起草。全部用临时仓库和假命令。"""
import json
import os
import shlex
import signal

import httpx
import pytest
import yaml
from conftest import Platform, git

from ap import onboarding
from ap.config import DELIVERY_MODES, Refused, checked_config, infer_delivery_mode, parse_config
from ap.core import Actor

K8S = """apiVersion: apps/v1
kind: Deployment
metadata: {name: api, namespace: demo}
spec:
  template:
    spec:
      containers: [{name: server, image: x}]
---
apiVersion: v1
kind: Service
metadata: {name: api}
"""
PACKAGE = {"name": "sample", "private": True, "scripts": {"test": "vitest", "typecheck": "tsc", "build": "vite build"}}
COMPOSE = """services:
  web:
    build: ./web
    image: ${AP_IMAGE_WEB}
    ports: ["8080:80"]
  job_runner:
    build: {context: ., dockerfile: deploy/Dockerfile.job}
  db:
    image: postgres
"""


def make_repo(root, files: dict, name="sample-app"):
    repo = root / name
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    for path, body in (files or {"README.md": "# demo\n"}).items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body if isinstance(body, str) else json.dumps(body))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    return repo


def draft(repo, mode=None, **options):
    text, info = onboarding.build_project_draft(repo, "sample-app", "示例", mode, **options)
    cfg = checked_config(text)
    assert "待填写" not in text and infer_delivery_mode(cfg) == info["deliveryMode"]
    return cfg, info


def commands(cfg) -> list[str]:
    return [" ".join(x["cmd"]) if x.get("cmd") else f"use:{x['use']}" for x in cfg["verify"]]


BASE = {"tests": "platform", "verify": [{"name": "检查", "use": "hygiene"}]}
STEP = [{"name": "s", "cmd": ["true"]}]
ENVS = {
    "command": {"use": "command", "deploy": STEP, "rollback": STEP},
    "docker": {"use": "docker", "file": "compose.yaml"},
    "kubernetes": {"use": "kubernetes", "context": "c", "namespace": "n", "workloads": {"app": ["deployment/app"]}},
}


def dump(**extra) -> str:
    return yaml.safe_dump(BASE | extra)


# ---------- 配置 ----------

@pytest.mark.parametrize("mode", DELIVERY_MODES)
def test_every_mode_is_accepted(mode):
    extra = {} if mode == "merge_only" else {"environments": {"local": ENVS["command"]}}
    assert infer_delivery_mode(parse_config(dump(delivery_mode=mode, **extra))) == mode


def test_delivery_mode_validation_and_inference():
    services = {"app": {"image": "app"}}
    for use, mode in (("command", "custom_command"), ("docker", "docker_compose"), ("kubernetes", "kubernetes")):
        cfg = parse_config(dump(services=services, environments={"local": ENVS[use]}))  # 存量配置没有 delivery_mode
        assert "delivery_mode" not in cfg and infer_delivery_mode(cfg) == mode
    both = parse_config(dump(services=services, environments={"a": ENVS["docker"], "b": ENVS["kubernetes"]}))
    assert infer_delivery_mode(both) == "kubernetes"
    assert infer_delivery_mode(parse_config(dump())) == infer_delivery_mode(None) == "merge_only"
    for bad in ("other", None, ["merge_only"]):
        with pytest.raises(Refused, match="delivery_mode"):
            parse_config(dump(delivery_mode=bad))
    with pytest.raises(Refused, match="merge_only 时不应配置 environments"):
        parse_config(dump(delivery_mode="merge_only", environments={"local": ENVS["command"]}))


def test_checked_config_rejects_placeholder_and_bad_shapes():
    with pytest.raises(Refused, match="占位"):
        checked_config(dump(verify=[{"name": "测试", "cmd": ["待填写"]}]))
    with pytest.raises(Refused, match="结构不正确"):
        checked_config(dump(verify=[{"name": "测试", "use": ["pytest"]}]))


# ---------- 指纹与草案 ----------

def test_node_monorepo_with_pnpm(tmp_path):
    repo = make_repo(tmp_path, {"pnpm-lock.yaml": "", "pnpm-workspace.yaml": "packages: [web]\n", "package.json": {"private": True},
                                "web/package.json": PACKAGE, "web/src/a.test.ts": "", "node_modules/x/package.json": PACKAGE})
    cfg, info = draft(repo)
    assert info["recommendedMode"] == "merge_only" and info["stacks"] == ["node-pnpm"]
    assert commands(cfg) == ["pnpm install --frozen-lockfile", "pnpm --dir web run test", "pnpm --dir web run typecheck"]
    assert cfg["tests"] == "project" and cfg["test_files"] == ["**/*.test.*"]


@pytest.mark.parametrize(("lock", "pm", "install", "run"), [
    ("yarn.lock", "yarn", "yarn install --frozen-lockfile", "yarn run test"),
    ("bun.lock", "bun", "bun install --frozen-lockfile", "bun run test"),
    ("package-lock.json", "npm", "npm ci", "npm run test"),
    (None, "npm", "npm install", "npm run test"),
])
def test_node_package_managers(tmp_path, lock, pm, install, run):
    files = {"package.json": {"scripts": {"test": "node t.js"}}} | ({lock: "{}"} if lock else {})
    cfg, info = draft(make_repo(tmp_path, files))
    assert info["stacks"] == [f"node-{pm}"] and commands(cfg) == [install, run]
    assert cfg["test_files"] == ["**/package.json"] and any("test_files" in w for w in info["warnings"])


def test_python_uv_in_subdirectory(tmp_path):
    repo = make_repo(tmp_path, {"server/pyproject.toml": '[project]\nname = "x"\nversion = "1"\n[tool.ruff]\n',
                                "server/uv.lock": 'name = "pytest"\n', "server/tests/test_a.py": "def test_a():\n    pass\n"})
    cfg, info = draft(repo)
    assert info["stacks"] == ["python-uv", "pytest", "ruff"] and info["testFilesFound"] == 1
    assert commands(cfg) == ["uv run --directory server --frozen pytest", "uv run --directory server --frozen --with ruff ruff check ."]


def test_rust_go_and_empty_repo(tmp_path):
    cfg, info = draft(make_repo(tmp_path, {"Cargo.toml": '[package]\nname = "x"\n', "src/lib.rs": ""}, "rs"))
    assert info["stacks"] == ["rust"] and commands(cfg) == ["cargo test"] and cfg["test_files"] == ["**/*.rs"]
    cfg, info = draft(make_repo(tmp_path, {"go.mod": "module x\n", "a_test.go": ""}, "gogo"))
    assert info["stacks"] == ["go"] and commands(cfg) == ["go test ./..."] and cfg["test_files"] == ["**/*_test.go"]
    cfg, info = draft(make_repo(tmp_path, {}, "empty"))
    assert info["stacks"] == [] and cfg["verify"] == [{"name": "仓库基础检查", "use": "hygiene"}]
    assert any("补充测试" in w for w in info["warnings"])


def test_plain_python_sources_keep_platform_pytest(tmp_path):
    cfg, _ = draft(make_repo(tmp_path, {"calc.py": "x = 1\n"}))
    assert cfg["tests"] == "platform" and cfg["verify"] == [{"name": "单元测试", "use": "pytest", "path": "unit"}]


def test_repo_without_commits(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main", "bare-app")
    cfg, info = draft(tmp_path / "bare-app", "custom_command")
    assert "baseline" not in cfg["environments"]["custom"] and any("提交" in w for w in info["warnings"])


def test_compose_repo(tmp_path):
    repo = make_repo(tmp_path, {"compose.yaml": COMPOSE, "web/Dockerfile": "FROM scratch\n", "deploy/Dockerfile.job": "FROM scratch\n"})
    cfg, info = draft(repo)
    assert info["recommendedMode"] == "docker_compose" and {"docker", "docker-compose"} <= set(info["stacks"])
    assert cfg["services"] == {"web": {"image": "sample-app-web", "context": "web"}}
    assert cfg["environments"]["local"] == {"name": "本机 Compose", "use": "docker", "file": "compose.yaml"}
    assert any("job_runner" in w for w in info["warnings"])
    cfg, _ = draft(repo, env_url="http://127.0.0.1:8080")
    assert cfg["environments"]["local"]["health"]["url"] == "http://127.0.0.1:8080"


def test_kubernetes_repo(tmp_path):
    repo = make_repo(tmp_path, {"k8s/api.yaml": K8S, "k8s/tmpl.yaml": "{{ .Values }}: [", "Dockerfile": "FROM scratch\n"})
    cfg, info = draft(repo)
    env = cfg["environments"]["local"]
    assert info["recommendedMode"] == "kubernetes" and env["namespace"] == "demo" and env["block_paths"] == ["k8s/**"]
    assert env["workloads"] == {"api": ["deployment/api:server"]} and cfg["services"] == {"api": {"image": "sample-app-api"}}


def test_tauri_and_publishable_packages(tmp_path):
    tauri = make_repo(tmp_path, {"app/package.json": {"scripts": {"tauri": "tauri"}}, "app/pnpm-lock.yaml": "",
                                 "app/src-tauri/tauri.conf.json": {}, "app/src-tauri/Cargo.toml": "[package]\n"}, "desk")
    cfg, info = draft(tauri)
    env = cfg["environments"]["release"]
    assert info["recommendedMode"] == "package_release" and "tauri" in info["stacks"]
    assert env["production"] and env["approve"] == "user" and env["on_failure"] == "stop"
    assert env["deploy"][-1]["cmd"] == ["pnpm", "--dir", "app", "run", "tauri", "build"]
    assert env["rollback"][0]["cmd"][-1].endswith("exit 1")  # 没有真实退回命令时不能假装成功
    npm = make_repo(tmp_path, {"package.json": {"name": "lib", "files": ["dist"], "scripts": {"build": "tsc"}}}, "lib")
    assert draft(npm)[1]["recommendedMode"] == "package_release"
    pkg = make_repo(tmp_path, {"pyproject.toml": '[build-system]\nrequires = []\n[project]\nname = "x"\n'}, "pkg")
    cfg, info = draft(pkg)
    assert "python-package" in info["stacks"] and cfg["environments"]["release"]["deploy"][0]["cmd"][:2] == ["uv", "build"]


def test_recommended_merge_only_allows_adding_environments_later(tmp_path):
    repo = make_repo(tmp_path, {})
    auto, _ = draft(repo)
    assert "delivery_mode" not in auto and infer_delivery_mode(auto) == "merge_only"
    later = checked_config(yaml.safe_dump(auto | {"environments": {"local": ENVS["command"]}}))
    assert infer_delivery_mode(later) == "custom_command"
    assert draft(repo, "merge_only")[0]["delivery_mode"] == "merge_only"  # 明确选择时才写进配置


@pytest.mark.parametrize("mode", DELIVERY_MODES)
@pytest.mark.parametrize("files", [{}, {"package.json": PACKAGE}, {"compose.yaml": COMPOSE}, {"k8s/a.yaml": K8S}],
                         ids=["empty", "node", "compose", "k8s"])
def test_every_mode_yields_valid_draft(tmp_path, mode, files):
    cfg, _ = draft(make_repo(tmp_path, files), mode)
    assert cfg["delivery_mode"] == mode and bool(cfg.get("environments")) == (mode != "merge_only")


def test_custom_commands_and_bad_options(tmp_path):
    repo = make_repo(tmp_path, {})
    cfg, _ = draft(repo, "local_service", service_cmd="pm2 restart demo", env_url="http://127.0.0.1:9")
    env = cfg["environments"]["local"]
    assert env["deploy"][0]["cmd"] == ["bash", "-euc", "pm2 restart demo"] and env["health"]["url"] == "http://127.0.0.1:9"
    cfg, _ = draft(repo, "package_release", release_cmd="make publish")
    assert cfg["environments"]["release"]["deploy"][0]["cmd"][-1] == "make publish"
    with pytest.raises(Refused, match="http"):
        draft(repo, "local_service", env_url="127.0.0.1:9")
    with pytest.raises(Refused, match="交付形态"):
        draft(repo, "nope")


def test_probing_never_runs_repository_code(tmp_path):
    marker = tmp_path / "executed"
    touch = f"touch {shlex.quote(str(marker))}"
    repo = make_repo(tmp_path, {"package.json": {"scripts": {"test": touch, "preinstall": touch}}, "scripts/release.sh": f"{touch}\n",
                                ".gitattributes": "*.txt filter=evil\n", "a.txt": "one\n"})
    evil = tmp_path / "evil.sh"
    evil.write_text(f"#!/bin/sh\n{touch}\ncat\n")
    evil.chmod(0o755)
    for key, value in (("core.fsmonitor", str(evil)), ("filter.evil.clean", str(evil)), ("filter.evil.required", "true")):
        git(repo, "config", key, value)
    (repo / "a.txt").write_text("two\n")
    (repo / "outside").symlink_to(tmp_path / "evil.sh")
    draft(repo)
    assert onboarding.dirty_files(repo) == 2 and not marker.exists()


def test_large_manifest_and_symlink_are_not_read(tmp_path):
    repo = make_repo(tmp_path, {"package.json": '{"scripts": {"test": "x"}, "pad": "' + "a" * 140_000 + '"}', "real.json": PACKAGE})
    (repo / "web").mkdir()
    (repo / "web/package.json").symlink_to(repo / "real.json")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "link")
    tree = onboarding.Tree(repo)
    assert "web/package.json" not in tree and tree.read("package.json") == ""
    assert any("128 KiB" in w for w in draft(repo)[1]["warnings"])


def test_malformed_manifests_do_not_crash(tmp_path):
    repo = make_repo(tmp_path, {"pyproject.toml": "tool = 1\nproject = 2\n", "package.json": "[" * 60_000, "compose.yaml": "services: [1]\n",
                                "web/package.json": {"scripts": []}, "k8s/a.yaml": "kind: Deployment\nmetadata: []\n",
                                "Cargo.toml": "not toml ["})
    for mode in DELIVERY_MODES:
        draft(repo, mode)


def test_agent_command_and_yaml_extraction():
    assert onboarding._agent_command("claude", "/b/claude", "p")[:5] == ["/b/claude", "-p", "p", "--output-format", "text"]
    codex = onboarding._agent_command("codex", "c", "p")
    assert codex[1] == "exec" and codex[-1] == "p" and "read-only" in codex
    assert onboarding._agent_command("opencode", "o", "p") == ["o", "run", "p"]
    assert onboarding._agent_command("gemini", "g", "p") == ["g", "-p", "p"]
    good = dump()
    for output in (good, f"说明\n```yaml\n{good}```\n", f"```yaml\n{good}```\n例子\n```\nnot: config\n```\n"):
        assert onboarding.extract_config(output)[0] == good
    for output in ("抱歉，无法完成", f"```yaml\n{dump(verify=[])}```\n"):
        with pytest.raises(Refused, match="没有通过校验"):
            onboarding.extract_config(output)
    with pytest.raises(Refused, match="Worker"):
        onboarding.project_scaffold_run(Actor("worker"), project="x", agent="claude")


# ---------- 接口与命令行 ----------

def stub(folder, name, body):
    path = folder / name
    path.write_text(f'#!/bin/sh\nhere="$(dirname "$0")"\n{body}\n')
    path.chmod(0o755)


@pytest.fixture
def box(tmp_path):
    """PATH 里只有假命令和系统目录，碰不到本机真实的 docker、kubectl 和 Agent。"""
    bins = tmp_path / "bin"
    bins.mkdir()
    for name in ("docker", "kubectl"):
        stub(bins, name, 'echo "$@" >> "$here/$(basename "$0").log"')
    for name in ("claude", "codex", "opencode"):
        stub(bins, name, f'printf "%s\\n" "$@" > "$here/{name}.args"; pwd > "$here/{name}.cwd"; env > "$here/{name}.env"\n'
                         f'cat "$here/{name}.out"; [ -f "$here/{name}.fail" ] && exit 3; exit 0')
    x = Platform(tmp_path / "home")
    x.env["PATH"] = f"{bins}:/usr/bin:/bin"
    x.bins = bins
    x.ap("up")
    yield x
    try:
        os.killpg(x.pid(), signal.SIGKILL)
    except ProcessLookupError:
        pass


def bearer(box, **extra):
    return {"Authorization": f"Bearer {(box.home / 'data/token').read_text()}", **extra}


def browser(box):
    return {"X-AP-Web": "1", "Origin": box.url}


def post(box, path, body, headers):
    return httpx.post(box.url + path, json=body, headers=headers, trust_env=False)


def test_probe_endpoint(box, tmp_path):
    repo = make_repo(tmp_path, {"package.json": PACKAGE, "pnpm-lock.yaml": ""})
    (repo / "new.txt").write_text("x")
    assert post(box, "/api/projects/probe", {"path": str(repo)}, {}).status_code == 401
    assert post(box, "/api/projects/probe", {}, {}).status_code == 401
    r = post(box, "/api/projects/probe", {"path": str(repo)}, browser(box))
    assert r.status_code == 200, r.text
    data = r.json()
    assert set(data) == {"ok", "path", "name", "id", "prefix", "branch", "dirtyFiles", "testFilesFound", "stacks", "recommendedMode",
                         "modeReason", "modes", "verify", "services", "draftYaml", "warnings"}
    assert (data["id"], data["prefix"], data["branch"], data["dirtyFiles"]) == ("sample-app", "SA", "main", 1)
    assert [m["id"] for m in data["modes"]] == list(DELIVERY_MODES)
    assert [m["id"] for m in data["modes"] if m["recommended"]] == [data["recommendedMode"]] == ["merge_only"]
    assert parse_config(data["draftYaml"]) and data["verify"][0]["cmd"][0] == "pnpm"
    for key in ("deliveryMode", "delivery_mode"):
        got = post(box, "/api/projects/probe", {"path": str(repo), key: "local_service"}, bearer(box)).json()
        assert parse_config(got["draftYaml"])["delivery_mode"] == "local_service"
    assert box.state()["projects"] == [] and not (box.home / "repos").exists() and not (box.home / "projects").exists()
    for body, code in (({"path": str(tmp_path)}, 409), ({"path": "relative"}, 409), ({"path": 5}, 422), ({}, 422),
                       ({"path": str(repo), "deliveryMode": "nope"}, 409)):
        assert post(box, "/api/projects/probe", body, browser(box)).status_code == code, body


def test_import_by_cli_and_state_fields(box, tmp_path):
    repo = make_repo(tmp_path, {})
    out = box.ap("project", "probe", repo)
    assert out["recommendedMode"] == "merge_only" and parse_config(out["draftYaml"])
    got = box.ap("project", "add", repo, "--mode", "local_service", "--service-cmd", "true", "--env-url", "http://127.0.0.1:9")
    assert got["deliveryMode"] == "local_service" and got["recommendedMode"] == "merge_only" and got["warnings"]
    text = (box.home / "projects/sample-app/project.yaml").read_text()
    assert parse_config(text)["environments"]["local"]["deploy"][0]["cmd"][-1] == "true" and "待填写" not in text
    card = box.state()["projects"][0]
    assert card["trusted"] is False and card["deliveryMode"] == "local_service" and card["configYaml"] == text
    assert "configError" not in card
    assert box.ap("trust", "sample-app", "--quote", "可以")["trusted"]
    (box.home / "projects/sample-app/project.yaml").write_text("delivery_mode: kubernetes\nverify: []\n")
    card = box.state()["projects"][0]
    assert card["deliveryMode"] == "kubernetes" and card["configError"] and card["trusted"] is False
    box.ap("project", "add", make_repo(tmp_path, {}, "second"), "--mode", "nope", code=2)
    assert not (box.home / "repos/second").exists()


def test_import_keeps_existing_config_and_uses_recommendation(box, tmp_path):
    existing = box.home / "projects/sample-app/project.yaml"
    existing.parent.mkdir(parents=True)
    existing.write_text(dump())
    got = box.ap("import", make_repo(tmp_path, {}))
    assert existing.read_text() == dump() and any("保留" in w for w in got["warnings"])
    got = box.ap("import", make_repo(tmp_path, {"compose.yaml": COMPOSE}, "stack"))
    assert got["deliveryMode"] == got["recommendedMode"] == "docker_compose" and "docker-compose" in got["stacks"]


def test_prefix_conflict_leaves_nothing_behind(box, tmp_path):
    box.ap("import", make_repo(tmp_path, {}))
    other = make_repo(tmp_path, {}, "some-api")
    assert "前缀" in box.ap("import", other, code=2)["error"]
    assert not (box.home / "repos/some-api").exists() and not (box.home / "projects/some-api").exists()
    assert box.ap("import", other, "--prefix", "API", "--mode", "custom_command")["deliveryMode"] == "custom_command"


def test_scaffold_info_and_validate(box, tmp_path):
    repo = make_repo(tmp_path, {"compose.yaml": COMPOSE})
    box.ap("project", "add", repo)
    url = f"{box.url}/api/projects/sample-app/scaffold"
    assert httpx.get(url, trust_env=False).status_code == 401
    assert httpx.get(url, headers={"X-AP-Web": "1"}, trust_env=False).status_code == 401
    assert httpx.get(url, headers={"X-AP-Web": "1", "Sec-Fetch-Site": "cross-site"}, trust_env=False).status_code == 401
    same_origin = {"X-AP-Web": "1", "Sec-Fetch-Site": "same-origin"}  # 浏览器同源 GET 不带 Origin
    data = httpx.get(url, headers=same_origin, trust_env=False).json()
    assert set(data) == {"project", "name", "path", "configPath", "deliveryMode", "recommendedMode", "modeReason", "stacks", "prompt",
                         "cliCommand", "validateCommand", "availableAgents"}
    assert data["deliveryMode"] == "docker_compose" and str(repo) in data["prompt"] and "```" not in data["prompt"]
    agents = {a["id"]: a for a in data["availableAgents"]}
    assert set(agents) == {"claude", "codex", "opencode", "gemini"} and agents["claude"]["bin"] == str(box.bins / "claude")
    assert agents["gemini"] == {"id": "gemini", "name": "Gemini CLI", "installed": False, "bin": ""}
    assert box.ap("project", "scaffold", "sample-app")["validateCommand"] == "ap project validate sample-app"
    assert httpx.get(f"{box.url}/api/projects/none/scaffold", headers=bearer(box), trust_env=False).status_code == 409

    got = box.ap("project", "validate", "sample-app")
    assert got["ok"] and got["deliveryMode"] == "docker_compose" and got["environments"] == ["local"] and got["configHash"]
    assert any("web/Dockerfile" in w for w in got["warnings"])
    (box.home / "projects/sample-app/project.yaml").write_text(dump(verify=[{"name": "测试", "cmd": ["待填写"]}]))
    assert "占位" in box.ap("project", "validate", "sample-app", code=2)["error"]
    box.ap("project", "validate", "none", code=2)


def test_config_save_is_user_only_and_never_trusts(box, tmp_path):
    box.ap("project", "add", make_repo(tmp_path, {}))
    box.ap("trust", "sample-app", "--quote", "可以")
    path = box.home / "projects/sample-app/project.yaml"
    before, text = path.read_text(), dump(delivery_mode="merge_only")
    agent = post(box, "/api/do/project_config_save", {"project": "sample-app", "yaml_text": text}, bearer(box))
    assert agent.status_code == 409 and path.read_text() == before
    for bad in ("::", dump(verify=[{"name": "a", "cmd": ["待填写"]}]), dump(delivery_mode="nope")):
        assert box.web("project_config_save", project="sample-app", yaml_text=bad).status_code == 409
    assert box.web("project_config_save", project="..", yaml_text=text).status_code == 409 and path.read_text() == before
    saved = box.web("project_config_save", project="sample-app", yaml_text=text).json()
    assert saved["ok"] and saved["trusted"] is False and saved["deliveryMode"] == "merge_only"
    assert path.read_text() == text and path.with_name("project.yaml.bak").read_text() == before
    assert box.state()["projects"][0]["trusted"] is False


def test_scaffold_run_with_stub_agents(box, tmp_path):
    repo = make_repo(tmp_path, {"compose.yaml": COMPOSE + "# POSTGRES_PASSWORD: hunter2secret\n",
                                "k8s/s.yaml": "kind: Secret\ndata: {a: c2VjcmV0dmFsdWU=}\n", ".claude/settings.json": "{}"})
    box.ap("project", "add", repo)
    path = box.home / "projects/sample-app/project.yaml"
    before = path.read_text()
    new = dump(id="sample-app", delivery_mode="merge_only")
    (box.bins / "codex.out").write_text("```yaml\nverify: []\n```\n")
    assert "没有通过校验" in box.ap("project", "scaffold", "sample-app", "--agent", "codex", code=2)["error"]
    (box.bins / "opencode.out").write_text("boom\n")
    (box.bins / "opencode.fail").write_text("")
    assert "退出码 3" in box.ap("project", "scaffold", "sample-app", "--agent", "opencode", code=2)["error"]
    missing = box.ap("project", "scaffold", "sample-app", "--agent", "gemini", code=2)
    assert "没有找到" in missing["error"] and "提示词" in missing["next"]
    box.ap("project", "scaffold", "sample-app", "--agent", "bash", code=2)
    (box.bins / "claude.out").write_text(f"好的\n```yaml\n{new}```\n")
    mismatch = box.ap("project", "scaffold", "sample-app", "--agent", "claude", "--mode", "kubernetes", code=2)
    assert "不一致" in mismatch["error"] and path.read_text() == before

    got = box.ap("project", "scaffold", "sample-app", "--agent", "claude", "--mode", "merge_only", "--notes", "只合并主线")
    assert got["ok"] and got["agent"] == "claude" and got["trusted"] is False and got["yaml"] == new and got["warnings"]
    assert path.read_text() == new and box.state()["projects"][0]["trusted"] is False
    args = (box.bins / "claude.args").read_text()
    assert "只合并主线" in args and "compose.yaml" in args
    assert "hunter2secret" not in args and "c2VjcmV0dmFsdWU" not in args  # 脱敏，且不带 Secret 清单
    assert "should-not-leak" not in (box.bins / "claude.env").read_text()
    cwd = (box.bins / "claude.cwd").read_text().strip()
    assert str(repo) not in cwd and str(box.home) not in cwd and not os.path.exists(cwd)

    box.env["AP_SESSION_ID"] = "other-session"
    box.ap("claim", "sample-app")
    box.env["AP_SESSION_ID"] = "me"
    assert "租约" in box.ap("project", "scaffold", "sample-app", "--agent", "claude", code=2)["error"]
