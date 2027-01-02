# Gatehelm（闸舵）

Gatehelm 是本地 AI 项目管理平台，只支持 macOS 桌面 App。你在 Claude Code、Codex 或 Orca 里和主会话对话，Gatehelm 负责任务、派工、验证、验收和发布，主会话自主推进，在对话里汇报。看板只读，可以查看进度、证据和日志。

官网：<https://chentaoyu.github.io/gatehelm/> · 版本：`v1.5.11` · [下载](https://github.com/chentaoyu/gatehelm/releases/latest)

## 安装

在终端运行：

```sh
curl -fsSL https://chentaoyu.github.io/gatehelm/install.sh | bash
```

也可以在 [Releases](https://github.com/chentaoyu/gatehelm/releases/latest) 下载 `.dmg`，把 Gatehelm 拖进“应用程序”。

打开 Gatehelm 后，App 自动启动本机服务并在窗口中加载看板。窗口默认 1360×880，最小 768×560。也可以在终端管理服务。

```sh
ap up        # 启动后台服务
ap clients   # 查看本机有哪些 Agent 客户端
ap doctor    # 自检：服务、信任、租约、Worker、额度池
ap next      # 现在该做什么
```

本机常驻安装版，全局命令 `ap` 和 `gatehelm` 都指向安装版。终端里找不到时，检查 `~/.local/bin` 是否在 `PATH` 里，必要时重装安装版。停止服务用 `ap down`。

数据保存在 `~/Library/Application Support/Gatehelm`。

## 三步上手

在 Claude Code、Codex 等 AI 对话里提需求，AI 会通过 Gatehelm 推进。这里只用来看进度。

### 1. 检查环境

打开 Gatehelm，在首页检查环境。自动派工需要 [Orca](https://www.onorca.dev)，独立审查需要在 Claude Code、Codex、Antigravity 中安装至少两家。安装后请登录各客户端，再点“重新检测”。缺少 Orca 或第二家模型时，可以先做下面两步。

### 2. 连接 AI 并导入项目

在你的项目目录里打开 AI 客户端，把这段话发给它。

```text
本机已安装 Gatehelm（闸舵），命令是 ap，找不到时用 ~/.local/bin/ap。请按顺序做：
1. 运行 ap clients 找到你自己的编号，用 ap clients --enable 编号 写入接入规则，再读一遍写入的规则。
2. 用 ap import . 导入当前项目。
3. 核对项目配置并确认信任。
4. 运行 ap next，然后告诉我项目情况和下一步。
```

### 3. 说出第一个需求

在同一个对话里发送，把【】里的内容换成你想做的事。

```text
用 Gatehelm 推进这个需求：【写下你想做的事】。先复述目标和不做什么，再立项推进，完成后在对话里向我汇报。
```

立项后这里会换成项目进度。想暂停时，对 AI 说“停”。

## 更新 macOS 安装版

安装版 App 启动约 1 分钟后检查新版，通常每 10 分钟检查一次。自动查询最多等 30 秒。查询失败后约 1 分钟重试，连续失败时依次等 2、4、8、10 分钟，最多等 10 分钟。查询成功后恢复正常间隔。

各项目都没有运行中的流水线、集成、部署或正在处理的命令时，App 会自动更新。Worker 和其他主会话不用退出。下载时可以继续工作，停服替换时普通 `ap` 命令会等待，最多约 15 分钟。更新成功后 App 自动重启，原来隐藏的窗口仍然隐藏。

看板的“版本与更新”显示进度和上次结果。源码合入后，须发布安装包，等本机 App 更新并重启到新版，才算在本机上线。

- 需要手动更新时，主会话仍可运行 `ap update`。服务须已启动，除上述工作外，还要等 Worker 和其他主会话结束。

- `ap update --check` 只检查新版。没有新版时不用处理。
- `ap update --status` 查看进度、失败原因和恢复结果。`lastCheck` 显示上次自动检查的时间、结果和原因。更新意外中断后，重新打开 App 或运行 `ap up` 会尝试恢复旧版。
- 停服前遇到断网、下载超时、更新进程中断或磁盘空间不足时，App 不弹通知，下次自动检查会重新尝试。查询新版时断网只记作查询失败。
- 如果安装包有问题（如校验和不一致、内容不完整或芯片不支持），或停服后更新失败，App 会提醒一次，等有更高版本再自动更新。仍可运行 `ap update` 手动重试。
- 更新失败时自动恢复旧版。数据库结构升级后退回使用升级前副本，新版启动后的写入会丢弃。自动恢复失败时请按状态里的路径和步骤处理。

更新使用随包脚本和 SHA-256 校验。安装包目前只有 ad-hoc 签名，校验能发现下载损坏，不能证明发布者身份。源码运行不支持此命令。

### 为更新设置代理

如果终端能通过代理访问 GitHub，从访达打开的 App 却查不到新版，可以给更新单独设置代理。把示例端口换成代理软件的 HTTP 端口。设置和清除都不需要先启动服务。

```sh
ap update --proxy http://127.0.0.1:7890
ap update --status       # proxy 显示已保存的地址
ap update --proxy ''     # 清除后不再显示 proxy
```

只接受不带账号、密码或路径的 `http://主机:端口`。从终端运行安装脚本时，如果已设置 `https_proxy` 或 `http_proxy`（含大写），安装后会自动保存。没有设置时保留原值。

App 自动更新、手动更新和看板查询新版都能使用保存的地址。保存的代理端口连不上时，本次更新会改为直连。保存的代理只用于查询和下载，不传给平台服务、Worker 或流水线。

从终端运行时，按目标网址的协议优先使用 `https_proxy` 或 `http_proxy`（含大写），其次是 `all_proxy`，最后才用保存的地址。`no_proxy` 仍然生效。同时设置 `https_proxy=http://…` 和 `all_proxy=socks5://…` 时，`ap update` 查询 GitHub 不再因 SOCKS 代理报错。如果选中的是 SOCKS 代理，查询会失败并提示改用 HTTP 代理。

## 支持的 Agent 客户端

| 级别 | 客户端 | 能做什么 | 接入规则写入位置 |
| --- | --- | --- | --- |
| Tier 1 | Orca | 启动和唤醒 Worker，自动派工需要它 | 不需要 |
| Tier 1 | Claude Code | 主会话、受管 Worker | `~/.claude/CLAUDE.md` |
| Tier 1 | Codex | 主会话、受管 Worker | `~/.codex/AGENTS.md` |
| Tier 1 | Antigravity | 主会话、受管 Worker | `~/.gemini/AGENTS.md` |
| Tier 2 | OpenCode | 主会话，模型经 Orca 动态发现 | `~/.config/opencode/AGENTS.md` |
| Tier 2 | DeepSeek Harness | 模型经 Orca 动态发现 | 不写入 |
| Tier 3 | Gemini CLI | 在终端里做主会话 | `~/.gemini/GEMINI.md` |
| Tier 3 | Cursor、Windsurf、Aider | 在终端里使用 `ap` | 不写入，在客户端设置里手动添加 |

探测是只读的。接入规则默认不写入，主会话用 `ap clients --enable claude` 为指定客户端写入，修改前备份原文件。写入的内容放在 `<!-- gatehelm:begin -->` 和 `<!-- gatehelm:end -->` 之间，文件里原有的内容不变，用 `ap clients --disable claude` 移除。

## 导入项目

```sh
ap import ~/code/my-app
```

导入时只读原目录，另建副本。主会话核对配置后用 `ap trust my-app --reason "已核对构建和测试命令"` 确认信任。项目配置在数据目录的 `projects/<项目>/project.yaml`，写法见[部署配置](docs/DEPLOY.md)和[示例](projects/example-k8s/project.yaml)。

## 交付汇报

主会话按主题拆单，派独立 Worker 实现和审查，通过正式测试后逐条验收，再集成、合入和发布。用户说“停”时用 `ap pause my-app`，继续时再执行一次。迁移默认不备份，只有会删除或改写数据且无法退回的迁移才先问用户是否备份。

每次交付后运行 `ap report my-app`，在对话里汇报上线、关闭、失败、退回、决定和理由、风险、下一步及流程数据。首次看最近 24 小时，之后从上次汇报接续。加 `--json` 获取完整数据。回看用 `ap report my-app --since CP-1 --json`，也可把编号替换为 ISO 时间，不改变下次汇报的起点。命令不向外发送消息。

## 文档

- [产品定义](docs/PRODUCT.md)：给谁用、解决什么、怎样算成功
- [系统设计](docs/DESIGN.md)：架构、流程、门禁、数据、接口、看板
- [调度与治理](docs/GOVERNANCE_UPGRADE.md)：多池路由、主控租约、计分板、范围规范与分级验证
- [部署配置](docs/DEPLOY.md)：把项目部署到本机 Docker、K8s 或使用自己的命令
- [技术栈](docs/TECH_STACK.md)：选型、依据和备选
- [Agent 使用规则](AGENTS.md)

## 本地开发

需要 Python 3.12、[uv](https://docs.astral.sh/uv/)、Node.js 和 pnpm。

```sh
git clone https://github.com/chentaoyu/gatehelm.git && cd gatehelm
cd server && uv sync && cd ../web && pnpm install && pnpm build && cd ..
server/.venv/bin/ap up
```

源码只用于调试。`server/.venv/bin/ap` 默认连接调试实例（端口 `7431`），不能用来管理真实项目。调试数据存放在仓库的 `.debug/` 下（`data/`、`repos/`、`projects/`），不会迁移旧数据。源码不会自动安装全局命令，需要调试命令时可用 `install-cli --bin-dir` 指定独立目录。

| 变量 | 作用 |
| --- | --- |
| `AP_HOME` | 数据目录。仅指定此项时沿用端口 `7430`，与安装版并行时请同时指定独立端口 |
| `AP_WEB` | 看板静态文件目录 |
| `AP_TOOLKITS` | 测试工具包目录 |
| `AP_PORT` | 服务端口，安装版默认 `7430`，源码调试默认 `7431` |

构建桌面 App：

```sh
brew install rustup && rustup default stable   # 只需一次
sh app/install.sh                              # 构建并打印调试版路径
open "app/src-tauri/target/release/bundle/macos/Gatehelm 测试版.app"
```

Gatehelm 测试版 连接调试实例，不写入“应用程序”，可与安装版同时运行。调试结束后从菜单栏退出，再用 `server/.venv/bin/ap down` 停止调试服务。

运行测试：

```sh
(cd server && uv run pytest)    # 真实服务进程 + 临时仓库，Docker 运行时包含真实部署
(cd server && AP_TEST_K8S=1 uv run pytest)   # 另加 docker-desktop 集群里的临时命名空间
cargo test --manifest-path app/src-tauri/Cargo.toml
pnpm --dir web run verify
pnpm --dir web run e2e:critical    # WebKit，默认窗口
pnpm --dir web run e2e:full        # 发布前，默认和最小窗口
```
