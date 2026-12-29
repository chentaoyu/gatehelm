# 验证范围 v2 接入契约（CHANGE_SCOPE）

> 任务试跑与正式验证、主题集成及发布准备均由平台按步骤组装 v2 清单。生产已有服务按各自现网基线补验。运行使用原有平台队列与授权。
> [verification_scope.py](../server/src/ap/verification_scope.py) 将计划和每次尝试写入现有步骤记录，并通过 [execution_reservation.py](../server/src/ap/execution_reservation.py) 占用执行槽位。
---

## 1. 设计目标与边界

验证范围 v2 用于在任务验证（`task`）、主题集成（`integration`）与发布准备（`release_prepare`）三个阶段，以统一、可复核、不可伪造的清单表达“本次验证究竟覆盖了哪些已提交文件与业务目标”，并彻底分离**单次执行证据**与**可复用覆盖身份**。

核心不变量：

1. **只认完整提交 SHA，禁止推测活动分支**：`commit` 恒为完整 40/64 位小写十六进制提交 SHA；除首次发布显式 `full_tree` 外，`base` 也必须为完整提交 SHA 且为 `commit` 的祖先（`merge-base(base, commit) == base`）。分支名、标签、`HEAD`、短号一律拒绝。
2. **Git NUL 流路径保真**：复用 [git.py](../server/src/ap/git.py) 的 `changed_between`（或在隔离仓库路径下以同口径执行 `-c core.hooksPath=/dev/null -c core.quotePath=false` 与 `-z`），完整保留改名两端（`--no-renames`）、删除文件、前导/尾随空白、中文及含换行路径，永不对路径执行 `strip()` 或换行拆分。
3. **执行标识与可复用覆盖键严格分离**：`runId`、`stepId`、`attempt`、`executionKey`、`scopeId` 与单据绑定用于追踪单次执行并阻止跨次复用（含重算 `scopeId` 后的同槽位重放）；`coverageKey` 仅编码语义覆盖条件，相同命令若目的、阶段、基线、候选、完整路径、配置、测试、目标规则、检查定义、环境/服务或保护标记任一不同，绝不同名互抵。
4. **独立受信执行计划与严格类型**：执行前硬校验须传入由平台配置独立构造的 `execution_plan`（`trusted=True`、`source` 非空、不得抄自待校验清单），完整绑定阶段、执行身份、风险、档位及原因、配置/测试/检查/目标规则摘要、基线及候选、保护标志以及全部可空绑定（`taskId`/`integrationId`/`releaseId`/`env`/`service`）。单独传 `expected_*` 时以 `UNSET` 表示“未传”，显式传 `None` 表示“必须为空（如明确不绑定服务）”，并做严格类型校验（拒绝 `bool` 充当 `int` 等）。
5. **生产与首次发布保护不弱化**：高风险（`risk="high"`）、生产环境（`production=True`）或首次发布（`initialRelease=True`）强制要求 `profile="default"`，且执行前对照受信计划禁止降级风险、降档或抹去保护标志。
6. **交付文件绑定与单次执行许可**。`authorize_execution` 先核对环境、独立受信的清单路径、磁盘 JSON、计划、Git、HEAD 与目标映射，再调用平台的持久占用接口。只有同一事务提交两个唯一键后才发放许可。`validate_scope` 用于只读复核，始终返回 `executionPermitted=False`。
7. **首次发布与空差异显式分型**：首次发布无基线仅允许在 `release_prepare` 阶段显式声明 `no_base_policy="full_tree"` 且 `initial_release=True` 枚举整树，否则一律拒绝；有基线且差异为空时单列 `scopeKind="empty_diff"` 与 `emptyDiff=True`。
8. **目标由受信映射提供，逐目标严格对账**：映射须由平台受信配置提供（`trusted=True` 且带 `source`）；未命中任何规则的路径直接阻断；零目标必须提供明确依据；对账时核对所有显式提供的执行身份字段（含 `releaseId`/`env`/`service` 及 `None` 空值），且 `passed` 配非零或非法退出码（如 `7`、`True`/`False`）一律判不通过并保留原始状态与逐目标失败原因。

---

## 2. 环境变量约定与文件交付信任边界（沿用 v1 命名）

通过 `manifest_env(manifest, path)` 或 `provide_manifest(manifest, out_dir)` 导出给验证步骤的只读环境变量：

