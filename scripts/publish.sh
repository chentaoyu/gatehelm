#!/usr/bin/env bash
# bash scripts/publish.sh vX.Y.Z             从当前 HEAD 发布，推送后中断可用同一提交重跑
# bash scripts/publish.sh vX.Y.Z --dry-run   只在临时克隆中提交和打标签，保留构建产物
# bash scripts/publish.sh vX.Y.Z --verify    核对 GitHub 最新版、安装脚本和两种安装包
# bash scripts/publish.sh vX.Y.Z --withdraw  恢复上一正式版，将当前版改为预发布
# GATEHELM_REPO=owner/name，GATEHELM_GIT_URL 可另指定克隆和推送地址。
# GATEHELM_BASE_URL 同 install.sh；镜像的安装脚本默认在其下的 install.sh，
# 也可用 GATEHELM_INSTALL_URL 指定。预演输出目录可设 GATEHELM_OUTPUT_DIR。
# 更新说明优先用 GATEHELM_NOTES，其次取发布提交中的 docs/releases/vX.Y.Z.md。
# 推送、创建、补传和转正式版各最多尝试 3 次，失败后先核对远端，间隔 GATEHELM_RETRY_SECONDS（默认 5 秒）。
# 用同一提交重跑时，只补齐或替换同一草稿中与本次构建不符的附件，四份校验和全部一致才公开。
set -euo pipefail

die() { echo "错误：$*" >&2; exit 1; }
usage() { echo "用法：bash scripts/publish.sh vX.Y.Z [--dry-run|--verify|--withdraw]" >&2; exit 2; }
[ "$#" -ge 1 ] && [ "$#" -le 2 ] || usage
tag="$1"
mode="${2:-publish}"
[[ "$tag" =~ ^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] || usage
case "$mode" in
  publish) [ "$#" = 1 ] || usage ;;
  --dry-run|--verify|--withdraw) ;;
  *) usage ;;
esac

