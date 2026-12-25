"""项目接入：静态技术栈指纹、交付形态模板、配置校验与 Agent 辅助起草。

对目标仓库只读：只读 HEAD 提交树和静态清单文件（单文件 128 KiB 以内），不执行仓库里的任何脚本。
"""
import json
import posixpath
import re
import shlex
import shutil
import subprocess
import tempfile
import textwrap
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from sqlalchemy import select

from . import git as g
from .config import (
    DELIVERY_MODES,
    IMAGE,
    MAX_CONFIG,
    MODE_TEXT,
    NAME,
    SCHEMA_GUIDE,
    Refused,
    check_options,
    checked_config,
    config_path,
    declared_mode,
    digest,
    infer_delivery_mode,
    read_config,
    referenced_files,
    write_config,
)
from .core import Actor, command, get
from .db import Project, log, read, tx
from .pipeline import safe_env
from .redact import redact

MAX_FILE = 128 * 1024       # 单个清单文件的读取上限
MAX_MANIFESTS = 40          # K8s 清单最多读这么多个
AGENT_TIMEOUT = 180
INDENT = "    "            # 提示词里的引用内容缩进，避免出现行首代码围栏

AGENTS = {"claude": "Claude Code", "codex": "Codex", "opencode": "OpenCode", "gemini": "Gemini CLI"}
SKIP_DIRS = {"node_modules", "vendor", "third_party", "dist", "build", "target", "examples", "example", "fixtures", "testdata", "docs", "tests", "test"}
COMPOSE_NAMES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")
K8S_DIRS = ("k8s", "deploy", "kubernetes", "manifests")
TEST_PATTERNS = (  # (匹配测试文件的正则, 写进 test_files 的 glob)
    (r"(^|/)tests/", "**/tests/**"), (r"(^|/)test/", "**/test/**"), (r"(^|/)__tests__/", "**/__tests__/**"),
    (r"(^|/)test_[^/]+\.py$", "**/test_*.py"), (r"_test\.py$", "**/*_test.py"), (r"_test\.go$", "**/*_test.go"),
    (r"\.test\.[jt]sx?$", "**/*.test.*"), (r"\.spec\.[jt]sx?$", "**/*.spec.*"),
)


def dirty_files(src: Path) -> int:
    """未提交文件数。关掉仓库本地配置里的 fsmonitor 和内容过滤器，避免 git status 执行仓库指定的程序。"""
    try:
        keys = g.git(src, "config", "--local", "--includes", "--name-only", "--get-regexp", r"^filter\.")
    except Refused:
        keys = ""  # 没有匹配项时 git 返回 1
    off = ["-c", "core.fsmonitor=false"]
    for name in sorted({k.rsplit(".", 1)[0] for k in keys.splitlines()}):
        for key, value in (("clean", ""), ("smudge", ""), ("process", ""), ("required", "false")):
            off += ["-c", f"{name}.{key}={value}"]
    return len(g.git(src, *off, "--no-optional-locks", "status", "--porcelain", "--ignore-submodules=all").splitlines())


class Tree:
    """HEAD 提交里的普通文件。内容直接读 Git 对象，不跟随符号链接，也不经过过滤器。"""

    def __init__(self, src: Path):
        self.src, self.blobs, self.skipped = src, {}, []
        try:
            out = g.git(src, "ls-tree", "-r", "-l", "-z", "HEAD")
        except Refused:
            out = ""  # 还没有任何提交
        for row in filter(None, out.split("\0")):
            meta, _, path = row.partition("\t")
            mode, kind, sha, size = meta.split()
            if kind == "blob" and mode != "120000":
                self.blobs[path] = (sha, int(size))

    def __contains__(self, path: str) -> bool:
        return path in self.blobs

    def read(self, path: str) -> str:
        """读清单文件。不存在或超过上限时返回空串。"""
        sha, size = self.blobs.get(path, ("", 0))
        if not sha:
            return ""
        if size > MAX_FILE:
            if path not in self.skipped:
                self.skipped.append(path)
            return ""
        p = subprocess.run(["git", "-C", str(self.src), "cat-file", "blob", sha], check=False, capture_output=True, timeout=60)
        return p.stdout.decode(errors="replace") if not p.returncode else ""

    def dirs_with(self, *names: str) -> list[str]:
        """根目录和 1 级子目录里含有这些清单的目录，根目录写作空串。src-tauri 再往下多看一级。"""
        out = set()
        for path in self.blobs:
            *parts, last = path.split("/")
            if last not in names or any(x in SKIP_DIRS or x.startswith(".") for x in parts):
                continue
            if len(parts) <= 1 or (len(parts) == 2 and parts[-1] == "src-tauri"):
                out.add("/".join(parts))
        return sorted(out)


def join(folder: str, name: str) -> str:
    return posixpath.join(folder, name) if folder else name


def load_json(text: str) -> dict:
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def load_yaml_docs(text: str) -> list[dict]:
    try:
        return [x for x in yaml.safe_load_all(text) if isinstance(x, dict)]
    except (yaml.YAMLError, ValueError, RecursionError):
        return []


@dataclass
class Facts:
    stacks: list[str] = field(default_factory=list)
    node: dict[str, dict] = field(default_factory=dict)      # 目录 -> {pm, lock, scripts, pkg}
    python: dict[str, dict] = field(default_factory=dict)    # 目录 -> {uv, pyproject, reqs, pytest, ruff, build}
    rust: list[str] = field(default_factory=list)
    go: list[str] = field(default_factory=list)
    dockerfiles: list[str] = field(default_factory=list)
    compose: str = ""
    workloads: list[dict] = field(default_factory=list)      # {name, namespace, containers, dir}
    tauri: str | None = None                                 # src-tauri 的上级目录
    release_script: bool = False
    npm_publish: list[str] = field(default_factory=list)
    own_tests: list[str] = field(default_factory=list)
    workspace: bool = False                                  # 根目录是 Node 工作区