| 环境变量 | 取值规则 | 权限与生命周期 |
| --- | --- | --- |
| `AP_CHANGE_MANIFEST` | 本次执行独立写出的只读 UTF-8 JSON 清单绝对路径 | 文件权限 `0o400`，每次执行/重试/并行步骤独立文件，不共用可替换路径 |
| `AP_BASE_COMMIT` | `manifest["base"]`；当首次发布采用 `full_tree`（`base=null`）时为空字符串 `""` | 只读环境变量 |
| `AP_COMMIT` | `manifest["commit"]`（完整提交 SHA） | 只读环境变量 |

### 2.1 文件写入、复核与消费的信任边界及后续接入责任

| 环节 | 本独立模块已保证的边界 | 后续运行入口接入时的必须责任 |
| --- | --- | --- |
| **写入（`provide_manifest`）** | 对清单做结构校验后以规范化 UTF-8 JSON 编码，并在写出前使用与硬校验同口径的严格解码与迭代严格比较复核一致性；超出 JSON 编解码能力、循环引用或往返类型不一致的输入在创建文件前抛出 `ScopeArgumentError`。校验通过后写入全新临时文件并设为 `0o400`，返回规范绝对路径 | 接入层须将 `out` 放在**平台账户受管的私有目录**，设为 `0o700`，位于工作树之外，每次 `runId/stepId/attempt` 独立生成，禁止复用旧环境或旧步骤的 `AP_CHANGE_MANIFEST` |
| **执行前复核（`authorize_execution`）** | 核对三个环境变量，比较 `AP_CHANGE_MANIFEST` 原始绝对路径与独立受信路径，并打开同一路径复核实际字节。拒绝文件符号链接、缺失、非普通文件、不可读、非 UTF-8、损坏、超深不可解码或非对象 JSON。任一层对象含重复成员均拒绝，包括相同值与转义后重名。拒绝 `NaN`、`Infinity`、`-Infinity` 及解析为非有限值的数值。严格比较与差异字段定位均采用无递归迭代实现（含循环引用防护），支持所有可正常编解码的深层合法 JSON，并保持严格类型（如 `True` 与 `1`）、数组顺序与键集合比对；文件与清单不一致或损坏时结构化抛出 `ScopePolicyError` 且零占用 | 先完成检出并构造最终子进程环境。平台从独立交付记录取得绝对路径，通过 `execution_plan.manifestPath` 或 `expected_manifest_path` 提供，至少提供其一。同时传入时须逐字一致。环境路径须为规范绝对路径，按原字符串比较和打开；相对路径、`.`、`..`、重复分隔符、末尾分隔符或同内容的其他路径均不可作为替代 |
| **步骤消费（只读读取）** | 清单结果提供 `manifestPath` 与 `manifestFileSha256` 供审计 | 平台保障从复核到读取期间交付文件、祖先目录和最终环境不被改写。子进程读取已复核的同一个 `AP_CHANGE_MANIFEST` 原值，工作目录可与校验进程不同。步骤结束后可归档只读证据 |

### 2.2 启动前持久占用与恢复

`authorize_execution` 完成全部硬校验后调用 `reserve_execution(scope_id=..., execution_key=...)`。回调由 **GH-79 的受信平台接入层**提供。接入层在所有执行进程共享的持久存储中，为 `scopeId` 和 `executionKey` 分别设置唯一约束，在同一事务中同时占用两键。仅在确认事务已持久提交后返回布尔值 `True`。任一键冲突时回滚整个操作并返回 `False`。存储异常、提交状态未知或其他无明确确认的结果均拒绝启动。只读集合可辅助复核，不能替代事务占用。

获得 `executionPermitted=True` 的当前调用方可用本次计划和环境启动命令一次，不可缓存或转交该许可。占用提交后即保留记录，进程崩溃、子进程启动失败、执行结果未知或失败均不释放槽位，也不得重放同一 `attempt`。若提交响应丢失，平台先查持久记录并核对进程状态，未知时保持阻断。平台确认旧尝试状态并决定重试后，分配新的 `attempt`，独立生成受信计划、清单和交付文件，再走完整校验与占用。占用发生在启动之前，崩溃可能导致该槽位一次都未启动。这项契约保证同槽位至多启动一次，不保证成功执行。

---

## 3. 清单 Schema v2 与受信执行计划规范

