#!/bin/sh
# 开发模式：用当前仓库的代码构建并安装到本机“应用程序”。需要 Rust：brew install rustup && rustup default stable
# 面向使用者的安装用 scripts/install.sh
set -e
cd "$(dirname "$0")"
export PATH="/opt/homebrew/opt/rustup/bin:$PATH"
pnpm install --frozen-lockfile
pnpm build
APP="Gatehelm.app"
osascript -e 'quit app id "io.github.chentaoyu.gatehelm"' >/dev/null 2>&1 || true
rm -rf "/Applications/$APP"
cp -R "src-tauri/target/release/bundle/macos/$APP" /Applications/
echo "已安装：/Applications/$APP"
