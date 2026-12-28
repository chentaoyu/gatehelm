#!/usr/bin/env bash
# Gatehelm 一键安装（macOS）：
#   curl -fsSL https://chentaoyu.github.io/gatehelm/install.sh | bash
# 指定版本：  curl -fsSL …/install.sh | GATEHELM_VERSION=v1.0.0 bash
# 只看会做什么：curl -fsSL …/install.sh | bash -s -- --dry-run
# 可选环境变量：GATEHELM_APP_DIR（默认 /Applications）、GATEHELM_BASE_URL（下载源，默认 GitHub Releases）
#   GATEHELM_STALL_SECONDS（下载速度持续低于 1 KB/s 时断开重试的秒数，默认 30，须为正整数）

# 全部写在函数里、最后一行才调用：下载中断时不会执行半截脚本
set -euo pipefail

SITE="https://chentaoyu.github.io/gatehelm/"

die() { echo "错误：$1" >&2; exit "${2:-1}"; }
step() { echo "==> $*"; }

fetch() { # 地址 保存位置 单次超时秒数（默认 60）
  local url="$1" dest="$2" limit="${3:-60}" hint="" proxy
  local no_proxy="${no_proxy:-${NO_PROXY:-}}"
  [ "${no_proxy}" = '*' ] || no_proxy="${no_proxy:+${no_proxy},}localhost,127.0.0.1,::1"
  export no_proxy
  # curl 只认小写 http_proxy。与 Python 一样，CGI 环境下不采用 HTTP_PROXY。
  if [ -z "${REQUEST_METHOD+x}" ] && [ -z "${http_proxy+x}" ] && [ -n "${HTTP_PROXY:-}" ]; then
    local -x http_proxy="${HTTP_PROXY}"
  fi
  set --
  if [ "${phase}" = prepare ]; then
    hint="网络较慢时，可以改用官网的安装命令升级。"
    # 只传保存的地址。环境代理由 curl 自行读取，防止凭据出现在进程参数里。
    proxy="$("${GATEHELM_UPDATE_RUNNER}" download-proxy "${url}")" || die "无法检查更新代理" 75
    [ -z "${proxy}" ] || set -- --proxy "${proxy}"
  fi
  # curl 的错误原文可能包含代理凭据，只报告退出码。
  curl -fsL --connect-timeout 15 --max-time "${limit}" \
    --speed-limit 1024 --speed-time "${stall_seconds}" \
    --retry 2 --retry-connrefused --retry-max-time "${limit}" "$@" -o "${dest}" "${url}" ||
    die "下载失败（curl 退出码 $?），请检查网络或代理后重新运行。${hint}
下载地址：${url}
如果还没有发布任何版本，请到 ${SITE} 查看。" 75
}

field() { # 键 JSON文件。plutil 是系统自带的，不要求装 python 或 jq
  plutil -extract "$1" raw -o - "$2" 2>/dev/null || die "版本信息缺少 $1"
}

check_system() {
  [ "$(uname -s)" = Darwin ] || die "目前只支持 macOS 13 及以上。Windows 和 Linux 暂不支持。"
  major="$(sw_vers -productVersion | cut -d. -f1)"
  [ "${major}" -ge 13 ] || die "需要 macOS 13 及以上，当前是 $(sw_vers -productVersion)"
  HOST_ARCH=x86_64
  [ "$(sysctl -n hw.optional.arm64 2>/dev/null || true)" != 1 ] || HOST_ARCH=aarch64
}