### 3.1 清单 Schema v2

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `schemaVersion` | `int` | 是 | 固定为整数 `2`（拒绝 `2.0`、布尔值和其他版本） |
| `phase` | `str` | 是 | `task` \| `integration` \| `release_prepare` |
| `purpose` | `str` | 是 | 与 `phase` 强绑定：`task` 允许 `trial`/`formal`；`integration` 允许 `integration`/`precheck`；`release_prepare` 允许 `release_prepare`/`supplemental`/`precheck` |
| `project` | `str` | 是 | 项目标识（首尾无空白非空串） |
| `runId` | `str` | 是 | 执行运行标识（如 `RUN-42`），属于执行证据 |
| `stepId` | `str` | 是 | 执行步骤标识（如 `step-1`），属于执行证据 |
| `attempt` | `int` | 是 | 执行尝试序号（`>= 1` 的非布尔正整数），属于执行证据 |
| `scopeId` | `str` | 是 | 绑定 `(project, runId, stepId, attempt, 单据绑定, coverageKey)` 的防篡改执行范围标识（`scope:<32hex>`） |
| `coverageKey` | `str` | 是 | 可复用语义覆盖键（`cov:<64hex>`），与执行标识分离 |
| `base` | `str \| null` | 是 | 完整基线提交 SHA；仅 `release_prepare` + `full_tree` + `initialRelease=True` 允许为 `null` |
| `basePolicy` | `str` | 是 | `diff`（带基线差异）或 `full_tree`（首次发布无基线整树枚举） |
| `scopeKind` | `str` | 是 | `diff`（非空差异）\| `empty_diff`（空差异单列）\| `full_tree`（首次发布整树） |
| `emptyDiff` | `bool` | 是 | 当 `basePolicy="diff"` 且 `files=[]` 时为 `True`，其余为 `False` |
| `commit` | `str` | 是 | 候选提交完整 SHA（40 或 64 位小写十六进制） |
| `files` | `list[str]` | 是 | 按精确字节/码点排序、无重复的完整相对路径列表（保真改名两端、删除、空白、中文、换行） |
| `fileCount` | `int` | 是 | 必须是整数且等于 `len(files)` |
| `filesHash` | `str` | 是 | `hash_files(files)` 的 SHA-256 摘要，防篡改与截断 |
| `risk` | `str` | 是 | `low` \| `medium` \| `high`（`high` 强制 `profile="default"`） |
| `profile` | `str` | 是 | 验证档位名称（如 `default`、`docs` 等） |
| `profileReason` | `str` | 是 | 选档依据说明（非空） |
| `configHash` | `str` | 是 | 受信项目配置摘要 |
| `testsHash` | `str` | 是 | 测试代码内容摘要 |
| `targetRulesHash` | `str` | 是 | 受信目标映射规则摘要（由 `hash_target_rules` 计算） |
| `checkDefinitionHash` | `str` | 是 | 检查完整定义摘要（由 `hash_check_definition` 计算，不只看步骤名） |
| `taskId` | `str \| null` | 是 | `task` 阶段必填；其他阶段必须为 `null` |
| `integrationId` | `str \| null` | 是 | `integration` 阶段必填；其他阶段必须为 `null` |
| `releaseId` | `str \| null` | 是 | `release_prepare` 阶段必填；其他阶段必须为 `null` |
| `env` | `str \| null` | 是 | `release_prepare` 阶段必填；`integration` 仅 `precheck` 可选；`task` 必须为 `null` |
| `service` | `str \| null` | 是 | `release_prepare`（及带 `env` 的 `integration/precheck`）可选；`task` 必须为 `null` |
| `production` | `bool` | 是 | 是否生产环境（仅 `release_prepare` 允许为 `True`，强制 `profile="default"`） |
| `initialRelease` | `bool` | 是 | 是否首次发布（仅 `release_prepare` 允许为 `True`，强制 `profile="default"`） |
| `steps` | `list[str]` | 可选 | 仅作展示用途的步骤名称列表，不参与替代 `checkDefinitionHash` |

所有可空绑定键仍须出现。适用的绑定按阶段填值，其余显式写为 `null`。

### 3.2 独立受信执行计划（`execution_plan`）

通过 `build_execution_plan(...)` 基于平台独立配置与任务/发布单据构造，包含：
- 元信息：`kind="execution_plan"`、`schemaVersion=2`、`trusted=True`、`source`（非空来源标识）、`planId`（防篡改摘要）、`executionKey`（`exec:<32hex>`）。
- 完整绑定：`project`、`phase`、`purpose`、`runId`、`stepId`、`attempt`、`base`、`basePolicy`、`commit`、`risk`、`profile`、`profileReason`、`configHash`、`testsHash`、`targetRulesHash`、`checkDefinitionHash`、`taskId`、`integrationId`、`releaseId`、`env`、`service`、`production`、`initialRelease`，以及可选 `manifestPath`。计划和清单均校验必需键、整数版本与尝试序号、布尔保护标记及绑定类型。单独提供的 `expected_*` 与计划同字段冲突时拒绝。
- 反抄写校验：`validate_execution_plan` 拒绝 `plan is manifest`、拒绝非受信对象（`trusted != True` 或缺 `source`），并拒绝包含任何清单派生字段（`scopeId`/`coverageKey`/`files`/`fileCount`/`filesHash`/`scopeKind`/`emptyDiff`）的对象。