def node_manager(tree: Tree, folder: str, pkg: dict, root_pkg: dict) -> tuple[str, str | None]:
    """返回 (包管理器, 锁文件所在目录)。子目录没有锁文件时沿用根目录的。"""
    locks = (("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"), ("bun.lock", "bun"), ("bun.lockb", "bun"),
             ("package-lock.json", "npm"), ("npm-shrinkwrap.json", "npm"))
    for at in dict.fromkeys((folder, "")):
        for name, pm in locks:
            if join(at, name) in tree:
                return pm, at
    declared = str(pkg.get("packageManager") or root_pkg.get("packageManager") or "").split("@")[0]
    return (declared if declared in ("pnpm", "yarn", "bun", "npm") else "npm"), None


def publishable(pkg: dict) -> bool:
    return bool(pkg.get("name") and not pkg.get("private") and any(pkg.get(k) for k in ("publishConfig", "files", "bin", "exports")))


def fingerprint(tree: Tree) -> Facts:
    f = Facts()
    paths = list(tree.blobs)
    root_pkg = load_json(tree.read("package.json"))
    f.workspace = bool(root_pkg.get("workspaces")) or "pnpm-workspace.yaml" in tree
    for d in tree.dirs_with("package.json"):
        pkg = load_json(tree.read(join(d, "package.json")))
        pm, lock = node_manager(tree, d, pkg, root_pkg)
        scripts = {k: v for k, v in pkg.get("scripts", {}).items() if isinstance(v, str)} if isinstance(pkg.get("scripts"), dict) else {}
        f.node[d] = {"pm": pm, "lock": lock, "scripts": scripts, "pkg": pkg}
        if publishable(pkg):
            f.npm_publish.append(d)
    f.own_tests = [p for p in paths if not re.search(r"(^|/)node_modules/", p) and any(re.search(rx, p) for rx, _ in TEST_PATTERNS)]
    for d in tree.dirs_with("pyproject.toml", "uv.lock", "requirements.txt", "setup.py"):
        project, reqs = tree.read(join(d, "pyproject.toml")), tree.read(join(d, "requirements.txt"))
        try:
            meta = tomllib.loads(project)
        except (tomllib.TOMLDecodeError, RecursionError):
            meta = {}
        inside_d = [p for p in paths if not d or p.startswith(d + "/")]
        has_pytest = ("pytest" in project or "pytest" in reqs or any(posixpath.basename(p) in ("pytest.ini", "conftest.py") for p in inside_d)
                      or any(re.search(r"(^|/)(test_[^/]+|[^/]+_test)\.py$", p) for p in inside_d))
        f.python[d] = {"uv": join(d, "uv.lock") in tree, "pyproject": join(d, "pyproject.toml") in tree, "reqs": join(d, "requirements.txt") in tree,
                       "pytest": has_pytest, "ruff": "ruff" in (meta["tool"] if isinstance(meta.get("tool"), dict) else {}) or join(d, "ruff.toml") in tree,
                       "build": "build-system" in meta and "project" in meta}
    if not f.python and any(re.search(r"(^|/)(test_[^/]+|[^/]+_test)\.py$", p) for p in f.own_tests):
        f.python[""] = {"uv": False, "pyproject": False, "reqs": False, "pytest": True, "ruff": False, "build": False}
    f.rust, f.go = tree.dirs_with("Cargo.toml"), tree.dirs_with("go.mod")
    if "" in f.rust and "[workspace]" in tree.read("Cargo.toml"):
        f.rust = [""]
    f.dockerfiles = sorted(p for p in paths if p.count("/") <= 1 and re.fullmatch(r"Dockerfile(\..+)?|.+\.Dockerfile", posixpath.basename(p)))
    composes = [join(d, n) for d in tree.dirs_with(*COMPOSE_NAMES) for n in COMPOSE_NAMES if join(d, n) in tree]
    f.compose = composes[0] if composes else ""
    f.workloads = k8s_workloads(tree)
    tauri = next((d for d in tree.dirs_with("tauri.conf.json") if posixpath.basename(d) == "src-tauri"), None)
    f.tauri = posixpath.dirname(tauri) if tauri is not None else None
    f.release_script = "scripts/release.sh" in tree
    f.stacks = stack_names(f)
    return f


def k8s_workloads(tree: Tree) -> list[dict]:
    """从常见清单目录里读 Deployment。解析不了的文件（如 Helm 模板）跳过。"""
    found, seen, count = [], set(), 0
    for path in sorted(tree.blobs):
        parts = path.split("/")
        at = next((i for i, x in enumerate(parts[:-1][:2]) if x in K8S_DIRS), None)
        if at is None or not path.endswith((".yaml", ".yml")) or parts[0] in SKIP_DIRS or posixpath.basename(path) in COMPOSE_NAMES:
            continue
        count += 1
        if count > MAX_MANIFESTS:
            break
        for doc in load_yaml_docs(tree.read(path)):
            try:
                if doc.get("kind") != "Deployment":
                    continue
                name, namespace = str(doc["metadata"]["name"]), doc["metadata"].get("namespace")
                boxes = [str(c["name"]) for c in doc["spec"]["template"]["spec"]["containers"]]
            except (KeyError, TypeError, AttributeError):
                continue
            if re.fullmatch(r"[a-z0-9-]+", name) and name not in seen:
                seen.add(name)
                found.append({"name": name, "namespace": str(namespace or ""), "containers": boxes, "dir": "/".join(parts[:at + 1])})
    return found


