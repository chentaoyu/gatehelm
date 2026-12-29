"""公开发布：真实运行发布脚本，公开仓库用本机裸仓库，gh 用替身，构建只生成占位产物。"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import SH, git

SRC = Path(__file__).resolve().parents[2]
VERSIONED = ("server/pyproject.toml", "server/uv.lock", "server/src/ap/config.py", "web/src/pages/setup.tsx", "app/src-tauri/tauri.conf.json",
             "app/src-tauri/Cargo.toml", "app/src-tauri/Cargo.lock", "README.md")
BUILD = """
OUT="dist-release/${VER}"; mkdir -p "${OUT}"; echo '*' > dist-release/.gitignore
for x in "Gatehelm_${NUM}_aarch64.dmg" "Gatehelm_${NUM}_aarch64.app.tar.gz" SHA256SUMS.txt latest.json; do echo "${x} $$ ${RANDOM}" > "${OUT}/${x}"; done
echo x >> "${HOME}/builds"
printf '%s\\n' "${GATEHELM_NOTES:-自动生成}" > "${OUT}/notes.md"
"""
GH = """#!/bin/sh
'''exec' '{py}' "$0" "$@"
' '''
import hashlib, json, sys
from pathlib import Path
home, args = Path({home!r}), sys.argv[1:]
store = home / "releases.json"
rows = json.loads(store.read_text())
tag = args[2] if len(args) > 2 and args[2].startswith("v") else None
mine = next((r for r in rows if r["tagName"] == tag), None)
files = [Path(x) for x in args if x.startswith("/") and not x.endswith("notes.md")]
def attach(names):
    old = set(a["name"] for a in mine["assets"]) & set(f.name for f in names)
    assert not old or (mine["isDraft"] and "--clobber" in args), "不能覆盖已公开的附件"
    mine["assets"] = [a for a in mine["assets"] if a["name"] not in old] + [dict(name=f.name, state="uploaded", digest="sha256:" + hashlib.sha256(f.read_bytes()).hexdigest()) for f in names]
def latest():
    for r in rows:
        r["isLatest"] = r is mine
verb = args[1]
if verb in ("list", "view"):
    print(json.dumps(rows if verb == "list" else mine))
    sys.exit()
blip = home / "blip"
if blip.exists():
    blip.unlink()
    sys.exit("网络断开")
if verb == "upload" and (home / "cut").exists():
    sys.exit("网络断开")
if verb == "create":
    assert mine is None
    mine = dict(tagName=tag, isDraft=True, isPrerelease=False, isLatest=False, databaseId=7, assets=[], notes=Path(args[args.index("--notes-file") + 1]).read_text())
    rows.append(mine)
    broken = (home / "cut").exists()
    attach(files[:1] if broken else files)
    if not broken:
        mine["isDraft"] = False
        latest()
    store.write_text(json.dumps(rows))
    sys.exit(broken)
if verb == "upload":
    attach(files)
elif verb == "edit":
    if "--draft=false" in args:
        mine["isDraft"] = False
    if "--prerelease" in args:
        mine["isPrerelease"] = True
    if "--latest" in args:
        latest()
else:
    sys.exit("没有模拟的命令")