---

## 4. 执行证据与可复用覆盖键分离规则

### 4.1 身份分层

| 维度 | 包含字段 | 用途 | 是否允许跨次相同 |
| --- | --- | --- | --- |
| **执行槽位键（`executionKey`）** | `schemaVersion`、`project`、`runId`、`stepId`、`attempt` | 标识单次执行尝试槽位；即使篡改清单内容并重算 `coverageKey` 与 `scopeId`，持久槽位的唯一约束仍阻断重复占用 | **否**（每次执行尝试唯一） |
| **执行证据（Execution Identity）** | `runId`、`stepId`、`attempt`、`executionKey`、`scopeId`、绑定单据（`taskId`/`integrationId`/`releaseId`）、`env`/`service` | 绑定单次步骤执行、审计溯源、防止跨运行/跨步骤/跨重试重放（受信计划与双键原子占用） | **否**（每次执行唯一） |
| **复用身份（Coverage Key）** | `schemaVersion`、`project`、`phase`、`purpose`、`base`、`basePolicy`、`scopeKind`、`emptyDiff`、`commit`、`files`（完整列表）、`risk`、`profile`、`configHash`、`testsHash`、`targetRulesHash`、`checkDefinitionHash`、`env`、`service`、`production`、`initialRelease` | 判定两次验证在语义上是否覆盖完全相同的范围与检查定义 | **仅当全部语义维度完全一致时相同** |

### 4.2 不可互抵矩阵

只要下表任意一项发生变化，`coverage_key(manifest)` 必然变化，绝不允许同名或同提交互抵：

1. **目的（`purpose`）**：`trial` 永不能抵扣 `formal`；`precheck` 不能抵扣 `integration` 或 `release_prepare`。
2. **阶段（`phase`）**：`task`、`integration`、`release_prepare` 三阶段即使执行完全相同的命令、基线与提交，覆盖键仍互相隔离。
3. **基线（`base` / `basePolicy` / `scopeKind` / `emptyDiff`）**：主线前进、多环境双基线补验（如 staging 基线 vs prod 基线）、首次发布 `full_tree` 与 `empty_diff` 彼此不可互抵。
4. **候选提交（`commit`）**：多提交返修或变基后的新提交必产生新覆盖键。
5. **完整路径集合（`files`）**：对完整排序列表整体哈希，任何增删、改名或空白/换行差异都会改变覆盖键。
6. **配置、测试、目标规则、检查定义（`configHash` / `testsHash` / `targetRulesHash` / `checkDefinitionHash`）**：同名步骤只要命令参数、目录、工具、目标规则或测试代码改变，覆盖键立即变化。
7. **环境/服务与保护级别（`env` / `service` / `risk` / `profile` / `production` / `initialRelease`）**：不同环境或服务（含 `service=None` 与 `service="svc-auth"`）、不同档位或保护标记不可互抵。

---

## 5. 核心接口定义与逐目标对账字段约定

模块统一入口：`ap.change_scope`（异常基类 `ScopeError` 继承自 `ap.config.Refused`，分为参数错误 `ScopeArgumentError` 与策略/权限阻断 `ScopePolicyError`）。