def stack_names(f: Facts) -> list[str]:
    out = [f"node-{x['pm']}" for x in f.node.values()]
    out += ["python-uv" if x["uv"] else "python" for x in f.python.values()]
    out += [name for name, on in (
        ("pytest", any(x["pytest"] for x in f.python.values())), ("ruff", any(x["ruff"] for x in f.python.values())),
        ("rust", f.rust), ("tauri", f.tauri is not None), ("go", f.go), ("docker", f.dockerfiles), ("docker-compose", f.compose),
        ("kubernetes", f.workloads), ("release-script", f.release_script), ("npm-package", f.npm_publish),
        ("python-package", any(x["build"] for x in f.python.values()))) if on]
    return list(dict.fromkeys(out))


def compose_services(tree: Tree, f: Facts) -> list[dict]:
    """Compose 里带 build 的服务。路径换算成相对仓库根目录。"""
    if not f.compose:
        return []
    doc = next(iter(load_yaml_docs(tree.read(f.compose))), {})
    services = doc.get("services")
    out, base = [], posixpath.dirname(f.compose)
    for name, x in services.items() if isinstance(services, dict) else []:
        build = x.get("build") if isinstance(x, dict) else None
        if not build:
            continue
        build = {"context": build} if isinstance(build, str) else build if isinstance(build, dict) else {}
        context = posixpath.normpath(join(base, str(build.get("context") or ".")))
        dockerfile = posixpath.normpath(join(context, str(build.get("dockerfile") or "Dockerfile")))
        if any(p == ".." or p.startswith(("../", "/")) or "://" in p for p in (context, dockerfile)):
            continue
        out.append({"name": str(name), "context": context, "file": dockerfile, "target": build.get("target"), "ports": x.get("ports")})
    return out


def recommend(tree: Tree, f: Facts) -> tuple[str, str]:
    if f.workloads:
        return "kubernetes", f"检测到 {len(f.workloads)} 个 Deployment 清单，建议滚动发布到 Kubernetes"
    if f.tauri is not None:
        return "package_release", "检测到 Tauri 桌面应用配置，建议按客户端发包交付"
    if f.release_script:
        return "package_release", "检测到发布脚本 scripts/release.sh，建议按发包交付"
    if compose_services(tree, f):
        return "docker_compose", "检测到带构建配置的 Compose 文件，建议用本机 Docker Compose 部署"
    if f.npm_publish:
        return "package_release", "检测到可发布的 npm 包，建议按发包交付"
    if any(x["build"] for x in f.python.values()):
        return "package_release", "检测到 Python 打包配置（build-system），建议按发包交付"
    return "merge_only", "未检测到服务编排或发包配置，建议测试通过并合入主分支即交付"


def node_cmd(info: dict, folder: str, script: str | None = None) -> list[str]:
    """script 为 None 时返回安装依赖的命令。"""
    pm, lock = info["pm"], info["lock"]
    at = folder if script else (lock if lock is not None else folder)
    flag = {"pnpm": "--dir", "yarn": "--cwd", "npm": "--prefix", "bun": "--cwd"}[pm]
    where = [flag, at] if at else []
    if script:
        return ["bun", "run", *where, script] if pm == "bun" else [pm, *where, "run", script]
    if pm == "npm":
        return ["npm", *where, "ci" if lock is not None else "install"]
    berry = pm == "yarn" and re.match(r"yarn@([2-9]|\d\d)", str(info["pkg"].get("packageManager") or ""))
    frozen = ["--immutable" if berry else "--frozen-lockfile"] if lock is not None else []
    return ["bun", "install", *frozen, *where] if pm == "bun" else [pm, *where, "install", *frozen]


def node_scripts(info: dict) -> list[tuple[str, str]]:
    scripts = info["scripts"]
    test = next((k for k in ("test", "test:unit") if k in scripts and "no test specified" not in scripts[k]), None)
    out = [("测试", test)] if test else []
    return out + ([("类型检查", "typecheck")] if "typecheck" in scripts else [])


def label(kind: str, folder: str) -> str:
    return f"{kind}（{folder}）" if folder else kind


def node_steps(f: Facts) -> list[dict]:
    dirs = [""] if f.workspace and node_scripts(f.node.get("", {"scripts": {}})) else list(f.node)
    steps, installed = [], set()
    for d in dirs:
        info = f.node.get(d)
        if not info or not (scripts := node_scripts(info)):
            continue
        install = node_cmd(info, d)
        if tuple(install) not in installed:
            installed.add(tuple(install))
            steps.append({"name": label("Node 安装依赖", d), "cmd": install})
        steps += [{"name": label(f"Node {kind}", d), "cmd": node_cmd(info, d, script)} for kind, script in scripts]
    return steps


def python_steps(tree: Tree, f: Facts) -> list[dict]:
    steps = []
    for d, x in f.python.items():
        if not x["pytest"]:
            continue
        run = ["uv", "run", *(["--directory", d] if d else [])]
        if x["uv"]:
            locked = re.search(r'(?m)^name = "pytest"$', tree.read(join(d, "uv.lock")))
            cmd = [*run, "--frozen", "pytest"] if locked else [*run, "--frozen", "--with", "pytest", "python", "-m", "pytest"]
        else:
            reqs = ["--with-requirements", "requirements.txt"] if x["reqs"] and not x["pyproject"] else []
            cmd = [*run, *reqs, "--with", "pytest", "python", "-m", "pytest"]
        steps.append({"name": label("Python 测试", d), "cmd": cmd})
        if x["ruff"]:
            steps.append({"name": label("Python 静态检查", d), "cmd": [*run, *(["--frozen"] if x["uv"] else []), "--with", "ruff", "ruff", "check", "."]})
    return steps


