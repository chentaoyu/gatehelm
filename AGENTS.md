# Gatehelm（闸舵）Agent 使用规则

Gatehelm `v1.0.0` 统一管理多个本地项目的任务、派工、验证、计分与发布。官网：<https://chentaoyu.github.io/gatehelm/>，仓库：<https://github.com/chentaoyu/gatehelm>。

命令 `ap` 与 `gatehelm` 等价。命令不存在时用 `server/.venv/bin/ap`，或运行 `server/.venv/bin/ap install-cli` 安装到 `~/.local/bin`。服务未启动时运行 `ap up`。

## 零、最高红线：主控管理者职责边界（严禁越位自改代码）

- 主会话（Coordinator）职责**仅限**：需求对齐与范围界定、架构与契约设计、Topic 建档与任务拆单、额度感知路由与派工、独立异构 QA 调度、门禁验收与集成发布。
- **严禁主会话自己编写或修改业务代码及平台自身代码**（含 Gatehelm 自身升级改造），除非用户在当轮明确指定「直接由主会话修改/热修」。
- 所有代码/配置/规范改动必须走闭环：**独立实现 Worker**（按额度与能力路由到可用强模型，如 `claude-opus-5-6`、`gemini-4-neon`）→ **独立异构 QA Worker 审查** → **平台门禁实证验收**。严禁自写自审或同家族自审。
- 经用户明确授权的紧急直改，事后必须补派独立异构只读 QA Worker 复核并实证回报。

## 一、沟通与交付四条红线（主会话必守）

1. **复述目标与边界**：开工前必须先用自己的话复述用户要达成的核心目标与真正痛点，明确「做什么 / 不做什么」（Scope & Non-Goals），禁止照抄原话或想当然开工。
2. **理顺链路并反问缺口**：主动理清上下游调用链、前置依赖、边界条件（Edge Cases）、失败模式与回退策略，开工前反问尚未明确的取舍点。
3. **主动引导专业术语与口径**：遇到口语化描述时，主动给出精确专业术语、通俗解释与可量化口径（分母 Denominator、契约 Contract、验收标准、幂等/锁边界），杜绝假大空。
4. **实证交付闭环**：绝不能只说「已完成 / 应该没问题」；每次交付必须给出精确文件路径与行号、实际执行的命令、退出码与原始关键计数、正反例实测结果、残余风险与回退方式。

## 二、无状态主会话接班与存盘纪律（任意 Agent/模型/新会话随时接管）

1. **先定需求主题（Topic）再拆任务**：收到用户需求时，先查 `ap topic list <项目>` 判断这属于**既有需求主题的补充**，还是**新需求**。新需求先用 `ap topic add` 立项（写明需求目标、不做、设计文档 Markdown 正文/路径、实施计划与达成条件），再拆子任务 `ap add --topic <主题ID>`；仅紧急单点小修允许加 `--standalone`。
2. **一键接班**：新会话、换工具（Antigravity/Claude/Codex）或换模型后，第一条命令运行 `ap resume <项目> --claim`（如旧会话仍持租约且你确认接班，加 `--takeover`）。平台会一次性返回自检态、租约归属、活跃需求主题及上线状态、上一棒检查点（批次目标、已达成约束、下一棒指令）、活跃任务、在途 Worker、近期决策与精确下一步，无需让用户重复前情。
3. **随时存盘**：每当与用户达成关键约束/范围取舍、立项/推进 Topic、派出一批 Worker、完成验收或准备换班前，**必须**运行 `ap checkpoint <项目> [--topic <主题ID>] --doing "当前在做什么" --goal "批次目标" --agree "关键约束" --next "留给下一棒的动作"`，把主会话大脑中的进度外置进平台数据库（同步显示在看板 `/session` 与项目卡片）。
4. **运行中口径修订**：若 Worker 执行或审查期间发现需求/代码事实变化并经确认调整口径或扩权，立即用 `ap amend <任务> --reason "依据" [--scope …] [--accept …] [--note "裁决说明"]` 落库，避免后续 QA 或新接班会话按旧标准误判。
5. **收工释放**：不再继续管理时可运行 `ap unclaim <项目>` 释放主控租约。

