#!/bin/sh
# 只在构建目录生成调试版。安装正式版用 scripts/install.sh。
set -e
cd "$(dirname "$0")"
export PATH="/opt/homebrew/opt/rustup/bin:$PATH"
unset GATEHELM_DIST
pnpm install --frozen-lockfile
pnpm build
app="${CARGO_TARGET_DIR:-$PWD/src-tauri/target}/release/bundle/macos/Gatehelm 测试版.app"
test -d "$app"
printf '调试版已生成，请从构建目录打开：%s\n' "$app"