def verify_plan(tree: Tree, f: Facts, pid: str) -> tuple[dict, list[str]]:
    """返回配置里与验证有关的字段和提示。"""
    steps = node_steps(f) + python_steps(tree, f)
    steps += [{"name": label("Rust 测试", d), "cmd": ["cargo", "test", *(["--manifest-path", join(d, "Cargo.toml")] if d else [])]} for d in f.rust]
    steps += [{"name": label("Go 测试", d), "cmd": ["go", *(["-C", d] if d else []), "test", "./..."]} for d in f.go]
    warnings, patterns = [], [glob for rx, glob in TEST_PATTERNS if any(re.search(rx, p) for p in f.own_tests)]
    if f.tauri is not None and f.rust:
        warnings.append("Tauri 的 Rust 测试可能需要先构建前端产物，请试跑确认")
    python_only = not (f.node or f.rust or f.go) and any(p.endswith(".py") for p in tree.blobs)
    if not steps and not f.own_tests and python_only:
        # 只有 Python 源码时沿用平台内置 pytest，测试代码由平台保存
        step = {"name": "单元测试", "use": "pytest", "path": "unit", **({"requirements": "requirements.txt"} if "requirements.txt" in tree else {})}
        warnings.append(f"仓库里没有测试：请在 projects/{pid}/tests/unit/ 补充 pytest 用例，否则任务不能交付")
        return {"tests": "platform", "verify": [step]}, warnings
    if not steps:
        warnings.append("没有识别到测试脚本，暂时只做仓库基础检查（use: hygiene）。建议补充测试并加进 verify")
        steps = [{"name": "仓库基础检查", "use": "hygiene"}]
        if not f.own_tests:
            warnings.append(f"平台要求有测试代码任务才能交付：请在仓库内或 projects/{pid}/tests/ 补充测试")
            return {"tests": "platform", "verify": steps}, warnings
    if f.rust and "**/*.rs" not in patterns:
        patterns.append("**/*.rs")  # Rust 的单元测试常写在源文件里
    if not patterns:
        manifests = (("Node", "**/package.json"), ("Python", "**/pyproject.toml"), ("Go", "**/*.go"))
        patterns = [glob for kind, glob in manifests if any(x["name"].startswith(kind) for x in steps)] or ["**/*"]
        warnings.append(f"没有识别到测试文件，test_files 暂用 {'、'.join(patterns)}，请核对")
    return {"tests": "project", "test_files": patterns, "verify": steps}, warnings


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40].strip("-")


def image_name(pid: str, svc: str) -> str:
    name = slug(pid) if svc == slug(pid) else "-".join(x for x in (slug(pid), svc) if x)
    return name if IMAGE.fullmatch(name) else "app"


def fail_rollback(reason: str) -> list[dict]:
    """没有真实的退回命令时，让退回明确失败，不能假装退回成功。"""
    return [{"name": "人工退回", "cmd": ["sh", "-c", f"echo {shlex.quote(reason)} >&2; exit 1"]}]


def health_of(url: str | None, warnings: list[str]) -> dict:
    if url:
        return {"url": url, "wait_s": 60}
    warnings.append("health 只是占位命令，没有做任何检查。请改成真实的地址或命令（导入时可用 --env-url）")
    return {"cmd": ["echo", "占位健康检查：请替换为真实的探针"], "wait_s": 30}


def docker_plan(tree: Tree, f: Facts, pid: str, env_url: str | None, warnings: list[str]) -> tuple[dict, dict]:
    services = {}
    for x in compose_services(tree, f):
        if not NAME.fullmatch(x["name"]):
            warnings.append(f"Compose 服务名 {x['name']} 不符合平台命名（小写字母、数字、连字符），没有纳入")
            continue
        svc = {"image": image_name(pid, x["name"])}
        if x["context"] != ".":
            svc["context"] = x["context"]
        if x["file"] != join("" if x["context"] == "." else x["context"], "Dockerfile"):
            svc["file"] = x["file"]
        if isinstance(x["target"], str):
            svc["target"] = x["target"]
        services[x["name"]] = svc
    if not services:
        file = next(iter(f.dockerfiles), "")
        services = {"app": {"image": image_name(pid, "app"), **({"file": file} if file and file != "Dockerfile" else {})}}
        warnings.append("没有从 Compose 里识别到带 build 的服务，services.app 是占位骨架" + ("" if file else "，仓库里也没有 Dockerfile"))
    path = f.compose or "compose.yaml"
    if not f.compose:
        warnings.append("仓库里没有 Compose 文件，请新增 compose.yaml 或修改 environments.local.file")
    elif posixpath.dirname(path):
        warnings.append(f"{path} 不在根目录，平台以仓库根目录作为 Compose 项目目录，请核对里面的相对路径")
    text = tree.read(path)
    for svc in services:
        var = f"AP_IMAGE_{svc.upper().replace('-', '_')}"
        if var not in text:
            warnings.append(f"Compose 里服务 {svc} 需要写 image: ${{{var}}}，否则平台构建的镜像不会被使用")
    env = {"name": "本机 Compose", "use": "docker", "file": path}
    if env_url:
        env |= {"url": env_url, "health": health_of(env_url, warnings)}
    return services, {"local": env}


