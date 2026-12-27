# 技术栈

更新：2026-12-24 · 原则：只用成熟的开源第三方框架，同一能力只选一个主库，业务层只写适配。

星数、许可与推送日期来自 GitHub，版本来自 npm 或 PyPI，均于当日查询。

## 前端

| 能力 | 选择 | 版本 | 许可 | 依据 |
| --- | --- | --- | --- | --- |
| 界面框架 | React | 19.3.1 | MIT | 25.2 万星 |
| 语言与构建 | TypeScript、Vite | 7.1.2、8.4.6 | Apache-2.0、MIT | Vite 8.5 万星 |
| 组件库 | **Ant Design** | 6.7.4 | MIT | 10.1 万星。自带表格、时间线、步骤条、中文语言包和深浅主题，适合管理后台 |
| 路由 | TanStack Router | 1.172.1 | MIT | 1.5 万星，类型安全 |
| 测试 | Vitest、Playwright | 5.1.2、1.65.1 | MIT、Apache-2.0 | Vitest 跑单元测试。看板界面测试只用 Playwright 的 WebKit，日常使用默认窗口，发布前加测最小窗口 |

## 后端

| 能力 | 选择 | 版本 | 许可 | 依据 |
| --- | --- | --- | --- | --- |
| 语言 | Python | 3.12 | PSF | 便于移植现有派工与评分代码 |
| HTTP 服务 | **FastAPI**、Uvicorn | 0.168.4、0.58.0 | MIT、BSD-3-Clause | FastAPI 10.6 万星，自动生成接口文档 |
| 数据校验 | Pydantic | 2.14.4 | MIT | 3.0 万星 |
| 数据库 | **SQLite**（WAL） | 随 Python | 公有领域 | 单机单用户，无需另起服务 |
| 数据访问与迁移 | SQLAlchemy、Alembic | 2.1.10、1.20.1 | MIT | 日后改用 PostgreSQL 时可保留大部分代码 |
| Agent 接口 | **MCP 官方 Python SDK** | 2.4.1 | MIT | 2.5 万星 |
| 状态机 | python-statemachine | 阶段 1 锁定 | MIT | 当日仍有提交，1,348 星，是本表中社区最小的核心依赖 |
| 流水线 | **DBOS Transact** | 3.9.0 | MIT | 1,777 星，持续维护。以库的形式运行，不需另起服务。2026-12-24 实测：SQLite 上进程中途退出后，已完成的步骤不重跑；同一编号再次触发返回原结果 |
| 定时检查 | APScheduler | 3.11.4 | MIT | 心跳超时、租约到期 |
| 实时推送 | sse-starlette | 4.0.1 | 阶段 1 核对 | 向看板推送事件 |
| 执行器插件 | pluggy | 1.7.0 | MIT | pytest 使用的插件机制 |
| 命令行 | Typer | 0.29.5 | MIT | 2.1 万星 |
| 日志 | structlog | 26.1.0 | MIT 或 Apache-2.0 | 结构化日志 |
| 密钥 | keyring | 25.7.0 | MIT | 使用系统钥匙串 |
| 桌面外壳 | **Tauri** | 2.13.1 | Apache-2.0 或 MIT | 11.4 万星。只支持 macOS 桌面 App，使用系统 WebKit 加载本机看板。需要 Rust（1.100.1 已验证） |
| 测试与检查 | pytest、Ruff | 9.2.0、0.17.8 | MIT | |

工具链使用 uv 与 pnpm，依赖由锁文件固定。后端依赖已一起安装并通过测试。未用到的库先不安装：python-statemachine、APScheduler、pluggy、structlog、keyring 和 MCP SDK。

## 没有选择的方案

| 方案 | 原因 |
| --- | --- |
| shadcn/ui | 同样成熟（13.1 万星），但组件源码要复制进仓库自行维护，表格等需另行组合 |
| transitions | 6,611 星，比所选状态机库更流行，但最近一次推送在 2025-09-11。所选库不满足要求时回退到它 |
| Temporal | 需要另起服务，单机用不上 |
| Prefect | 更流行（2.4 万星），但直接依赖 56 个，自带另一套界面和状态，会与本平台重叠 |
| huey | 6,086 星，无依赖，支持 SQLite。它是任务队列，步骤续跑需要自己写。作为 DBOS 的备选 |
| Woodpecker、act、Dagger | 面向代码托管平台或容器，本机项目需要直接调用本机的浏览器和工具 |
| PostgreSQL、Redis | 单机单用户没有必要增加常驻服务 |
| Electron | 自带整个浏览器，安装包和内存占用更大。桌面外壳选 Tauri |
| SVAR Kanban、react-trello | 前者仅 21 星；后者自 2022 年起没有新版本 |
| Frappe Gantt 等甘特图 | 成熟（6,178 星），但任务常在几分钟内完成，且没有可靠估时，甘特图会显示虚假的精确度。里程碑改用 Ant Design 时间线 |

## 必须自己写的部分

没有现成库能直接提供的业务规则：门禁条件、证据来源区分、跨模型审查约束、额度调度，以及各 Agent 工具的适配代码。

## 更换条件

- SQLite 出现持续写锁等待，或需要多台机器：迁移到 PostgreSQL。
- 任何核心依赖停止维护、许可变化或存在未修复的高危漏洞：启用备选。