| 接口 | 职责 | 失败行为 |
| --- | --- | --- |
| `build_execution_plan(...) -> dict` | 基于平台独立配置与单据构造受信执行计划（含全部可空绑定、`risk`/`profile`/`profileReason`、保护标志与可选 `manifestPath`） | 参数非法抛 `ScopeArgumentError`；保护弱化/绑定冲突抛 `ScopePolicyError` |
| `validate_execution_plan(plan, *, manifest=None) -> dict` | 校验受信执行计划，拒绝非受信输入、篡改 `planId`/`executionKey` 或将清单直接/抄写后当作计划 | 抛 `ScopeArgumentError` 或 `ScopePolicyError` |
| `build_scope(...) -> dict` | 校验参数、绑定与保护规则；调用 `git.changed_between`（或隔离 `repo_path` 同口径 NUL 流 / `full_tree` 整树枚举）；可选复核 `checkout_dir` HEAD 与 `target_rules`；输出带 `coverageKey` 与 `scopeId` 的 v2 清单 | 执行前抛 `ScopeArgumentError` 或 `ScopePolicyError` |
| `authorize_execution(manifest, *, execution_plan, target_rules, checkout_dir, env_vars, reserve_execution=None, expected_manifest_path=None, ...) -> dict` | 唯一执行许可入口。硬校验及原子占用提交后返回 `executionPermitted=True` 与 `executionReserved=True` | 缺前置项抛 `incomplete_execution_gate`，占用冲突抛 `replay_denied`，占用异常或未确认抛 `reservation_failed` 或 `reservation_unconfirmed` |
| `validate_scope(manifest, *, execution_plan=None, verify_git=True, ..., expected_*=UNSET, seen_scope_ids=None, seen_executions=None, env_vars=None, expected_manifest_path=None, require_execution_permit=False) -> dict` | 只读校验，供预演和对账。`UNSET` 表示未传，显式 `None` 表示必须为空。可选集合只提供历史重复诊断。总是返回 `executionPermitted=False` 与 `missingPermitChecks` | 任一错误抛 `ScopeError`。旧参数 `require_execution_permit=True` 返回 `incomplete_execution_gate` 拒绝 |
| `coverage_key(manifest) -> str` | 纯函数计算可复用覆盖键 `cov:<sha256>` | 字段缺失或非法抛 `ScopeArgumentError` |
| `execution_key(obj) -> str` | 纯函数计算单次执行槽位键 `exec:<32hex>`（绑定 `project/runId/stepId/attempt`） | 字段缺失或非法抛 `ScopeArgumentError` |
| `execution_identity(manifest) -> dict` | 提取单次执行证据字典（含 `executionKey` 与 `scopeId`），明确区别于 `coverageKey` | — |
| `hash_target_rules(mapping) -> str` | 校验受信映射（要求 `trusted=True` 与非空 `source`），按路径匹配的同一逻辑预编译每条模式，再计算确定性摘要 | 非受信映射抛 `ScopePolicyError`；模式无法编译抛 `ScopeArgumentError("invalid_target_rules")`，`details.ruleIndex` 从 0 起算 |
| `hash_check_definition(check_def) -> str` | 对完整检查定义计算确定性摘要 | 非法定义抛 `ScopeArgumentError` |
| `resolve_targets(files, target_rules, ...) -> dict` | 将路径映射到受信业务目标；未命中任何规则的路径直接阻断（`unknown_target_path`）；空目标必须有 `emptyReason`/`emptyDiffReason` 依据 | 未知路径抛 `ScopePolicyError`；空目标缺依据抛 `ScopeArgumentError` |
| `reconcile_targets(manifest, target_results, *, target_rules, ...) -> dict` | 先校验必需受信映射 `target_rules`（区分缺映射、错误/非受信映射与有合法依据的零目标），再经只读 `validate_scope` 复核并逐目标严格对账；保留原始 `status`、逐目标 `failureReasons`、`identityMismatches` 与 `exitCodeErrors`，不改变 `validate_scope` 可选纯校验与 `authorize_execution` 授权边界 | 缺映射抛 `ScopeArgumentError("missing_target_rules")`，映射非法/非受信/摘要错配或结果 `status` 缺失/非字符串/未知抛 `ScopeError`；对账不通过返回 `ok=False` 结构化报告 |
| `provide_manifest(manifest, out) -> dict[str, str]` | 做结构校验后写入只读 `0o400` 独立文件并返回 `AP_BASE_COMMIT`、`AP_COMMIT`、`AP_CHANGE_MANIFEST`（仅准备文件，不代表执行许可） | 清单非法抛 `ScopeError` |

### 5.1 逐目标对账（`target_results`）字段缺省与核对规则

每条 `target_results[i]` 的字段规则明确分为三类：

1. **必填字段（不可缺省，`RECONCILE_REQUIRED_FIELDS`）**：
   - `target`（首尾无空白非空字符串）、`status`（先校验字段存在与精确 `str` 类型，再校验属于 `passed`/`failed`/`skipped`/`error`/`timeout` 之一）——缺失、非字符串（如 `[]`/`{}`/`null`）或未知值均直接抛出 `ScopeArgumentError`，错误诊断对深层畸形值做有界安全摘要，不触发二次异常。
   - `scopeId`、`coverageKey`——缺失或与本次清单不一致计入 `identityMismatches`，该目标与整体均判 `ok=False`。
2. **允许缺省、但一旦显式提供即严格核对的身份字段（`RECONCILE_OPTIONAL_IDENTITY_FIELDS`）**：
   - 包括：`project`、`phase`、`purpose`、`runId`、`stepId`、`attempt`、`executionKey`、`taskId`、`integrationId`、`releaseId`、`env`、`service`、`base`、`basePolicy`、`scopeKind`、`commit`、`risk`、`profile`、`production`、`initialRelease`、`configHash`、`testsHash`、`targetRulesHash`、`checkDefinitionHash`。
   - **未包含该键**时允许缺省；**一旦显式携带该键（包括显式为 `None`）**，即按严格值和类型（区分 `None` 与字符串、`bool` 与 `int`）与清单逐项比对。任何不一致都会使该目标 `identityMatched=False`、`ok=False`，并在 `perTarget[i]["failureReasons"]` 与顶层 `identityMismatches`（含 `fieldDiffs`）精确定位。
