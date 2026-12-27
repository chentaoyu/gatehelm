#!/usr/bin/env bash
# 本地打包与发布 Gatehelm，或只同步版本号。
#   bash scripts/release.sh v1.2.3 [--sync-version] [--publish] [--skip-dmg]
# --sync-version 只同步版本号，不构建、不提交、不推送。
# 产物在 dist-release/v1.2.3/。--publish 会提交版本号、打 Tag、推送并创建 GitHub Release。
# 本机私有词（域名、项目名等）用环境变量 GATEHELM_PRIVATE_PATTERN（扩展正则）追加到检查里，不要写进仓库。
set -euo pipefail

REPO="${GATEHELM_REPO:-chentaoyu/gatehelm}"
WEBSITE="https://chentaoyu.github.io/gatehelm/"
INSTALL_CMD="curl -fsSL ${WEBSITE}install.sh | bash"
# 不允许进入安装包和公开仓库的内容：内网地址和个人主目录路径，占位写法除外。
# 不查 10.x 网段：压缩后的图标路径数据里有同样形状的数字
PRIVATE='192\.168\.[0-9]+\.[0-9]+|/Users/[a-zA-Z0-9._-]+/'
PLACEHOLDER='/Users/(you|someone|me|name|username|user|example|Shared)/'
[ -z "${GATEHELM_PRIVATE_PATTERN:-}" ] || PRIVATE="${PRIVATE}|${GATEHELM_PRIVATE_PATTERN}"

die() { echo "错误：$*" >&2; exit 1; }
step() { echo "==> $*"; }
usage() { echo "用法：bash scripts/release.sh <vX.Y.Z> [--sync-version] [--publish] [--skip-dmg]" >&2; exit 2; }
# 从标准输入或参数里找私有内容，每行一处；没有找到时输出为空
private_in() { grep -aoE "${PRIVATE}" "$@" | grep -vE "(^|:)${PLACEHOLDER}\$" || true; }

sync_versions() {
  step "同步版本号 $1"
  python3 -I - "$1" <<'PY'
import re
import sys
from pathlib import Path

num = sys.argv[1]
# 文件、匹配版本号前缀的表达式、是否必须存在
targets = [
    ("server/pyproject.toml", r'(?m)^(version = ")[^"]*', True),
    ("server/uv.lock", r'(?m)^(name = "gatehelm"\nversion = ")[^"]*', True),
    ("server/src/ap/config.py", r'(?m)^(APP_NAME,\s*APP_VERSION\s*=\s*"Gatehelm",\s*")[^"]*', True),
    ("web/src/pages/setup.tsx", r"(?m)^(export const VERSION = ')[^']*", True),
    ("app/src-tauri/tauri.conf.json", r'(?m)^(\s*"version": ")[^"]*', True),
    ("app/src-tauri/Cargo.toml", r'(?m)^(version = ")[^"]*', True),
    ("app/src-tauri/Cargo.lock", r'(?m)^(name = "agent-platform-app"\nversion = ")[^"]*', True),
    ("README.md", r'(?m)^(官网：[^\n]*版本：`v)[^`]*', True),
]
changed = []
for name, pattern, required in targets:
    path = Path(name)
    if not path.is_file():
        if required:
            sys.exit(f"错误：缺少目标文件 {name}")
        continue
    text, count = re.subn(pattern, lambda m: m[1] + num, path.read_text(encoding="utf-8"), count=1)
    if count:
        changed.append((path, text))
    elif required:
        sys.exit(f"错误：{name} 里没有找到版本号")
# 全部匹配上才写，避免只改了一半
for path, text in changed:
    path.write_text(text, encoding="utf-8")
PY
}

VER=""
SYNC_ONLY=0
PUBLISH=0
DMG=1
for arg in "$@"; do
  case "${arg}" in
    --sync-version) SYNC_ONLY=1 ;;
    --publish) PUBLISH=1 ;;
    --skip-dmg) DMG=0 ;;
    -h|--help) usage ;;
    -*) usage ;;
    *) [ -z "${VER}" ] || usage; VER="${arg}" ;;
  esac
done
[ -n "${VER}" ] || usage
printf '%s' "${VER}" | grep -Eq '^v[0-9]+\.[0-9]+\.[0-9]+$' || die "版本号应为 vX.Y.Z，收到 ${VER}"
[ "${SYNC_ONLY}" = 0 ] || [ "${PUBLISH}" = 0 ] || die "--sync-version 只同步版本号，不能和 --publish 一起用"
[ "${SYNC_ONLY}" = 0 ] || [ "${DMG}" = 1 ] || die "--sync-version 只同步版本号，不能和 --skip-dmg 一起用"
[ "${PUBLISH}" = 0 ] || [ "${DMG}" = 1 ] || die "发布必须包含 dmg，--publish 不能和 --skip-dmg 一起用"
NUM="${VER#v}"

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "${ROOT}"
command -v python3 >/dev/null 2>&1 || die "缺少命令：python3"
if [ "${SYNC_ONLY}" = 1 ]; then
  sync_versions "${NUM}"
  step "已完成版本号同步：${NUM}（未构建、未提交、未推送）"
  exit 0