main() {
  dry=0
  launch=1
  for arg in "$@"; do
    case "${arg}" in
      --dry-run) dry=1 ;;
      --no-launch) launch=0 ;;
      *) die "不认识的参数：${arg}（可用 --dry-run、--no-launch）" ;;
    esac
  done

  repo="${GATEHELM_REPO:-chentaoyu/gatehelm}"
  base="${GATEHELM_BASE_URL:-https://github.com/${repo}/releases}"
  stall_seconds="${GATEHELM_STALL_SECONDS-30}"
  [[ "${stall_seconds}" =~ ^[1-9][0-9]*$ ]] || die "GATEHELM_STALL_SECONDS 必须是正整数（秒）"
  want="${GATEHELM_VERSION:-}"
  app_dir="${GATEHELM_APP_DIR:-/Applications}"
  app="${app_dir}/Gatehelm.app"
  port="${AP_PORT:-7430}"
  if [ -n "${want}" ]; then
    printf '%s' "${want}" | grep -Eq '^v[0-9]+\.[0-9]+\.[0-9]+$' || die "GATEHELM_VERSION 应为 vX.Y.Z，收到 ${want}"
    meta="${base}/download/${want}/latest.json"
  else
    meta="${base}/latest/download/latest.json"
  fi

  check_system
  if [ "${dry}" = 1 ]; then
    cat <<PLAN
预演模式，不联网、不改任何文件。将会：
  1. 读取版本信息 ${meta}
  2. 下载 .app.tar.gz 并用 SHA256SUMS.txt 校验
  3. 安装到 ${app}，执行 xattr -cr 清除 Gatekeeper 隔离属性
  4. 查找或安装 uv，初始化 ~/Library/Application Support/Gatehelm/.venv，安装 ~/.local/bin/ap 与 gatehelm
  5. 启动服务和 App，在 App 窗口里按三步指引开始使用
本机：macOS $(sw_vers -productVersion)，${HOST_ARCH}
PLAN
    return 0
  fi

  # 随包更新分两次调用，临时目录和旧版由独立更新进程保管到验版结束。
  phase="${GATEHELM_UPDATE_PHASE:-}"
  if [ -n "${phase}" ]; then
    [ "${launch}" = 0 ] && { [ "${phase}" = prepare ] || [ "${phase}" = apply ]; } || die "更新阶段不正确"
    tmp="${GATEHELM_UPDATE_DIR:?}"
  else
    tmp="$(mktemp -d "${TMPDIR:-/tmp}/gatehelm.XXXXXX")"
    trap 'rm -rf "${tmp}"' EXIT
  fi

  if [ "${phase}" != apply ]; then
    prepare_app
    [ "${phase}" != prepare ] || return 0
  fi
  install_app
}

prepare_app() {
  step "读取版本信息"
  fetch "${meta}" "${tmp}/latest.json"
  tag="$(field tag "${tmp}/latest.json")"
  arch="$(field arch "${tmp}/latest.json")"
  printf '%s' "${tag}" | grep -Eq '^v[0-9]+\.[0-9]+\.[0-9]+$' || die "版本信息里的 tag 不正确"
  [ -z "${want}" ] || [ "${tag}" = "${want}" ] || die "版本信息是 ${tag}，不是指定的 ${want}"
  # Apple 芯片可以用 Rosetta 运行 x86_64，反过来不行
  [ "${arch}" != aarch64 ] || [ "${HOST_ARCH}" = aarch64 ] || die "${tag} 只提供 Apple 芯片版本，这台 Mac 是 Intel 芯片"
  name="$(field assets.tarball "${tmp}/latest.json")"
  name="${name##*/}"
  printf '%s' "${name}" | grep -Eq '^Gatehelm_[0-9A-Za-z._-]+\.app\.tar\.gz$' || die "版本信息里的文件名不正确"

  step "下载 Gatehelm ${tag}"
  local package_timeout=3600
  # 随包更新限时 1200 秒。最后一次重试可能用满单次时限，下载预算为 2 × (60 + 360 + 60) 秒。
  [ -z "${phase}" ] || package_timeout=360
  fetch "${base}/download/${tag}/${name}" "${tmp}/${name}" "${package_timeout}"
  fetch "${base}/download/${tag}/SHA256SUMS.txt" "${tmp}/SHA256SUMS.txt"
  expected="$(awk -v n="${name}" '$2 == n || $2 == "*" n {print $1}' "${tmp}/SHA256SUMS.txt")"
  [ -n "${expected}" ] || die "SHA256SUMS.txt 里没有 ${name}"
  actual="$(shasum -a 256 "${tmp}/${name}" | awk '{print $1}')"
  [ "${actual}" = "${expected}" ] || die "校验和不一致，已放弃安装（应为 ${expected}，实际 ${actual}）"
  echo "    SHA-256 一致：${actual}"

  step "解包 Gatehelm ${tag}"
  mkdir -p "${tmp}/unpacked"
  tar -C "${tmp}/unpacked" -xzf "${tmp}/${name}"
  [ -x "${tmp}/unpacked/Gatehelm.app/Contents/MacOS/gatehelm" ] || die "安装包内容不完整"
}