3. **允许缺省的诊断字段（`RECONCILE_OPTIONAL_DIAGNOSTIC_FIELDS`）**：
   - `exitCode`：允许缺省；一旦显式出现则必须为**非布尔整数**（拒绝 `True`/`False`/`None`/`"0"` 等非法类型），且当 `status == "passed"` 时只允许 `exitCode == 0`。若 `status == "passed"` 配非零（如 `7`）或非法退出码，对账保留原始 `status` 与退出码诊断，标记 `exitCodeValid=False`、`ok=False`，绝不计入 `passedTargets`，并在 `exitCodeErrors` 与 `perTarget[i]["failureReasons"]` 记录具体原因。
   - `summary`：可选字符串，仅透传展示。

类型、目标去重与匹配、身份、退出码、覆盖键和授权都基于原始输入判定。输出时，单个诊断值的 4096 字符预算覆盖根字符串以及嵌套字符串和对象键。超出预算的文本、超大整数、过深或循环容器、非有限数和其他无法安全归档的异常值用含 `type`、`reason`、`preview` 的结构化摘要表示。目标名称、执行身份、退出码和摘要在回执中沿用此约定，错误文本使用有界预览。正常值和目标关联的完整 Git 路径可原样归档。即使两项的预览相同，目标数量、重复判定及匹配结果也以原值为准。

默认只读对账和显式 Git 复核都按完整路径计算摘要并核对规则。未命中规则时，`unknown_target_path` 保留完整计数，`missing` 中的前十项使用有界文本，`details.unmatchedFiles` 逐项使用上述诊断预算。显式 Git 复核若发现清单与 Git 范围不符，则先返回 `files_mismatch`，保留实际 Git 漏报路径。

受信映射的 `version` 和清单或执行计划的 `attempt` 必须满足各自的正整数要求，并能由当前解释器编码为规范 JSON 的整数。超出表示范围时分别返回 `invalid_target_rules` 或 `invalid_attempt`，`details` 包含 `field`、`reason`（`integer_not_json_serializable`）和有界 `actual`。直接计算规则摘要或执行槽位键也会做同样的检查。通过检查的值仍按原整数计算摘要，拒绝发生在占用两键之前。

显式传入的 `empty_reason` 必须是有效 UTF-8 文本。孤立代理码点在用于零目标依据前以 `invalid_utf8` 拒绝。合法的空差异、规则给出的零目标依据和多余目标的失败判定沿用同一对账规则。所有规则都先通过模式预校验，包括空差异和未命中任何路径的规则。

非法状态继续使用 `invalid_target_status`，`details.actualValue` 提供诊断值。只读交付复核也使用同一诊断约定，环境变量错配保留 `env_mismatch`、`details.field` 和可归档的普通期望及实际值。完整对账结果和复核抛出的 `ScopeError.to_dict()` 可用 `json.dumps(obj, ensure_ascii=False, allow_nan=False)` 编码并写入 UTF-8。

---

## 6. 完整严格执行前硬校验样例

> 以下样例展示独立调用契约。流水线使用相同接口，并从受信步骤计划和运行单据取值。