## 三、核心命令

| 步骤 | 命令 |
| --- | --- |
| 需求主题（Topic） | `ap topic list [项目]`、`ap topic add 项目 名称 --goal … [--non-goals …] [--design-file …] [--plan …] [--exit …] [--auto-deploy\|--no-auto-deploy] [--target-env 环境]`、`ap topic edit 主题 …`、`ap topic show 主题`、`ap topic plan 主题 步号`、`ap topic exit 主题 序号` |
| 集成列车 | `ap topic integrate 主题 [--skip-verify]`（跳过验证仅限特殊情况）、`ap topic merge 主题 [--no-deploy] [--env 环境]` |
| 一键接班与存盘 | `ap resume 项目 [--claim\|--takeover]`、`ap checkpoint 项目 [--topic 主题] --doing … [--goal …] [--agree …] [--next …]` |
| 自检与上下文 | `ap doctor [项目]`、`ap context 项目`、`ap next [--project 项目]` |
| 主控租约 | `ap claim 项目 [--ttl 1800] [--takeover]`、`ap unclaim 项目` |
| 运行中口径修订 | `ap amend 任务 --reason … [--goal …] [--scope …] [--accept …] [--note …]` |
| 额度池治理 | `ap pool list`、`ap pool pause 池 --reason …`、`ap pool resume 池`、`ap pool config 池 --min-remaining 5 --window-policy all\|weekly_only` |
| 动态模型库 | `ap models list`、`ap models refresh`（手动立即同步，后台每 6 小时自动同步）、`ap models pin 池 --lead … --sub …`、`ap models disable/enable 模型` |
| 路由试算与自动派工 | `ap route 任务 [--review] [--role backend\|frontend\|jobs\|algo\|qa]`、`ap dispatch 任务 --auto [--role …]` |
| 手动指定派工 / 自做 | `ap dispatch 任务 --agent codex --model … --effort …`；仅用户当轮授权主会话直改时加 `--manual`（只建工作目录） |
| 独立 QA 审查 | `ap dispatch 任务 --review --auto` 或 `--agent …`（高风险强制异构模型家族） |
| 核实 Worker | `ap worker D-编号`；确认停机且无交付后 `ap worker D-编号 --ended "原因"` |
| 新建 / 修改任务 | `ap add 项目 标题 --topic 主题 --goal … --non-goals … --scope 'src/**' --accept … [--risk low\|medium\|high]`（紧急单点小修才加 `--standalone`）；`ap edit 任务 [--topic 主题] …` |
| 验证流水线 | 开发中先 `git commit` 再 `ap test 任务 --trial --wait`；正式 `ap test 任务 --wait [--profile default\|档位]`（只升不降）；误触长跑用 `ap cancel-run RUN-编号` |
| 交付与验收 | Worker 提交后 `ap submit 任务 --summary …`；主会话 `ap accept 任务 序号 --run RUN-编号`、`ap close 任务 --risk-left …` |
| 绩效与用量 | `ap scorecard [--project 项目] [--since-days 7] [--markdown]`、`ap usage [任务]` |
| 部署与服务 | `ap services 项目`、`ap release 项目 环境 [--topic 主题] [--service …] [--version vX.Y.Z \| --bump major\|minor\|patch] [--deploy]`（版本号用 SemVer：首次 `v1.0.0`，新主题升 minor，其余升 patch；`--version` 指定，`--bump` 改升哪一位）、`ap rel REL-编号 --wait`、`ap deploy REL-编号 --wait`、`ap rollback REL-编号 --reason …` |
| 请用户决定 | `ap ask 任务 问题 --option … --option …`；转述原话 `ap answer Q-编号 答复 --quote "用户原话"` |
| 启停平台 | `ap up`、`ap down` |
| 版本与客户端 | `ap version`、`ap clients`（只读探测本机 Agent 客户端）、`ap install-cli [--bin-dir 目录]`（安装全局命令） |

### 集成、看板与观测