fi

# 表达式写错时 grep 返回 2，必须当场停下，否则检查会静默放行
code=0; echo | grep -qE "${PRIVATE}" || code=$?
[ "${code}" -le 1 ] || die "GATEHELM_PRIVATE_PATTERN 不是有效的扩展正则"

export PATH="${PATH}:/opt/homebrew/opt/rustup/bin"
[ "$(uname -s)" = Darwin ] || die "只能在 macOS 上打包"
for tool in git node pnpm cargo python3 shasum tar codesign; do
  command -v "${tool}" >/dev/null 2>&1 || die "缺少命令：${tool}"
done

# ---------- 发布前检查：有问题要在改任何文件之前发现 ----------
if [ "${PUBLISH}" = 1 ]; then
  command -v gh >/dev/null 2>&1 || die "缺少 gh，先安装并登录 GitHub CLI"
  gh auth status >/dev/null 2>&1 || die "gh 没有登录：gh auth login"
  [ -z "$(git status --porcelain)" ] || die "工作树不干净，先提交或清理"
  git symbolic-ref -q HEAD >/dev/null || die "当前不在任何分支上"
  git remote get-url origin 2>/dev/null | grep -q "${REPO}" || die "origin 须指向 ${REPO}"
  ! git rev-parse -q --verify "refs/tags/${VER}" >/dev/null || die "Tag ${VER} 已存在"
  # 推送会带上全部历史，历史里出现过私有内容就会一起公开
  if [ "${GATEHELM_ALLOW_PRIVATE_HISTORY:-0}" != 1 ]; then
    hit="$(git log -p --no-color --format='commit %h%n%B' HEAD |
      grep -aoE "^commit [0-9a-f]+\$|${PRIVATE}" | grep -vxE "${PLACEHOLDER}" |
      awk '/^commit /{c = $2; next} !seen[c]++ && n++ < 3 {printf "%s ", c}' || true)"
    [ -z "${hit}" ] || die "提交历史里含私有内容（如 ${hit}），推送到 ${REPO} 会公开它们。请从干净历史的仓库发布；确认可以公开时设 GATEHELM_ALLOW_PRIVATE_HISTORY=1"
  fi
fi

sync_versions "${NUM}"

step "构建看板 web/dist"
pnpm --dir web install --frozen-lockfile
pnpm --dir web build
[ -f web/dist/index.html ] || die "web/dist 构建失败"

step "装填运行时"
BUNDLE="${ROOT}/app/dist-bundle"
RUNTIME="${BUNDLE}/runtime"
rm -rf "${RUNTIME}"
mkdir -p "${RUNTIME}/web"
# 目录自己忽略自己，构建产物不会让工作树变脏
echo '*' > "${BUNDLE}/.gitignore"
# 只装已纳入版本管理的文件，避免带上 .venv、缓存和本机私有文件
git ls-files -z -- server/pyproject.toml server/uv.lock server/src toolkits AGENTS.md scripts/install.sh |
  while IFS= read -r -d '' f; do
    mkdir -p "${RUNTIME}/$(dirname "${f}")"
    cp "${f}" "${RUNTIME}/${f}"
  done
# 服务端按 AP_WEB 读静态文件，指向 runtime/web
cp -R web/dist/. "${RUNTIME}/web/"
printf '%s\n' "${NUM}" > "${RUNTIME}/VERSION"

step "检查私有内容"
found="$(private_in -rH "${RUNTIME}" | head -n 5)"
[ -z "${found}" ] || die "运行时里混入了私有内容：${found}"

step "构建 App"
pnpm --dir app install --frozen-lockfile
HOST="$(rustc -vV | awk '/^host:/ {print $2}')"
case "${HOST}" in
  aarch64-*) ARCH=aarch64; OTHER=x86_64-apple-darwin ;;
  *) ARCH=x86_64; OTHER=aarch64-apple-darwin ;;
esac
TARGET="${HOST}"
if command -v rustup >/dev/null 2>&1 && rustup target list --installed | grep -qx "${OTHER}"; then
  TARGET=universal-apple-darwin
  ARCH=universal
fi
BUNDLES=app
[ "${DMG}" = 1 ] && BUNDLES=app,dmg
OUT_TARGET="${CARGO_TARGET_DIR:-${ROOT}/app/src-tauri/target}/${TARGET}/release"
rm -rf "${OUT_TARGET}/bundle"
# GATEHELM_DIST 关掉开发模式的本机路径，remap 去掉二进制里的主目录。
# Tauri 只接受 true 或 false，固定用 CI=true 覆盖平台的 CI=1，制作 dmg 时不弹访达窗口。
(cd app && GATEHELM_DIST=1 RUSTFLAGS="--remap-path-prefix=${HOME}=/build" CI=true \
  pnpm exec tauri build --config src-tauri/tauri.release.conf.json --target "${TARGET}" --bundles "${BUNDLES}")