```python
from pathlib import Path

from ap.change_scope import (
    authorize_execution,
    build_execution_plan,
    build_scope,
    coverage_key,
    execution_identity,
    execution_key,
    provide_manifest,
    reconcile_targets,
    validate_scope,
)

# 1. 平台独立受信配置（绝不抄自待校验清单）
trusted_mapping = {
    "version": 1,
    "trusted": True,
    "source": "platform_config",
    "knownTargets": ["svc-auth", "svc-billing", "svc-orders", "svc-notify", "svc-gateway"],
    "emptyDiffReason": "基线与候选提交无文件差异，无需触发业务目标",
    "rules": [
        {"pattern": "services/auth/**", "targets": ["svc-auth"]},
        {"pattern": "services/billing/**", "targets": ["svc-billing"]},
        {"pattern": "services/orders/**", "targets": ["svc-orders"]},
        {"pattern": "services/notify/**", "targets": ["svc-notify"]},
        {"pattern": "services/gateway/**", "targets": ["svc-gateway"]},
        {"pattern": "packages/shared/**", "targets": ["svc-auth", "svc-billing", "svc-orders", "svc-notify", "svc-gateway"]},
        {"pattern": "docs/**", "targets": [], "emptyReason": "仅修改文档，不涉及运行态业务目标"},
    ],
}
check_def = {"name": "pytest", "cmd": ["uv", "run", "--frozen", "pytest"], "path": "server"}

# 2. 构建独立受信清单与交付文件（生产整环境验证，明确 service=None 不绑定单服务）
manifest = build_scope(
    project="demo-app",
    phase="release_prepare",
    purpose="supplemental",
    run_id="RUN-401",
    step_id="step-1",
    attempt=1,
    base="<40-hex-prod-base-sha>",
    commit="<40-hex-candidate-sha>",
    risk="high",
    profile="default",
    profile_reason="生产双基线全量补验",
    config_hash="cfg-sha256-example",
    tests_hash="tests-sha256-example",
    target_rules=trusted_mapping,
    check_definition=check_def,
    release_id="REL-40",
    env="prod",
    service=None,
    production=True,
    initial_release=False,
    repo_path=Path("/path/to/isolated-repo"),  # 平台路径省略时复用 git.changed_between
)
# platform_delivery 是 GH-79 的平台交付记录与环境组装接口（接入伪代码）。
# 交付路径来自平台受管写入结果，并在组装步骤最终环境之前由平台保存。
prepared = provide_manifest(manifest, Path("/platform/protected-out/run-401"))
platform_delivery.record_path("RUN-401", "step-1", 1, prepared["AP_CHANGE_MANIFEST"])
trusted_path = platform_delivery.recorded_path("RUN-401", "step-1", 1)
env = platform_delivery.build_step_env(prepared)

# 3. 平台基于自身独立状态构造受信执行计划（含明确 service=None、保护标志与交付路径绑定）
plan = build_execution_plan(
    project="demo-app",
    phase="release_prepare",
    purpose="supplemental",
    run_id="RUN-401",
    step_id="step-1",
    attempt=1,
    base="<40-hex-prod-base-sha>",
    commit="<40-hex-candidate-sha>",
    risk="high",
    profile="default",
    profile_reason="生产双基线全量补验",
    config_hash="cfg-sha256-example",
    tests_hash="tests-sha256-example",
    target_rules=trusted_mapping,
    check_definition=check_def,
    release_id="REL-40",
    env="prod",
    service=None,
    production=True,
    initial_release=False,
    manifest_path=trusted_path,
    source="platform_release_orchestrator",
)

# 4. GH-79 受信存储接口伪代码：两个键均有唯一约束，写入和提交在同一事务。
def reserve_execution(*, scope_id: str, execution_key: str) -> bool:
    try:
        with platform_execution_store.transaction() as tx:
            tx.insert_reservation(scope_id=scope_id, execution_key=execution_key)
            tx.commit()  # 接入接口须等待持久提交确认，失败或未知须抛异常。
    except UniqueReservationConflict:  # 事务上下文退出时已回滚。
        return False
    return True


gate = authorize_execution(
    manifest,
    execution_plan=plan,
    target_rules=trusted_mapping,
    checkout_dir=Path("/path/to/checkout"),
    env_vars=env,
    reserve_execution=reserve_execution,
    repo_path=Path("/path/to/isolated-repo"),
    expected_manifest_path=trusted_path,
)
assert gate["valid"] is True and gate["executionPermitted"] is True
assert gate["manifestFileVerified"] is True and gate["executionReserved"] is True
# 平台在此使用原样 env 和已复核计划启动命令一次。

# 只读预演保留诊断字段。
struct_only = validate_scope(manifest, verify_git=False)
assert struct_only["valid"] is True and struct_only["executionPermitted"] is False
assert "execution_plan" in struct_only["missingPermitChecks"]

# 5. 区分执行证据与可复用覆盖键
exec_id = execution_identity(manifest)
exec_slot = execution_key(manifest)
cov_id = coverage_key(manifest)

# 6. 逐目标对账（带显式执行身份与合法 exitCode=0；任一字段错配或 passed 配非零/布尔退出码均判失败）
report = reconcile_targets(
    manifest,
    target_results=[
        {
            "target": "svc-auth",
            "status": "passed",
            "exitCode": 0,
            "scopeId": manifest["scopeId"],
            "coverageKey": cov_id,
            "executionKey": exec_slot,
            "releaseId": "REL-40",
            "env": "prod",
            "service": None,
        },
    ],
    target_rules=trusted_mapping,
    execution_plan=plan,
    env_vars=env,
)
assert report["ok"] is True
```

### 6.1 首次发布无基线（`full_tree`）与双基线补验