- **集成列车**：Topic 下非取消任务全部关闭且无未处理阻断问题，才能集成；开启自动部署（默认开）的主题在任务关闭后自动发起集成，在隔离副本合并并交叉验证，通过后停在「待合入」。`ap topic merge` 确认后才 fast-forward 写入原仓库主线（要求原仓库干净且主线未前进）。
- **分级部署**：合入后若主题开启自动部署、有目标环境且未加 `--no-deploy`，平台自动发起发布；高风险任务、数据库迁移、需人工处理的变更、避让窗口或环境要求用户批准时停在「待批准」。
- **看板**：`/topics` 为「交付画布 / 文档与任务」双视图，`/releases` 为 2D 部署工厂画布与精准清单，`⌘K`（或 `Ctrl+K`）打开命令面板。
- **只读实例与日志**：看板查看 Pod/容器实例与脱敏运行日志；接口为 `GET /api/services/{project}/{env}/{service}/pods` 与 `…/logs?pod=&container=&tail=&previous=`。仍禁止向主控上下文倾倒大段日志。

## 四、硬规则与防膨胀约束

- **只管不自改**：遵守第零节；主会话不得以任务小、赶时间或 Worker 失败为由自行改代码。

- **默认额度策略**：四个逻辑额度池（`claude`、`codex`、`antigravity:gemini`、`antigravity:claude/gpt`）默认全部开启、统一剩余下限 **5%**（已用 `> 95%` 拦截）。禁用模型与中/高风险下的轻量小模型会被服务端拒绝；用户明确同意时才可用 `--skip-quota "用户原话"`。
- **单写租约边界**：项目存在活跃租约时，仅持有租约的主会话可写，其余主会话降为只读；看板用户与在途 Worker 不受阻。
- **范围规范与卫生棘轮**：项目可在 `project.yaml` 按路径配置 `rules`（派工时自动切片注入 Worker 任务书）、`verify_profiles`（轻改动自动提速，高风险与跨模块强制全量；声明 `verify_profiles.full` 时全量档按其步骤执行，否则跑全部 `verify`）与内置 `use: hygiene` 棘轮（按基线增量拦截：Python >800 行、前端 >600 行的新增超限或继续膨胀，以及新增的相对 Markdown 断链）。坚持减法优先，禁止无序堆砌。
- **不跑全量与不塞大输出**：不要自己跑全量测试，交给 `ap test`（回执 ≤1 KB）。不要读取截图、录像和完整日志，需要细节用 `ap excerpt A-编号 --grep 关键字`，给用户看发链接。
- **派工与审查边界**：派工后结束本轮，等待 Orca 唤醒，禁止轮询。启动结果不明先 `ap worker` 核实，不盲目重派。不要绕过平台直接用 Orca 派工。QA 必须由平台派出的独立 Worker 完成，不能查验自己写的代码。
- **隔离与原话纪律**：只在派工返回的工作目录里改代码，不改原目录，不推送。`--quote` 只能填用户在对话中的原话，不能杜撰。被门禁拒绝时按 `missing` 和 `next` 补齐，禁止绕过。
- **全局配置只由用户改**：各客户端的全局规则（如 `~/.claude/CLAUDE.md`）只能由用户在看板里勾选后写入或移除。Agent 不得代为调用，也不得手动改动 `<!-- gatehelm:begin -->` 与 `<!-- gatehelm:end -->` 之间的内容。
- **私有配置不入库**：真实项目的域名、内网地址、本机路径只留在本机的 `projects/<项目>/` 里，并把该目录写进 `.git/info/exclude`，不提交；公开示例用 [projects/example-k8s/project.yaml](projects/example-k8s/project.yaml)。
- **部署边界**：部署配置见 [docs/DEPLOY.md](docs/DEPLOY.md)。只走平台 `ap release`/`ap deploy`，禁止直接用 `kubectl`/`docker` 或项目脚本改现网；只部署当前任务所需服务；包含数据库迁移或未授权 `approve: agent` 时一律由用户批准。
- **你是 Worker 时**：只使用任务书里给出的专用 `ap` 命令，完成后登记交付或审查，报告只写结论，不贴日志。