install_app() {
  step "安装到 ${app}"
  mkdir -p "${app_dir}" 2>/dev/null || true
  [ -w "${app_dir}" ] || die "没有写入 ${app_dir} 的权限。可改装到个人目录：GATEHELM_APP_DIR=\"\$HOME/Applications\""
  [ "${launch}" = 0 ] || osascript -e 'if application id "io.github.chentaoyu.gatehelm" is running then quit app id "io.github.chentaoyu.gatehelm"' </dev/null >/dev/null 2>&1 || true
  # 旧版本先挪开，新版本放好后才删除
  if [ "${phase}" = apply ]; then
    # 同盘原子交换，断电也不会出现没有 App 可启动的间隙。
    "${GATEHELM_UPDATE_RUNNER}" swap "${app}" "${tmp}/unpacked/Gatehelm.app"
  else
    [ ! -e "${app}" ] || mv "${app}" "${tmp}/previous.app"
    if ! mv "${tmp}/unpacked/Gatehelm.app" "${app}"; then
      [ ! -e "${tmp}/previous.app" ] || mv "${tmp}/previous.app" "${app}"
      die "安装失败，原版本未改动"
    fi
  fi
  xattr -cr "${app}"

  [ "${phase}" != apply ] || "${GATEHELM_UPDATE_RUNNER}" bootstrap
  step "初始化运行环境（首次约几分钟）"
  "${app}/Contents/MacOS/gatehelm" --bootstrap </dev/null ||
    die "初始化失败。解决上面的问题后重新运行本脚本，或直接打开 ${app} 重试。"
  if [ -z "${phase}" ]; then
    local proxy="${https_proxy:-${HTTPS_PROXY:-${http_proxy:-${HTTP_PROXY:-}}}}"
    if [ -n "${proxy}" ]; then
      if [[ "${proxy}" = *@* ]] || ! "${HOME}/.local/bin/ap" update --proxy "${proxy}" </dev/null >/dev/null 2>&1; then
        echo "提示：未能保存更新代理，安装继续。可稍后用 ap update --proxy 设置不带账号密码的 HTTP 地址。" >&2
      fi
    fi
    unset http_proxy https_proxy all_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY no_proxy NO_PROXY
  fi
  case ":${PATH}:" in
    *":${HOME}/.local/bin:"*) ;;
    *) echo "提示：~/.local/bin 不在 PATH 里，终端里还找不到 ap。执行：
    echo 'export PATH=\"\$HOME/.local/bin:\$PATH\"' >> ~/.zshrc && source ~/.zshrc" ;;
  esac

  if [ "${launch}" = 0 ]; then
    step "安装完成（未启动）：${app}"
    return 0
  fi
  step "启动 Gatehelm"
  # 从终端启动服务，会记下终端的 PATH，服务才找得到 git、docker 和各家 Agent 命令
  up=0
  "${HOME}/.local/bin/ap" up </dev/null >"${tmp}/up.log" 2>&1 || up=$?
  open "${app}"
  if [ "${up}" = 0 ]; then
    step "安装完成。请在 Gatehelm App 窗口里跟着「开始使用 Gatehelm」三步上手。"
  else
    cat "${tmp}/up.log" >&2
    die "App 已安装，但服务没有启动。端口 ${port} 可能被另一个实例占用，先在那边执行 ap down。"
  fi
}

main "$@"