def kube_plan(tree: Tree, f: Facts, pid: str, env_url: str | None, warnings: list[str]) -> tuple[dict, dict]:
    services, load = {}, {}
    for w in f.workloads:
        svc = slug(w["name"])
        if not svc or svc in services:
            continue
        file = next((p for p in (f"{svc}/Dockerfile", f"Dockerfile.{svc}", f"deploy/Dockerfile.{svc}") if p in tree), "")
        item = {"image": image_name(pid, svc)}
        if file.endswith("/Dockerfile"):
            item["context"] = svc
        elif file:
            item["file"] = file
        elif "Dockerfile" not in tree:
            if f.dockerfiles:
                item["file"] = f.dockerfiles[0]
            else:
                warnings.append(f"服务 {svc} 没有找到 Dockerfile，请补充 file 或 context")
        services[svc] = item
        box = next((c for c in w["containers"] if re.fullmatch(r"[a-z0-9-]+", c)), "")
        load[svc] = [f"deployment/{w['name']}" + (f":{box}" if box and box != w["name"] else "")]
    if not services:
        services, load = {"app": {"image": image_name(pid, "app")}}, {"app": ["deployment/app"]}
        warnings.append("没有识别到 Deployment 清单，workloads 里的 deployment/app 是占位骨架")
    namespace = next((w["namespace"] for w in f.workloads if NAME.fullmatch(w["namespace"])), "")
    if not namespace:
        namespace = slug(pid) if NAME.fullmatch(slug(pid)) else "app"
    warnings.append(f"请核对集群 context（暂填 docker-desktop）和 namespace（{namespace}）；生产环境请加 production 和 health")
    env = {"name": "本机 K8s", "use": "kubernetes", "context": "docker-desktop", "namespace": namespace, "workloads": load}
    if blocked := sorted({f"{w['dir']}/**" for w in f.workloads}):
        env["block_paths"] = blocked
    if env_url:
        env |= {"url": env_url, "health": health_of(env_url, warnings)}
    return services, {"local": env}


def release_commands(f: Facts, custom: str | None, warnings: list[str]) -> tuple[list[dict], dict]:
    """返回 (发布步骤, 健康检查)。只选构建类命令作默认值，发布脚本须由用户确认后才能运行。"""
    check = {"cmd": ["echo", "占位检查：请替换为对发布产物的真实校验"], "wait_s": 30}
    if custom:
        return [{"name": "发布", "cmd": ["bash", "-euc", custom], "timeout_s": 1800}], check
    if f.release_script:
        warnings.append("scripts/release.sh 可能直接对外发布，确认信任前请阅读脚本内容")
        return [{"name": "发布", "cmd": ["bash", "scripts/release.sh"], "timeout_s": 1800}], check
    d = f.tauri
    if d is not None and "tauri" in f.node.get(d, {}).get("scripts", {}):
        info, bundle = f.node[d], join(join(d, "src-tauri"), "target/release/bundle")
        build = [{"name": "安装依赖", "cmd": node_cmd(info, d)},
                 {"name": "构建安装包", "cmd": [*node_cmd(info, d, "tauri"), "build"], "timeout_s": 3600}]
        return build, {"cmd": ["bash", "-euc", f"ls {shlex.quote(bundle)}"], "wait_s": 30}
    for d in dict.fromkeys([*([f.tauri] if f.tauri is not None else []), *f.npm_publish]):
        info = f.node.get(d)
        if info and "build" in info["scripts"]:
            return [{"name": "安装依赖", "cmd": node_cmd(info, d)}, {"name": "构建", "cmd": node_cmd(info, d, "build"), "timeout_s": 1800}], check
    for d, x in f.python.items():
        if x["build"]:
            return ([{"name": "构建发行包", "cmd": ["uv", "build", *([d] if d else []), "--out-dir", "dist"], "timeout_s": 900}],
                    {"cmd": ["bash", "-euc", "ls dist/*.whl"], "wait_s": 30})
    warnings.append("没有识别到发布命令，deploy 只是占位提示，请改成真实的构建发布命令")
    return [{"name": "发布", "cmd": ["echo", "占位发布步骤：请替换为真实的构建发布命令"]}], check


def command_plan(mode: str, f: Facts, head: str, env_url: str | None, service_cmd: str | None, release_cmd: str | None,
                 warnings: list[str]) -> dict:
    """返回只含一个 command 环境的 environments。"""
    env: dict = {"use": "command", "on_failure": "stop"}
    if head:
        env["baseline"] = head
        warnings.append("baseline 暂填当前 HEAD，第一次部署前请改成现网实际版本")
    else:
        warnings.append("仓库还没有提交，第一次部署前须填写 baseline")
    if mode == "package_release":
        deploy, health = release_commands(f, release_cmd or service_cmd, warnings)
        if env_url:
            health = {"url": env_url, "wait_s": 120}
        elif health["cmd"][0] == "echo":
            warnings.append("health 只是占位命令，没有校验发布产物，请改成真实检查")
        warnings.append("部署步骤在一次性检出目录里运行，结束后清理，发布命令须自行完成上传或归档")
        key = "release"
        env |= {"name": "发布", "production": True, "approve": "user", "deploy": deploy, "health": health,
                "rollback": fail_rollback("发布无法自动撤回，请人工处理：撤下该版本或发补丁版本")}
    else:
        custom = (service_cmd or release_cmd) if mode == "local_service" else (release_cmd or service_cmd)
        key, title = ("local", "本地服务") if mode == "local_service" else ("custom", "自定义命令")
        run = ["bash", "-euc", custom] if custom else ["echo", "占位步骤：请替换为真实的启动或部署命令"]
        deploy = [{"name": "启动或重启", "cmd": run}]
        if not custom:
            warnings.append("deploy 只是占位提示，请改成真实命令（导入时可用 --service-cmd 或 --release-cmd）")
        warnings.append("没有可用的退回命令，失败时停下等人工处理，请补充 rollback")
        if mode == "local_service":
            warnings.append("部署步骤结束时平台会清理子进程，常驻服务须交给 launchd、systemd、pm2 等进程管理器")
        env |= {"name": title, "deploy": deploy, "rollback": fail_rollback("还没有配置退回命令，请人工处理"),
                "health": health_of(env_url, warnings)}
    if env_url:
        env["url"] = env_url
    return {key: env}


