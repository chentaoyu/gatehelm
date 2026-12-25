# Gatehelm（闸舵）

本地 AI 项目管理平台。你在 Claude Code、Codex 或 Orca 里和主会话对话，Gatehelm 负责任务、派工、验证、验收和发布，你在看板上查看所有项目的进度和日志。

官网：<https://chentaoyu.github.io/gatehelm/> · 版本：`v1.0.0` · [下载](https://github.com/chentaoyu/gatehelm/releases/latest)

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

`ap` 和 `gatehelm` 是同一个命令。终端里找不到时，运行 `ap install-cli`，或在看板里点安装，会装到 `~/.local/bin`。停止服务用 `ap down`。

数据保存在 `~/Library/Application Support/Gatehelm`（Linux 为 `~/.local/share/gatehelm`）。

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

探测是只读的。接入规则默认不写入，只有你在看板里勾选客户端后才会写。写入的内容放在 `<!-- gatehelm:begin -->` 和 `<!-- gatehelm:end -->` 之间，文件里原有的内容不变，取消勾选即可移除。

## 导入项目

```sh
ap import ~/code/my-app
```

平台只读原目录，另建副本。项目配置在数据目录的 `projects/<项目>/project.yaml`，写法见[部署配置](docs/DEPLOY.md)和[示例](projects/example-k8s/project.yaml)。

## 文档

- [产品定义](docs/PRODUCT.md)：给谁用、解决什么、怎样算成功
- [系统设计](docs/DESIGN.md)：架构、流程、门禁、数据、接口、看板
- [治理升级设计与实现记录](docs/GOVERNANCE_UPGRADE.md)：多池路由、主控租约、计分板、范围规范与分级验证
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

App 会自动启动后台服务，在菜单栏显示待办数并发送系统通知。关闭窗口后继续在菜单栏运行。

运行测试：

```sh
cd server && uv run pytest    # 真实服务进程 + 临时仓库，Docker 运行时包含真实部署
AP_TEST_K8S=1 uv run pytest   # 另加 docker-desktop 集群里的临时命名空间
cd app/src-tauri && cargo test
cd web && pnpm test && pnpm e2e && pnpm live
```

看板原型（全部为示例数据，刷新后恢复初始状态）：`cd web && pnpm dev`，打开 <http://127.0.0.1:7420>。