# 平台不会加载用户的 shell 启动文件。保留已有工具和镜像替身的优先级。
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:/opt/homebrew/opt/rustup/bin:$HOME/.cargo/bin:$HOME/Library/pnpm"
if ! command -v node >/dev/null || ! command -v pnpm >/dev/null; then
  for bin in "${NVM_DIR:-$HOME/.nvm}"/versions/node/*/bin; do
    if [ -x "$bin/node" ] && [ -x "$bin/pnpm" ]; then PATH="$PATH:$bin"; break; fi
  done
fi
export GH_PROMPT_DISABLED=1 GH_NO_UPDATE_NOTIFIER=1
repo="${GATEHELM_REPO:-chentaoyu/gatehelm}"
remote="${GATEHELM_GIT_URL:-https://github.com/$repo.git}"
base="${GATEHELM_BASE_URL:-https://github.com/$repo/releases}"
install="${GATEHELM_BASE_URL:-https://chentaoyu.github.io/gatehelm}/install.sh"
root="$(cd "$(dirname "$0")/.." && pwd)"
output="${GATEHELM_OUTPUT_DIR:-$root/dist-release}"
case "$output" in /*) ;; *) output="$PWD/$output" ;; esac
work="$(mktemp -d "${TMPDIR:-/tmp}/gatehelm-publish.XXXXXX")"
case "$work" in /*) ;; *) work="$PWD/$work" ;; esac
mount="$work/dmg"
cleanup() {
  if [ -d "$mount" ]; then
    hdiutil detach "$mount" -quiet || hdiutil detach "$mount" -force -quiet || :
  fi
  cd /
  rm -rf "$work"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

wait_retry() {
  if [ "$1" != 3 ]; then sleep "$retry_seconds"; fi
}

# 每次读取都清空上次的输出，避免把断网时的半份响应当作远端状态。
remote_read() {
  local dest="$1" attempt
  shift
  for attempt in 1 2 3; do
    if "$@" > "$dest"; then return 0; fi
    [ "$mode" != --withdraw ] && [ "$attempt" != 3 ] || die "无法读取远端状态"
    wait_retry "$attempt"
  done
}

# 只有刚尝试创建或转正式版时，才可能是本次发布已成功但响应丢失。
release_state() {
  remote_read "$work/releases" gh release list --repo "$repo" --limit 1000 --json tagName,isDraft,isPrerelease,isLatest
  python3 -I - "$work/releases" "$mode" "$tag" "${1:-}" <<'PY'
import json, re, sys

path, mode, tag, attempted = sys.argv[1:]
def version(t):
    if not re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+', t):
        sys.exit(f"错误：不能比较版本号 {t}")
    return tuple(map(int, t[1:].split(".")))

with open(path) as f:
    rows = json.load(f)
if sum(r["tagName"] == tag for r in rows) > 1:
    sys.exit(f"错误：{tag} 有多个同名 Release 或草稿，无法确认发布状态")
releases = {r["tagName"]: r for r in rows}
stable = [t for t, r in releases.items() if not r["isDraft"] and not r["isPrerelease"]]
current = next((t for t in stable if releases[t]["isLatest"]), None)
if not current:
    sys.exit("错误：未找到最新正式版")
if mode != "--withdraw":
    if tag in releases and not releases[tag]["isDraft"]:
        if attempted in ("create", "edit") and current == tag:
            print("published")
            sys.exit()
        sys.exit(f"错误：{tag} 已有 Release，禁止覆盖")
    if version(tag) <= version(current):
        sys.exit(f"错误：{tag} 必须高于最新正式版 {current}")
    print("draft" if tag in releases else "new")
elif tag not in releases or releases[tag]["isDraft"]:
    if version(current) >= version(tag):
        sys.exit(f"错误：最新版本已变为 {current}，不能撤下 {tag}")
    print("-", current, "unpublished")
else:
    previous = max((t for t in stable if version(t) < version(tag)), key=version, default=None)
    if not previous:
        sys.exit("错误：没有上一正式版，不能撤下")
    if current not in (tag, previous):
        sys.exit(f"错误：最新版本已变为 {current}，不能撤下 {tag}")
    print(previous, current, int(releases[tag]["isPrerelease"]))
PY
}

withdraw() {
  release_state > "$work/state"
  read -r previous current withdrawn < "$work/state"
  if [ "$withdrawn" = unpublished ]; then
    echo "$tag 没有正式发布，无需撤下，最新版仍是 $current"
    return 0
  fi
  # 先指定上一版。若第二步失败，重跑仅补做标为预发布。
  if [ "$current" = "$tag" ]; then
    gh release edit "$previous" --repo "$repo" --latest
  fi
  if [ "$withdrawn" = 0 ]; then
    gh release edit "$tag" --repo "$repo" --prerelease
  fi
  release_state > "$work/state"
  read -r previous current withdrawn < "$work/state"
  [ "$current" = "$previous" ] && [ "$withdrawn" = 1 ] || die "撤下尚未完成，请重跑 --withdraw"
  echo "已恢复 $previous 为最新正式版，$tag 为预发布，保留全部标签和附件"
}

# 构建前记住草稿编号。此后每次根据 GitHub 的摘要重算待传清单，
# 兼容替换时先删后传、部分上传成功和上传成功但响应丢失。
check_assets() {
  remote_read "$work/release" gh release view "$tag" --repo "$repo" --json tagName,isDraft,databaseId,assets
  python3 -I - "$work" "$tag" "$@" > "$work/pending" <<'PY'
import hashlib, json, sys
from pathlib import Path

work, tag, state = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
release = json.loads((work / "release").read_bytes())
identity = work / "draft-id"
if release["tagName"] != tag or release["isDraft"] is not (state == "draft") or not release["databaseId"]:
    sys.exit(f"错误：无法确认 {tag} 的发布状态")
if identity.exists() and identity.read_text() != str(release["databaseId"]):
    sys.exit(f"错误：{tag} 草稿已被替换，停止发布")
identity.write_text(str(release["databaseId"]))
if len(sys.argv) == 4:
    sys.exit()
pending = {p.name: p for p in map(Path, sys.argv[4:])}
for asset in release["assets"]:
    name = asset["name"]
    path = pending.pop(name, None)
    if not path:
        sys.exit(f"错误：附件 {name} 多余或重复，拒绝续发")
    if asset.get("state") == "starter":
        print("替换", name)
    elif asset.get("state") != "uploaded" or not asset.get("digest"):
        sys.exit(f"错误：无法确认附件 {name} 的上传状态或校验和，拒绝续发")
    elif asset["digest"] != "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest():
        print("替换", name)
for name in pending:
    print("补传", name)
PY
  if [ "$1" = published ] && [ -s "$work/pending" ]; then
    die "已公开的附件与本次构建不符，禁止覆盖"
  fi
}

fetch() {
  curl -fsSL --connect-timeout 10 --max-time 90 --retry 2 --retry-all-errors --retry-max-time 30 -o "$2" "$1"
}

check_installer() {
  [ -s "$1" ] && bash -n "$1" && grep -q -- '--dry-run' "$1" &&
    grep -q '^main "\$@"' "$1" || die "安装脚本缺失或不可用"
}

check_app() {
  local app="$1/Gatehelm.app" runtime="$1/Gatehelm.app/Contents/Resources/runtime"
  [ -x "$app/Contents/MacOS/gatehelm" ] || die "安装包不完整"
  codesign --verify --deep --strict "$app" || die "App 签名校验失败"
  [ "$(cat "$runtime/VERSION")" = "${tag#v}" ] || die "包内 VERSION 和 $tag 不符"
  # 早期版本仅在官网发布安装脚本，没有随包更新。
  if [ -f "$runtime/scripts/install.sh" ]; then check_installer "$runtime/scripts/install.sh"; fi
}

# 上传后元数据可能稍晚生效。下载前后都要能成功读取最新版本。
check_latest() {
  local attempt current
  for attempt in 1 2 3 4 5; do
    if current="$(gh release view --repo "$repo" --json tagName --jq .tagName)" && [ "$current" = "$tag" ]; then
      if [ "$1" = after ]; then return 0; fi
      if fetch "$base/latest/download/latest.json" "$work/latest.json" &&
        [ "$(plutil -extract tag raw -o - "$work/latest.json")" = "$tag" ]; then return 0; fi
    fi
    [ "$attempt" != 5 ] || die "无法确认 GitHub 最新版和 latest.json 均为 $tag"
    echo "等待 $tag 的发布信息生效"
    sleep 3
  done
}

verify() {
  local arch tarball dmg url
  check_latest before
  cd "$work"
  arch="$(plutil -extract arch raw -o - latest.json)"
  case "$arch" in universal|aarch64|x86_64) ;; *) die "未知的安装包架构" ;; esac
  tarball="Gatehelm_${tag#v}_$arch.app.tar.gz"
  dmg="Gatehelm_${tag#v}_$arch.dmg"
  url="$base/download/$tag"
  fetch "$url/SHA256SUMS.txt" SHA256SUMS.txt
  fetch "$url/$tarball" "$tarball"
  fetch "$url/$dmg" "$dmg"
  python3 -I - "$tag" "$tarball" "$dmg" "$repo" "$base" <<'PY'
import hashlib, json, sys
from pathlib import Path

tag, tarball, dmg, repo, base = sys.argv[1:]
meta = json.loads(Path("latest.json").read_bytes())
if meta["tag"] != tag or meta["version"] != tag[1:] or meta["repo"] != repo:
    sys.exit("错误：latest.json 版本或仓库不符")
sums = [line.split() for line in Path("SHA256SUMS.txt").read_text().splitlines()]
for key, name in (("tarball", tarball), ("dmg", dmg), ("sha256", "SHA256SUMS.txt")):
    if meta["assets"][key] not in [f"{b}/download/{tag}/{name}" for b in (base, f"https://github.com/{repo}/releases")]:
        sys.exit(f"错误：latest.json 中的 {name} 地址不符")
    if key != "sha256":
        digest = hashlib.sha256(Path(name).read_bytes()).hexdigest()
        if [s for s, n in sums if n.lstrip("*") == name] != [digest] or meta["checksums"][key] != digest:
            sys.exit(f"错误：{name} 校验和不符")
PY
  fetch "${GATEHELM_INSTALL_URL:-$install}" install.sh
  check_installer install.sh
  mkdir unpacked
  tar -C unpacked -xzf "$tarball"
  check_app unpacked
  mkdir "$mount"
  hdiutil attach "$dmg" -readonly -nobrowse -noautoopen -mountpoint "$mount" -quiet
  check_app "$mount"
  hdiutil detach "$mount" -quiet
  [ ! -d "$mount" ] || rmdir "$mount"
  check_latest after
  echo "$tag 线上核对通过：最新版、安装脚本、两份校验和、App 签名和包内版本"
}

case "$mode" in
  --verify) verify; exit ;;
  --withdraw) withdraw; exit ;;
esac

# 仅从 release.sh 载入私有内容检查的定义，规则结构变化时拒绝发布。
check_snapshot() (
  local status=0
  git show HEAD:scripts/release.sh > "$work/release.sh"
  awk '/^PRIVATE=/{copy=1} copy{block=block $0 ORS} /^private_in\(\)/{print block; exit}' \
    "$work/release.sh" > "$work/rules.sh"
  [ -s "$work/rules.sh" ] || die "未找到 release.sh 私有内容检查规则"
  source "$work/rules.sh"
  : "${PRIVATE:?}" "${PLACEHOLDER:?}"
  export LC_ALL=C
  git ls-tree -rz --name-only HEAD | tr '\0' '\n' > "$work/metadata"
  git cat-file commit HEAD >> "$work/metadata"
  git cat-file tag "refs/tags/$tag" >> "$work/metadata"
  # 直接查 Git 对象，包含二进制文件，避免漏扫忽略文件或构建期间被替换的文件。
  git grep -haoE -e "$PRIVATE" HEAD -- > "$work/hits" || status=$?
  [ "$status" -le 1 ] || die "快照检查失败，请核对 GATEHELM_PRIVATE_PATTERN"
  if grep -vxE "$PLACEHOLDER" "$work/hits" >/dev/null || [ -n "$(private_in "$work/metadata")" ]; then
    die "待推送的快照、提交或标签含私有内容，已停止发布"
  fi
)

# 原子推送失败后只接受两种状态：两个引用都已到位，或都还没变。
read_refs() {
  remote_read "$work/refs" git ls-remote --refs origin "$branch" "$ref"
  remote_head="$(awk -v name="$branch" '$2 == name {print $1}' "$work/refs")"
  remote_tag="$(awk -v name="$ref" '$2 == name {print $1}' "$work/refs")"
}

push_snapshot() {
  local attempt
  for attempt in 1 2 3; do
    echo "原子推送快照和标签（第 $attempt 次）"
    if git push --atomic origin "$commit:$branch" "$label:$ref"; then return 0; fi
    wait_retry "$attempt"
    read_refs
    if [ "$remote_head" = "$commit" ] && [ "$remote_tag" = "$label" ]; then return 0; fi
    [ "$remote_head" = "$parent" ] && [ -z "$remote_tag" ] || die "远端分支或标签已变化，拒绝覆盖"
  done
  die "推送失败，请用同一提交重跑"
}

# 创建失败可能已经留下草稿。此后只允许操作这一份草稿，不能回到创建步骤。
refresh_release() {
  local attempted="$1" previous="$state"
  read_refs
  [ "$remote_head" = "$commit" ] && [ "$remote_tag" = "$label" ] || die "远端快照或标签已变化，停止发布"
  release_state "$attempted" > "$work/state"
  read -r state < "$work/state"
  if [ "$attempted" = start ] && [ "$state" != "$previous" ]; then
    die "推送期间 Release 状态发生变化，停止发布"
  fi
  if [ "$state" = new ]; then
    [ "$previous" = new ] || die "草稿已消失，停止发布"
  else
    check_assets "$state" "${assets[@]}"
  fi
}

publish_release() {
  local attempt action name
  local -a pending
  refresh_release start
  for attempt in 1 2 3; do
    [ "$state" = new ] || break
    echo "创建 GitHub Release（第 $attempt 次）"
    if gh release create "$tag" --repo "$repo" --verify-tag --latest --title "Gatehelm $tag" \
        --notes-file "$out/notes.md" "${assets[@]}"; then return 0; fi
    wait_retry "$attempt"
    refresh_release create
  done
  [ "$state" != new ] || die "创建 Release 失败，请用同一提交重跑"
  if [ "$state" = published ]; then return 0; fi

  for attempt in 1 2 3; do
    [ -s "$work/pending" ] || break
    pending=()
    if grep -q '^替换 ' "$work/pending"; then pending+=(--clobber); fi
    while read -r action name; do
      pending+=("$out/$name")
    done < "$work/pending"
    echo "补齐草稿附件（第 $attempt 次）"
    gh release upload "$tag" --repo "$repo" "${pending[@]}" || wait_retry "$attempt"
    refresh_release upload
  done
  [ ! -s "$work/pending" ] || die "草稿附件仍不完整，请用同一提交重跑"

  for attempt in 1 2 3; do
    echo "转为正式版（第 $attempt 次）"
    if gh release edit "$tag" --repo "$repo" --tag "$tag" --verify-tag --draft=false --prerelease=false \
        --latest --title "Gatehelm $tag" --notes-file "$out/notes.md"; then return 0; fi
    wait_retry "$attempt"
    refresh_release edit
    if [ "$state" = published ]; then return 0; fi
    [ ! -s "$work/pending" ] || die "草稿附件发生变化，停止发布"
  done
  die "转为正式版失败，请用同一提交重跑"
}

retry_seconds="${GATEHELM_RETRY_SECONDS:-5}"
[[ "$retry_seconds" =~ ^[0-9]+([.][0-9]+)?$ ]] || die "GATEHELM_RETRY_SECONDS 应为非负秒数"
cd "$root"
source_commit="$(git rev-parse --verify HEAD)"
[ "${AP_COMMIT:-$source_commit}" = "$source_commit" ] || die "HEAD 和 AP_COMMIT 不符"
[ "${AP_VERSION:-$tag}" = "$tag" ] || die "版本和 AP_VERSION 不符"
release_state > "$work/state"
read -r state < "$work/state"
if [ "$state" = draft ]; then check_assets draft; fi
echo "克隆公开仓库，导出已提交文件"
git clone --quiet --no-checkout -- "$remote" "$work/public"
tree="$(git rev-parse "$source_commit^{tree}")"
# tar 读到结束标记就可能退出，先写完归档，避免 git 写末尾填充时收到 SIGPIPE。
git archive --format=tar "$tree" > "$work/source.tar"
tar -xf "$work/source.tar" -C "$work/public"
rm "$work/source.tar"
cd "$work/public"
branch="$(git symbolic-ref HEAD)"
parent="$(git rev-parse --verify HEAD)"
GIT_AUTHOR_NAME="$(git log -1 --format=%an)"
GIT_AUTHOR_EMAIL="$(git log -1 --format=%ae)"
export GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL
export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME" GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"
# 未检出的克隆索引为空，强制纳入源仓库已跟踪但被忽略的文件。
git add -f -- .
[ "$(git write-tree)" = "$tree" ] || die "导出的文件与源提交不一致"
git ls-files -s > "$work/modes"
if grep -qv '^100' "$work/modes"; then die "快照含链接或子模块，不能安全打包"; fi
bash scripts/release.sh "$tag" --sync-version
git add -u
snapshot="$(git write-tree)"
message="Gatehelm $tag public snapshot"
ref="refs/tags/$tag"
resume=0
if git show-ref --verify --quiet "$ref"; then
  [ "$(git rev-parse "$ref^{commit}")" = "$parent" ] &&
    [ "$(git rev-parse 'HEAD^{tree}')" = "$snapshot" ] &&
    [ "$(git log -1 --format=%B)" = "$message" ] &&
    [ "$(git cat-file -t "$ref")" = tag ] || die "标签 $tag 已存在且不是本次快照，拒绝覆盖"
  resume=1
  echo "快照和标签已推送，继续构建"
else
  [ "$state" = new ] || die "草稿 $tag 没有对应的公开标签，无法确认快照，拒绝续发"
  git -c commit.gpgSign=false commit --quiet -m "$message"
  git -c tag.gpgSign=false tag -a "$tag" -m "Gatehelm $tag"
  [ "$(git log -1 --format=%P)" = "$parent" ] || die "快照必须直接接在公开仓库的最新提交上"
fi
commit="$(git rev-parse HEAD)"
label="$(git rev-parse "$ref")"
check_snapshot
notes_file="docs/releases/$tag.md"
notes_source="环境变量 GATEHELM_NOTES"
if [ -z "${GATEHELM_NOTES+x}" ] && [ -f "$notes_file" ]; then
  GATEHELM_NOTES="$(cat "$notes_file")"
  export GATEHELM_NOTES
  notes_source="发布提交中的 $notes_file"
fi
[ -n "${GATEHELM_NOTES:-}" ] || notes_source="release.sh 自动生成"
echo "更新说明来源：$notes_source"
bash scripts/release.sh "$tag"
out="$PWD/dist-release/$tag"
[ -z "$(git status --porcelain)" ] || die "构建改动了快照"
[ "$(git rev-parse HEAD)" = "$commit" ] && [ "$(git rev-parse "$ref")" = "$label" ] &&
  [ "$(git rev-parse 'HEAD^{tree}')" = "$snapshot" ] || die "快照提交或标签发生变化"
release_state > "$work/state"
[ "$(cat "$work/state")" = "$state" ] || die "构建期间 Release 状态发生变化，请重新核对后重跑"
check_snapshot
assets=("$out"/*.dmg "$out"/*.app.tar.gz "$out/SHA256SUMS.txt" "$out/latest.json")
[ "${#assets[@]}" = 4 ] || die "构建产物数量不符"
for asset in "${assets[@]}"; do [ -s "$asset" ] || die "构建产物缺失：$asset"; done

if [ "$mode" = --dry-run ]; then
  if [ "$state" = draft ]; then
    check_assets draft "${assets[@]}"
    while IFS= read -r change; do echo "续发时将$change"; done < "$work/pending"
  fi
  mkdir -p "$output"
  if [ "$output" = "$root/dist-release" ] && [ ! -e "$output/.gitignore" ]; then echo '*' > "$output/.gitignore"; fi
  dest="$(mktemp -d "$output/$tag.XXXXXX")"
  mv "$out"/* "$dest/"
  echo "预演通过，没有写远端。产物：$dest"
  exit 0
fi

if [ "$resume" = 0 ]; then push_snapshot; fi
publish_release
echo "已发布 ${tag}，请运行 bash scripts/publish.sh $tag --verify 核对线上产物"