def build_project_draft(src: Path, pid: str, name: str, delivery_mode: str | None = None, env_url: str | None = None,
                        service_cmd: str | None = None, release_cmd: str | None = None) -> tuple[str, dict]:
    """按静态指纹生成可直接通过 parse_config 的 project.yaml 草案。返回 (文本, 探测信息)。"""
    check_options(delivery_mode, env_url)
    tree = Tree(src)
    f = fingerprint(tree)
    recommended, reason = recommend(tree, f)
    mode = delivery_mode or recommended
    verify, warnings = verify_plan(tree, f, pid)
    try:
        head = g.git(src, "rev-parse", "--verify", "HEAD")
    except Refused:
        head = ""
        warnings.append("仓库还没有任何提交")
    services, envs = {}, {}
    if mode == "docker_compose":
        services, envs = docker_plan(tree, f, pid, env_url, warnings)
    elif mode == "kubernetes":
        services, envs = kube_plan(tree, f, pid, env_url, warnings)
    elif mode != "merge_only":
        envs = command_plan(mode, f, head, env_url, service_cmd, release_cmd, warnings)
    if mode == "merge_only" and (env_url or service_cmd or release_cmd):
        warnings.append("merge_only 不配置部署环境，环境地址和部署命令已忽略")
    risky = ("migrations/**", ".github/workflows/**", "deploy/**", "k8s/**")
    cfg = {
        "id": pid, "name": name, "delivery_mode": mode, "instructions": [x for x in ("AGENTS.md", "CLAUDE.md") if x in tree],
        "risk_high": [d for d in risky if any(p.startswith(d[:-3] + "/") for p in tree.blobs)], **verify,
        **({"services": services} if services else {}), **({"environments": envs} if envs else {}),
    }
    if mode == "merge_only" and not delivery_mode:
        del cfg["delivery_mode"]  # 自动推荐的不写死（按环境推断即可），以后手工加 environments 不会被拦
    text = yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False, width=200)
    checked_config(text)
    warnings += [f"{p} 超过 128 KiB，没有读取" for p in tree.skipped]
    return text, {"deliveryMode": mode, "recommendedMode": recommended, "modeReason": reason, "stacks": f.stacks, "warnings": warnings,
                  "verify": verify["verify"], "services": list(services), "testFilesFound": len(f.own_tests)}


def project_id(src: Path) -> str:
    """默认项目编号。过长时不截断，由调用方拒绝并要求指定。"""
    return re.sub(r"[^a-z0-9]+", "-", src.name.lower()).strip("-")


def default_prefix(pid: str) -> str:
    return "".join(w[0] for w in pid.split("-") if w).upper()


def probe(path: str, delivery_mode: str | None = None) -> dict:
    """导入前预览：只读，不写数据库，不克隆。"""
    check_options(delivery_mode, None)
    src = Path(path).expanduser()
    if not src.is_absolute():
        raise Refused("path 须为绝对路径")
    src = src.resolve()
    if not (src / ".git").exists():
        raise Refused(f"{src} 不是 Git 仓库的根目录")
    pid = project_id(src) or "project"
    try:
        branch = g.git(src, "symbolic-ref", "--short", "HEAD")
    except Refused:
        branch = ""
    text, info = build_project_draft(src, pid, src.name, delivery_mode)
    warnings = info["warnings"]
    if not branch:
        warnings.append("当前不在任何分支上（detached HEAD），导入前请切回主分支")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", pid):
        warnings.append("目录名不能直接作为项目编号，导入时请用 --id 指定")
    with read() as s:
        if old := s.scalar(select(Project).where(Project.path == str(src))):
            warnings.append(f"这个目录已经导入为项目 {old.id}")
        elif s.get(Project, pid):
            warnings.append(f"项目编号 {pid} 已被使用，导入时请用 --id 指定")
        elif s.scalar(select(Project).where(Project.prefix == default_prefix(pid))):
            warnings.append(f"任务前缀 {default_prefix(pid)} 已被使用，导入时请用 --prefix 指定")
    return {"ok": True, "path": str(src), "name": src.name, "id": pid, "prefix": default_prefix(pid), "branch": branch,
            "dirtyFiles": dirty_files(src), "testFilesFound": info["testFilesFound"], "stacks": info["stacks"],
            "recommendedMode": info["recommendedMode"], "modeReason": info["modeReason"],
            "modes": [{"id": m, "label": MODE_TEXT[m][0], "summary": MODE_TEXT[m][1], "recommended": m == info["recommendedMode"]}
                      for m in DELIVERY_MODES],
            "verify": info["verify"], "services": info["services"], "draftYaml": text, "warnings": warnings}


def project_of(project: str) -> tuple[str, str]:
    """返回 (名称, 原目录)。项目须已导入，项目编号不会被当成任意路径使用。"""
    with read() as s:
        p = get(s, Project, project, "项目")
        return p.name, p.path


def check_lease(actor: Actor, project: str) -> None:
    """有活跃主控租约时，只有持有租约的主会话能改配置。"""
    if actor.kind != "agent":
        return
    from .lease import list_leases
    with read() as s:
        row = next((x for x in list_leases(s) if x["project"] == project), None)
    if row and row["sessionId"] != actor.session:
        raise Refused(f"项目 {project} 主控租约由 {row['actor']} 持有，当前会话只读", next=f"接管主控：ap claim {project} --takeover")