APP="${OUT_TARGET}/bundle/macos/Gatehelm.app"
[ -d "${APP}" ] || die "没有生成 ${APP}"
[ -f "${APP}/Contents/Resources/runtime/server/src/ap/cli.py" ] || die "App 里缺少运行时"
[ -f "${APP}/Contents/Resources/runtime/VERSION" ] || die "App 里缺少 VERSION"
[ -f "${APP}/Contents/Resources/runtime/scripts/install.sh" ] || die "App 里缺少更新脚本"
codesign --verify --deep --strict "${APP}" || die "App 签名校验失败"
if [ -n "$(private_in "${APP}/Contents/MacOS/gatehelm")" ] || grep -qaF "${HOME}/" "${APP}/Contents/MacOS/gatehelm"; then
  die "可执行文件里含私有内容或本机路径"
fi

step "打包"
OUT="${ROOT}/dist-release/${VER}"
rm -rf "${OUT}"
mkdir -p "${OUT}"
echo '*' > "${ROOT}/dist-release/.gitignore"
TARBALL="Gatehelm_${NUM}_${ARCH}.app.tar.gz"
COPYFILE_DISABLE=1 tar -C "$(dirname "${APP}")" -czf "${OUT}/${TARBALL}" Gatehelm.app
DMG_NAME=""
if [ "${DMG}" = 1 ]; then
  DMG_NAME="Gatehelm_${NUM}_${ARCH}.dmg"
  cp "${OUT_TARGET}"/bundle/dmg/*.dmg "${OUT}/${DMG_NAME}"
fi
(cd "${OUT}" && shasum -a 256 "${TARBALL}" ${DMG_NAME:+"${DMG_NAME}"} > SHA256SUMS.txt)

# 更新说明：优先用 GATEHELM_NOTES，否则取上个版本以来的提交标题
PREV="$(git describe --tags --abbrev=0 --match 'v[0-9]*' --exclude "${VER}" 2>/dev/null || true)"
if [ -n "${GATEHELM_NOTES:-}" ]; then
  printf '%s\n' "${GATEHELM_NOTES}" > "${OUT}/notes.md"
elif [ -n "${PREV}" ]; then
  git log --no-merges --pretty='- %s' "${PREV}..HEAD" | head -n 30 > "${OUT}/notes.md"
else
  echo "Gatehelm 首个公开版本。" > "${OUT}/notes.md"
fi
[ -z "$(private_in "${OUT}/notes.md")" ] || die "更新说明含私有内容，用 GATEHELM_NOTES 指定"

python3 -I - "${OUT}" "${VER}" "${ARCH}" "${REPO}" "${WEBSITE}" "${INSTALL_CMD}" "${TARBALL}" "${DMG_NAME}" <<'PY'
import datetime
import json
import sys
from pathlib import Path

out, tag, arch, repo, website, install, tarball, dmg = sys.argv[1:]
out = Path(out)
base = f"https://github.com/{repo}/releases/download/{tag}"
sums = dict(reversed(line.split()) for line in (out / "SHA256SUMS.txt").read_text().splitlines())
data = {
    "version": tag[1:],
    "tag": tag,
    "publishedAt": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "website": website,
    "repo": repo,
    "arch": arch,
    "installCmd": install,
    "notes": (out / "notes.md").read_text().strip(),
    "assets": {"dmg": f"{base}/{dmg}" if dmg else None, "tarball": f"{base}/{tarball}", "sha256": f"{base}/SHA256SUMS.txt"},
    "checksums": {"dmg": sums.get(dmg), "tarball": sums[tarball]},
}
(out / "latest.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
PY

if [ "${PUBLISH}" = 0 ]; then
  step "完成：${OUT}"
  ls -l "${OUT}"
  echo "版本号改动留在工作树里，没有提交、打 Tag 或推送。"
  exit 0
fi

step "提交版本号、打 Tag、推送"
for f in server/pyproject.toml server/uv.lock server/src/ap/config.py web/src/pages/setup.tsx app/src-tauri/tauri.conf.json app/src-tauri/Cargo.toml app/src-tauri/Cargo.lock README.md; do
  if [ -f "${f}" ]; then git add -- "${f}"; fi
done
git diff --cached --quiet || git commit -m "chore(release): ${VER}"
[ -z "$(git status --porcelain)" ] || die "构建改动了版本文件之外的内容，检查后再发布"
git tag -a "${VER}" -m "Gatehelm ${VER}"
git push origin HEAD
git push origin "${VER}"

step "创建 GitHub Release"
gh release create "${VER}" --repo "${REPO}" --verify-tag --latest --title "Gatehelm ${VER}" --notes-file "${OUT}/notes.md" \
  "${OUT}/${DMG_NAME}" "${OUT}/${TARBALL}" "${OUT}/SHA256SUMS.txt" "${OUT}/latest.json"
step "已发布 ${VER}，官网由 GitHub Actions 同步"
echo "提示：如从独立发布仓库发布，请回到开发仓库同步版本号：bash scripts/release.sh ${VER} --sync-version"
