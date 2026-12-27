# Gatehelm（闸舵）

本地 AI 项目管理平台。你在 Claude Code、Codex 或 Orca 里和主会话对话，Gatehelm 负责任务、派工、验证、验收和发布，主会话自主推进，在对话里汇报。看板只读，可以查看进度、证据和日志。

官网：<https://chentaoyu.github.io/gatehelm/> · 版本：`v1.3.0` · [下载](https://github.com/chentaoyu/gatehelm/releases/latest)

## 安装

在终端运行：

```sh
curl -fsSL https://chentaoyu.github.io/gatehelm/install.sh | bash
```

macOS 也可以在 [Releases](https://github.com/chentaoyu/gatehelm/releases/latest) 下载 `.dmg`，把 Gatehelm 拖进“应用程序”。

安装后：

```sh
ap up        # 启动后台，看板在 http://127.0.0.1:7430
ap clients   # 查看本机有哪些 Agent 客户端
ap doctor    # 自检：服务、信任、租约、Worker、额度池
ap next      # 现在该做什么
```

`ap` 和 `gatehelm` 是同一个命令。终端里找不到时，从源码目录运行 `server/.venv/bin/ap install-cli`，会装到 `~/.local/bin`。停止服务用 `ap down`。

数据保存在 `~/Library/Application Support/Gatehelm`（Linux 为 `~/.local/share/gatehelm`）。

## 更新 macOS 安装版

在会话里说更新，主会话运行 `ap update`。请先启动服务，等各项目的流水线、Worker、部署和其他主会话结束。下载时可以继续查看看板，替换时服务会短暂断开。看板的“版本与更新”显示进度和上次结果。

- `ap update --check` 只检查新版。没有新版时不用处理。
- `ap update --status` 查看进度、失败原因和恢复结果。更新意外中断后，重新打开 App 或运行 `ap up` 会尝试恢复旧版。
- 更新失败时自动还原旧版。数据库结构升级后退回使用升级前副本，新版启动后的写入会丢弃。自动恢复失败时请按状态里的路径和步骤处理。

更新使用随包脚本和 SHA-256 校验。安装包目前只有 ad-hoc 签名，校验能发现下载损坏，不能证明发布者身份。源码运行不支持此命令。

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

在源码仓库里运行时，数据保存在仓库目录下的 `data/`、`repos/` 和 `projects/`。可以用环境变量改位置：

| 变量 | 作用 |
| --- | --- |
| `AP_HOME` | 数据目录 |
| `AP_WEB` | 看板静态文件目录 |
| `AP_TOOLKITS` | 测试工具包目录 |
| `AP_PORT` | 端口，默认 `7430` |

构建桌面 App：

```sh
brew install rustup && rustup default stable   # 只需一次
sh app/install.sh                              # 构建并安装到“应用程序”
```

App 会自动启动后台服务，在菜单栏显示关注事项数并发送系统通知。关闭窗口后继续在菜单栏运行。

运行测试：

```sh
cd server && uv run pytest    # 真实服务进程 + 临时仓库，Docker 运行时包含真实部署
AP_TEST_K8S=1 uv run pytest   # 另加 docker-desktop 集群里的临时命名空间
cd app/src-tauri && cargo test
cd web && pnpm test && pnpm e2e && pnpm live
```

看板原型（全部为示例数据，刷新后恢复初始状态）：`cd web && pnpm dev`，打开 <http://127.0.0.1:7420>。