@command
def project_validate(actor: Actor, project: str) -> dict:
    """静态校验 project.yaml 和它引用的文件，不运行任何命令。"""
    _, source = project_of(project)
    text = read_config(project)
    if not text:
        raise Refused("没有项目配置文件", next=f"编辑 {config_path(project)}")
    cfg = checked_config(text)
    warnings = [f"项目里没有 {p}" for p in referenced_files(cfg) if not (Path(source) / p).exists()]
    for step in cfg["verify"]:
        if cfg["tests"] == "platform" and step.get("use") in ("pytest", "playwright"):
            if not (config_path(project).parent / "tests" / step.get("path", "")).exists():
                warnings.append(f"步骤 {step['name']} 的测试目录 projects/{project}/tests/{step.get('path', '')} 还不存在")
    if cfg.get("id") not in (None, project):
        warnings.append(f"配置里的 id 是 {cfg['id']}，与项目编号 {project} 不一致")
    return {"ok": True, "project": project, "deliveryMode": infer_delivery_mode(cfg), "verifySteps": [x["name"] for x in cfg["verify"]],
            "environments": list(cfg.get("environments") or {}), "warnings": warnings, "configHash": digest(text.encode())}


@command
def project_config_save(actor: Actor, project: str, yaml_text: str) -> dict:
    """看板用户保存配置。保存后与已确认的版本不同，须重新确认信任。"""
    if actor.kind != "user":
        raise Refused("只有用户能在看板里保存项目配置", next=f"Agent 请直接编辑 {config_path(project)}，再请用户确认信任")
    project_of(project)
    if len(yaml_text) > MAX_CONFIG or len(read_config(project)) > MAX_CONFIG:
        raise Refused("项目配置超过看板可编辑的大小", next=f"直接编辑 {config_path(project)}")
    cfg = checked_config(yaml_text)
    write_config(project, yaml_text)
    with tx() as s:
        log(s, project, "在看板修改项目配置，等待重新确认信任", source=actor.source, actor=actor.label)
    return {"ok": True, "project": project, "deliveryMode": infer_delivery_mode(cfg), "configHash": digest(yaml_text.encode()), "trusted": False}


def build_prompt(project: str, name: str, mode: str, info: dict, draft: str, notes: str, path: str | None = None) -> str:
    parts = [f"你在为 Gatehelm 起草项目 {project}（{name}）的 project.yaml。目标交付形态：{mode}（{MODE_TEXT[mode][0]}）。",
             SCHEMA_GUIDE, f"静态探测到的技术栈：{'、'.join(info['stacks']) or '无'}"]
    if path:
        parts.append(f"项目目录：{path}。请只读分析，不要运行项目里的脚本，不要改动项目文件。")
    parts.append(f"平台按静态探测生成的参考草案：\n{textwrap.indent(draft, INDENT)}")
    if info["warnings"]:
        parts.append("需要核对的事项：\n" + "\n".join(f"- {w}" for w in info["warnings"]))
    if notes.strip():
        parts.append(f"用户的补充说明：{notes.strip()[:2000]}")
    parts.append("只输出一个 YAML 代码块（语言标记 yaml），内容是完整的 project.yaml，不要输出其他文字。")
    return "\n\n".join(parts)


def project_facts(tree: Tree) -> str:
    """给起草用的仓库摘录：文件清单和静态清单内容，已脱敏。带 Secret 的清单不放进去。"""
    names = sorted(tree.blobs)
    out = [f"仓库文件（共 {len(names)} 个，最多列 300 个）：\n{textwrap.indent(chr(10).join(names[:300]), INDENT)}"]
    wanted = ("package.json", "pyproject.toml", "Cargo.toml", "go.mod", "tauri.conf.json", *COMPOSE_NAMES)
    budget = 40_000
    for path in names:
        parts = path.split("/")
        base = parts[-1]
        manifest = len(parts) <= 3 and (base in wanted or base.startswith("Dockerfile") or path == "scripts/release.sh"
                                        or (parts[0] in K8S_DIRS and base.endswith((".yaml", ".yml"))))
        if not manifest or any(x in SKIP_DIRS for x in parts[:-1]):
            continue
        text = tree.read(path)
        if not text or re.search(r"(?m)^kind:\s*Secret\b", text):
            continue
        text = redact(text)[:min(6000, budget)]
        budget -= len(text)
        out.append(f"文件 {path}：\n{textwrap.indent(text, INDENT)}")
        if budget <= 0:
            break
    return redact("\n\n".join(out))[:60_000]


def analyze(project: str, delivery_mode: str | None) -> tuple[str, str, Path, str, dict]:
    """返回 (名称, 原目录, 读取用仓库, 参考草案, 探测信息)。"""
    name, source = project_of(project)
    src = Path(source) if (Path(source) / ".git").exists() else g.repo(project)
    if not (src / ".git").exists():
        raise Refused("项目的原目录和平台副本都不存在", next="检查项目目录后重新导入")
    draft, info = build_project_draft(src, project, name, delivery_mode)
    return name, source, src, draft, info


def available_agents() -> list[dict]:
    return [{"id": i, "name": n, "installed": bool(found := shutil.which(i)), "bin": found or ""} for i, n in AGENTS.items()]