```python
# 首次发布无基线：仅 release_prepare + no_base_policy="full_tree" + initial_release=True + profile="default" 允许
initial_manifest = build_scope(
    project="demo-app",
    phase="release_prepare",
    purpose="release_prepare",
    run_id="RUN-201",
    step_id="step-1",
    attempt=1,
    base=None,
    commit="<40-hex-release-sha>",
    risk="high",
    profile="default",
    profile_reason="首次发布全树全量验证",
    config_hash="cfg-sha256-example",
    tests_hash="tests-sha256-example",
    target_rules=trusted_mapping,
    check_definition=check_def,
    release_id="REL-1",
    env="prod",
    production=True,
    initial_release=True,
    no_base_policy="full_tree",
)
# initial_manifest["scopeKind"] == "full_tree", initial_manifest["base"] is None
# manifest_env(...) 导出 AP_BASE_COMMIT=""

# 双基线补验：同一候选 commit 分别相对 staging 基线 B1 与 prod 基线 B2 构建，
# 两者 base 与文件范围不同，coverageKey 严格不等，staging 证据不能抵扣 prod 补验。
```

---

## 7. 现有流水线接入

任务入队同一事务内登记候选、当次与初始基线、前次运行、正式或试跑目的以及档位。集成验证基线为生成合并候选时的主线，快进合入前再核对源仓库主线、交付列表和完整覆盖。发布按目标服务分别选取平台保存的现网提交，无服务时使用环境基线。预发布、生产及两个服务的结果按环境、服务、基线分别对账。首次发布没有现网提交且未配置基线时采用 `full_tree`，保留既有部署和迁移门禁。生产及首发执行默认档。发布命令的原有环境变量保留，清单环境随验证步骤交付。

项目可在受信配置中登记目标及验证，请保留适用于零目标的通用检查。

```yaml
verification_scope:
  knownTargets: [api, web]
  max_parallel: 2
  rules:
    - {pattern: 'api/**', targets: [api]}
    - {pattern: 'web/**', targets: [web]}
    - {pattern: 'shared/**', targets: [api, web]}
    - {pattern: 'docs/**', targets: [], emptyReason: '纯文档'}
verify:
  - {name: 卫生检查, use: hygiene}
  - {name: API, target: api, cmd: [./verify-api]}
  - {name: Web, target: web, cmd: [./verify-web]}
```

目标只在命中规则时排入对应档位，命中目标却缺少验证步骤时阻断。各目标默认各用一组，组内有序，受 `max_parallel` 与平台并发限制。不配置映射的旧项目沿用通用验证并记录零独立目标的原因。已明确配置映射的项目须涵盖会被验证的每条路径。按服务发布时，同名目标的规则收窄到该服务。卫生检查按各自基线执行。

`coverageKey` 使用验证相关配置、测试内容、目标规则、检查定义以及平台版本、工具链定义、外部命令文件和执行环境指纹。展示名称与未参与该验证的部署环境配置不改变覆盖身份。Git 候选提交绑定提交内的依赖文件。试跑、正式、集成、发布准备和生产补验各用自己的覆盖键。相同覆盖键的复用保留原始步骤、尝试、执行槽位与范围标识。没有 v2 证据的旧运行仍可查询，须重新执行对应阶段方可证明当前覆盖。

## 8. 查验与恢复

`ap scope RUN-42 --preview --step 2 --attempt 1` 可只读校验计划、Git、清单文件和已存在的检出，返回 `executionPermitted=false`。参数也可用任务编号、`INT-42` 或 `REL-42`。主会话可查验已入队的集成和发布准备，主会话与有效 Worker 可按既有权限预演自己权限范围内的任务候选。HTTP 沿用 `POST /api/do/run_status`，请求字段为 `reference`、`preview`、`step`、`attempt` 和可选 `expected`。指定 `expected` 时必须开启预演并选定步骤，可核对阶段、目的、基线、候选、配置摘要、范围标识、执行槽位和交付路径。预演使用已有对象，无检出时检查 Git 对象并报告未完成的许可检查。

查看运行的 `attempts`、`firstFailure`、目标对账及复用 `source` 可追溯原始状态、退出码和后续结果。配置 `retry_once: true` 的检查可在已获明确退出结果的夹具或外部故障后重试一次，使用独立文件和新尝试序号。超时无确证和重启后无结果的占用按未知处理，冲突或未知时保留原槽位，阻断重放。业务命令、断言、夹具、基线、资源、环境、外部故障与未知结果各自记录，原始失败与后续通过同时保留。

清单及 GH-105 双键占用库存于平台数据目录的 `verification/`。首次执行显式初始化占用库，后续只打开原库。历史库缺失或初始化中断时保留现场。升级沿用现有业务库与字段，回退安装包时保留历史清单、业务记录和占用库。