store.write_text(json.dumps(rows))
"""
# 归档末尾的补齐晚一点写出，相当于机器很忙，解包程序可能已经读完退出
GIT = """#!/bin/bash
[ "$1" = archive ] || exec {git} "$@"
{git} "$@" > "{home}/tar" || exit
[ -s "{home}/tar" ] || exit 0
cat "{home}/tar" && sleep 0.3 && head -c 10240 /dev/zero
"""


@pytest.fixture
def desk(tmp_path):
    """开发仓库、公开仓库和替身 gh。返回运行发布脚本的函数和读取两边状态的函数。"""
    dev, public, home = tmp_path / "dev", tmp_path / "public.git", tmp_path / "home"
    for name in (*VERSIONED, "scripts/release.sh", "scripts/publish.sh"):
        (dev / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(SRC / name, dev / name)
    script = (dev / "scripts/release.sh").read_text()
    head, mark, _ = script.partition('step "构建看板 web/dist"')
    assert mark
    (dev / "scripts/release.sh").write_text(head + BUILD)
    (dev / "docs/releases").mkdir(parents=True)
    (dev / "docs/releases/v9.0.0.md").write_text("九点零的说明\n")
    git(dev, "init", "-qb", "main")
    git(dev, "add", ".")
    git(dev, "commit", "-qm", "内部说明，不能公开")
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "旧文件.txt").write_text("旧\n")
    git(seed, "init", "-qb", "main")
    git(seed, "add", ".")
    git(seed, "-c", "user.name=公开作者", "-c", "user.email=public@example.com", "commit", "-qm", "v1", "--author=公开作者 <public@example.com>")
    git(seed, "tag", "v1.0.0")
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(public))
    home.mkdir()
    (home / "bin").mkdir()
    (home / "bin/gh").write_text(GH.format(py=sys.executable, home=str(home)))
    (home / "bin/git").write_text(GIT.format(git=shutil.which("git"), home=home))
    for x in ("gh", "git"):
        (home / "bin" / x).chmod(0o755)
    (home / "releases.json").write_text(json.dumps([dict(tagName="v1.0.0", isDraft=False, isPrerelease=False, isLatest=True, databaseId=1, assets=[])]))

    def run(*args, ok=True):
        env = os.environ | SH | {"PATH": f"{home}/bin:{os.environ['PATH']}", "GATEHELM_GIT_URL": str(public),
                                 "GATEHELM_RETRY_SECONDS": "0", "HOME": str(home)}
        for name in ("AP_COMMIT", "AP_BASE_COMMIT", "AP_CHANGE_MANIFEST", "AP_VERSION"):
            env.pop(name, None)
        r = subprocess.run(["/bin/bash", str(dev / "scripts/publish.sh"), "v9.0.0", *args], capture_output=True, text=True, timeout=60,
                           env=env)
        assert (r.returncode == 0) == ok, (args, r.returncode, r.stdout, r.stderr)
        return r.stdout + r.stderr

    def state():
        return git(public, "for-each-ref"), json.loads((home / "releases.json").read_text())
    return dev, public, home, run, state


def test_public_release_contains_only_committed_files_and_can_be_withdrawn(desk):
    dev, public, home, run, state = desk
    before = state()

    # 预演什么都不写；私有内容和已经被占用的标签会停在推送之前
    assert "预演通过" in run("--dry-run") and state() == before
    (dev / "docs/a.md").write_text("主机 192.168." + "7.8\n")
    git(dev, "add", ".")
    git(dev, "commit", "-qm", "混入内网地址")
    assert "私有内容" in run(ok=False) and state() == before
    git(dev, "reset", "-q", "--hard", "HEAD~1")
    git(public, "tag", "v9.0.0", "v1.0.0")
    assert "拒绝覆盖" in run(ok=False)
    git(public, "tag", "-d", "v9.0.0")
    assert state() == before

    # 上传到一半中断：最新版不变，重跑补完，只有一个新提交。推送先短暂断开一次，单独重试
    hook = public / "hooks/pre-receive"
    hook.write_text(f'#!/bin/sh\n[ -e "{home}/pushed" ] || {{ touch "{home}/pushed"; exit 1; }}\n')
    hook.chmod(0o755)
    (dev / "没提交.txt").write_text("草稿\n")
    (home / "cut").touch()
    (home / "builds").unlink()
    run(ok=False)
    rows = {x["tagName"]: x for x in state()[1]}
    assert rows["v1.0.0"]["isLatest"] and rows["v9.0.0"]["isDraft"]
    (home / "cut").unlink()
    first = {a["name"]: a["digest"] for a in rows["v9.0.0"]["assets"]}
    (home / "blip").touch()  # 再短暂断一次，单步重试就能过去，不用重新构建
    run()
    assert (home / "builds").read_text() == "x\n" * 2
    rows = {x["tagName"]: x for x in state()[1]}
    assert rows["v9.0.0"]["isLatest"] and not rows["v9.0.0"]["isDraft"] and len({a["name"] for a in rows["v9.0.0"]["assets"]}) == len(rows["v9.0.0"]["assets"]) == 4
    now = {a["name"]: a["digest"] for a in rows["v9.0.0"]["assets"]}
    assert first and all(now[k] != v for k, v in first.items())  # 半截草稿里的旧附件换成本次构建的，不混用两次的产物
    assert git(public, "rev-list", "--count", "main") == "2" and git(public, "rev-parse", "main") == git(public, "rev-parse", "v9.0.0^{commit}")
    assert set(git(public, "-c", "core.quotePath=false", "ls-tree", "-r", "--name-only", "main").splitlines()) == set(git(dev, "ls-files").splitlines())
    told = git(public, "log", "-1", "--format=%an %ae %cn %ce %B", "main")
    assert told.startswith("公开作者 public@example.com 公开作者 public@example.com") and "内部说明" not in told
    assert '"9.0.0"' in git(public, "show", "main:server/src/ap/config.py")
    done = state()
    assert "禁止覆盖" in run(ok=False) and state() == done

    # 撤下：上一版恢复为最新，标签和附件都保留，重复执行结果相同
    run("--withdraw")
    refs, rows = state()
    rows = {x["tagName"]: x for x in rows}
    assert refs == done[0] and rows["v1.0.0"]["isLatest"] and rows["v9.0.0"]["isPrerelease"] and len(rows["v9.0.0"]["assets"]) == 4
    withdrawn = state()
    run("--withdraw")
    assert state() == withdrawn