def scaffold(project: str, delivery_mode: str | None = None, notes: str = "") -> dict:
    """只读：返回分析提示词、命令行和本机可调用的 Agent。"""
    name, source, _, draft, info = analyze(project, delivery_mode)
    text = read_config(project)
    try:
        current = infer_delivery_mode(checked_config(text))
    except Refused:
        current = declared_mode(text) if text else info["recommendedMode"]
    mode = delivery_mode or current
    agents = available_agents()
    first = next((x["id"] for x in agents if x["installed"]), "claude")
    return {"project": project, "name": name, "path": source, "configPath": str(config_path(project)), "deliveryMode": current,
            "recommendedMode": info["recommendedMode"], "modeReason": info["modeReason"], "stacks": info["stacks"],
            "prompt": build_prompt(project, name, mode, info, draft, notes, source),
            "cliCommand": f"ap project scaffold {project} --agent {first} --mode {mode}",
            "validateCommand": f"ap project validate {project}", "availableAgents": agents}


def _agent_command(agent: str, bin_path: str, prompt: str) -> list[str]:
    """各 CLI 的非交互调用。能关工具或限制为只读的都关上。"""
    return {
        "claude": [bin_path, "-p", prompt, "--output-format", "text", "--tools", "", "--strict-mcp-config"],
        "codex": [bin_path, "exec", "--sandbox", "read-only", "--skip-git-repo-check", prompt],
        "opencode": [bin_path, "run", prompt],
        "gemini": [bin_path, "-p", prompt],
    }[agent]


def run_agent(agent: str, bin_path: str, prompt: str) -> str:
    """在空目录里运行，避免加载目标仓库自带的 Hook、插件和客户端配置。输出写文件，超时后不会被子进程卡住。"""
    with tempfile.TemporaryDirectory(prefix="ap-scaffold-") as folder:
        work, out, err = Path(folder) / "work", Path(folder) / "out", Path(folder) / "err"
        work.mkdir()
        with out.open("wb") as o, err.open("wb") as e:
            try:
                p = subprocess.run(_agent_command(agent, bin_path, prompt), cwd=work, shell=False, env=safe_env(),
                                   stdin=subprocess.DEVNULL, stdout=o, stderr=e, timeout=AGENT_TIMEOUT, check=False)
            except subprocess.TimeoutExpired as x:
                raise Refused(f"{agent} 超过 {AGENT_TIMEOUT} 秒没有完成", next="复制提示词，在 Agent 里手动执行") from x
            except OSError as x:
                raise Refused(f"无法启动 {agent}：{x.strerror}", next="复制提示词，在 Agent 里手动执行") from x
        if p.returncode:
            tail = err.read_bytes()[-2000:] or out.read_bytes()[-2000:]
            raise Refused(f"{agent} 返回退出码 {p.returncode}：{redact(tail.decode(errors='replace')).strip()[-300:]}",
                          next="复制提示词，在 Agent 里手动执行")
        return out.read_bytes()[:MAX_FILE].decode(errors="replace")


def extract_config(output: str) -> tuple[str, dict]:
    """从输出里取 YAML：优先最后一个通过校验的代码块，没有代码块时按纯 YAML 处理。"""
    blocks = re.findall(r"(?ms)^```(?:ya?ml)?[ \t]*\r?\n(.*?)^```[ \t]*$", output)
    failure = None
    for text in reversed(blocks) if blocks else [output.strip() + "\n"]:
        try:
            if len(text) > MAX_CONFIG:
                raise Refused("草案超过大小上限")
            return text, checked_config(text)
        except Refused as e:
            failure = failure or e
    raise Refused(f"Agent 的草案没有通过校验：{failure.message}", next="复制提示词手动起草，或补充说明后重试")


@command
def project_scaffold_run(actor: Actor, project: str, agent: str, delivery_mode: str | None = None, notes: str = "") -> dict:
    """调用本机白名单 Agent CLI 起草 project.yaml。只写草案，不会确认信任。"""
    if actor.kind == "worker":
        raise Refused("Worker 不能起草项目配置")
    if agent not in AGENTS:
        raise Refused(f"只能调用 {'、'.join(AGENTS)}")
    check_options(delivery_mode, None)
    project_of(project)
    check_lease(actor, project)
    bin_path = shutil.which(agent)
    if not bin_path:
        raise Refused(f"本机没有找到 {agent} 命令", next=f"用 ap project scaffold {project} 复制提示词，在 Agent 里手动执行")
    name, _, src, draft, info = analyze(project, delivery_mode)
    mode = delivery_mode or info["recommendedMode"]
    prompt = build_prompt(project, name, mode, info, draft, notes) + "\n\n不需要访问任何文件，以下是仓库摘录：\n\n" + project_facts(Tree(src))
    text, cfg = extract_config(run_agent(agent, bin_path, prompt))
    if delivery_mode and cfg.get("delivery_mode", delivery_mode) != delivery_mode:
        raise Refused(f"草案的 delivery_mode 是 {cfg['delivery_mode']}，与要求的 {delivery_mode} 不一致", next="重试或手动修改")
    if cfg.get("id") not in (None, project):
        raise Refused(f"草案的 id 与项目编号 {project} 不一致", next="重试或手动修改")
    write_config(project, text)
    with tx() as s:
        log(s, project, f"用 {AGENTS[agent]} 起草项目配置，等待人工检查和确认信任", source=actor.source, actor=actor.label)
    warnings = ["草案由 Agent 生成，确认信任前请逐条核对要运行的命令"]
    if "delivery_mode" not in cfg:
        warnings.append(f"草案没有写 delivery_mode，按环境推断为 {infer_delivery_mode(cfg)}")
    return {"ok": True, "project": project, "agent": agent, "deliveryMode": infer_delivery_mode(cfg), "yaml": text,
            "configHash": digest(text.encode()), "trusted": False, "warnings": warnings}
