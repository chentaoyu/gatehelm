# 治理能力沉淀设计与分期实施计划

更新：2026-12-25 · 状态：已落地实现（Phase 1 + Phase 2 + Phase 3 全部通过门禁） · 目标仓库：Gatehelm（原名 `agent-platform`）

本文档将一个内部项目（下称「来源项目」）在多 Agent 实战中验证有效的项目管理机制，以**增量沉淀（Delta Distillation）**方式抽象进 `agent-platform` 通用内核，避免重复造轮子，同时确保所有导入项目开箱复用。

---

## 1. 目标、范围与非目标

### 核心目标
补齐 `agent-platform` 相对来源项目治理脚本尚未落地的 5 项通用能力，并按「**先设计评审 → 分两批代码改造与全量验证 → 最后优化 `agent-platform` 自身规范**」的顺序推进：
1. **多池治理与智能路由**（默认全池开启、统一 5% 剩余下限、动态暂停/恢复、`pace` 均衡与临期加速、异构审查自动避开同族）。
2. **主控单写租约与会话自检**（落地 [DESIGN.md §4](DESIGN.md) 蓝图，防多窗口互撞）。
3. **质量-效率-成本评分卡与北极星指标**（打通平台已采到的真实会话 Token 与 [PRODUCT.md §5](PRODUCT.md) 验收指标）。
4. **按改动域裁切的任务书规范装配**（减少大仓库下 Worker 上下文膨胀与契约漏读）。
5. **按改动域/风险分档验证 + 内置卫生棘轮**（解决小改动被全量门禁拖慢的问题）。

### 明确不做（Non-Goals）
- **不改动来源项目的仓库**，**不切换**它现有的任务入口（保持选项 A：新能力先在 `agent-platform` 自身与 `market-daily` / 隔离夹具上验证稳定，后续再择机迁移来源项目的任务）。
- **不重复造轮子**：保留并扩展平台已有的单写 SQLite 状态机（`core.py`）、真实会话日志 Token 采集（`usage.py`）、`0600` 派工令牌与高风险异构检查（`workers.py`）、DBOS 验证与服务级部署流水线（`pipeline.py` / `deploy.py`）。
- **不引入云效双向同步**，**不破坏**现有 `projects/market-daily/project.yaml` 与 其他已导入项目配置的兼容性（所有新增 YAML 字段严格可选）。
- **暂不改写 `agent-platform/AGENTS.md`**：待 Phase 1 与 Phase 2 代码和测试全部验收通过后，在 Phase 3 统一升级平台规范并沉淀 `user_protocol` 四条协作红线。

---

## 2. 既有能力复用与增量边界

| 能力域 | 平台已有实现（直接复用） | 本次增量沉淀 |
| --- | --- | --- |
| 任务状态机与门禁 | `core.py`、`db.py`、`api.py`（`POST /api/do/{name}` + `Refused 409`） | 新增租约拦截点、`scorecard` 聚合、`pool`/`route`/`lease` 命令 |
| 额度与派工 | `workers.py`（`pools()`、`model_family()`、`launch()`）、`monitor.py`（定期刷新 `monitor.quota`） | 替换硬编码 `QUOTA_LIMIT = 96` 为可配置 `routing.py` 引擎 + SQLite `pool_policy` |
| 用量采集 | `usage.py`（Codex / Claude / Antigravity 实测 `input/cached/output/calls/models`） | 复用 `Dispatch.usage` 明细计算**去缓存净 Token** 与单交付成本 |
| 验证流水线 | `pipeline.py`（DBOS 断点续跑、`<= 1 KB` 回执、测试摘要锁）、`config.py` | 扩展可选 `verify_profiles` 自动选档与内置 `use: hygiene` 卫生棘轮 |
| 看板 UI | `web/src/pages/more.tsx`（`/session`、`/workers`、`/review`）、`GET /api/state` + SSE | `/session` 增加租约态与接管；`/workers` 增加池开关与评分卡 |

---

## 3. Phase 1（P0）：多池治理路由 + 主控租约与自检

### 3.1 数据库迁移：`0008_governance_p0.py`（纯加法，支持干净 `downgrade()`）

1. **`pool_policy` 表（单写 SQLite 维护池治理与默认路由配置）**
   - `pool`（PK，如 `antigravity:gemini`、`antigravity:claude/gpt`、`claude`、`codex`）
   - `paused`（bool，默认 `False` — **默认全开**）
   - `pause_reason`（text nullable）
   - `min_remaining_pct`（float，默认 **`5.0`** — 剩余 `< 5%` 即已用 `> 95%` 停派）
   - `window_policy`（text，默认 `"all"`，可选 `"weekly_only"`）
   - `updated_at`（bigint ms）
2. **`lease` 表（按项目单写主控租约，落地 `DESIGN.md §4`）**
   - `project`（PK，FK `project.id`）
   - `session_id`（text，主会话标识，取 `AP_SESSION_ID` 或 CLI 生成的持久会话 ID）
   - `actor`（text，人类可读标签，如 `主会话 (claude-opus)`）
   - `acquired_at`（bigint ms）
   - `expires_at`（bigint ms，默认 TTL `1800s`，每次持有者写操作自动续期）
   - `last_seen_at`（bigint ms）
   - `head`（text nullable，接管时记录项目主分支 SHA）
3. **`dispatch` 表补充轻量字段**（可选，用于精确路由审计与评分卡）：
   - `pool`（text nullable，记录本次派工命中的逻辑池名）
   - `effort`（text nullable，记录 `low/medium/high`）
   - `role`（text nullable，如 `backend` / `frontend` / `jobs` / `qa` / `general`）
   - `route_reason`（text nullable，路由决策依据摘要）

> 兼容保证：旧 `dispatch` 行新增列为 `NULL`，评分卡按 `tool + model` 自动回推池名，历史数据零丢失。

### 3.2 多池治理与智能路由引擎（`server/src/ap/routing.py`）

- **默认池策略（按用户确认定死）**：
  - 四个池（`antigravity:gemini`、`antigravity:claude/gpt`、`claude`、`codex`）**默认全部开启（`paused = False`）**。
  - **统一下限 `5%`**：任意生效窗口剩余百分比 `< min_remaining_pct`（默认 `5%`，即 `used > 95%`）视为不可用并拦截派工；当某池配置 `window_policy = "weekly_only"` 时仅校验周窗口。
  - 查不到额度的池仍默认拒派（保留现有安全底线，用户明确同意时方可通过 `--skip-quota "原话"` 豁免）。
- **智能选池算法（`pace` 均衡策略，借鉴 `agent_brief_routing.py` 并去除来源项目耦合）**：
  - 输入：`task`（含 `risk`、历史实现 `family`）、`kind`（实现/返修/审查）、可选 `role`、实时 `monitor.quota`（含各窗口 `used`、`resetsAt`）、`pool_policy`、默认模型目录（内置可覆盖配置，拦截禁用模型；`medium/high` 风险禁止自动选用轻量小模型）。
  - 过滤：排除 `paused=True`、低于 `min_remaining_pct`（5%）、查不到额度的池；若 `kind == "审查"` 且任务为 `high`（或显式 `--heterogeneous`），**硬过滤掉实现者已使用的模型家族（`family`）**。
  - 排序：
    1. 临期消化优先：周重置剩余 `<= 48h` 且剩余 `>= 15%` 的池获得优先级加成，避免浪费即将重置的额度；
    2. 其余池按周进度松弛度（`elapsed_pct - used_pct`）降序均衡消耗，优先使用「相对时间进度消耗更慢」的池；
    3. 同等条件下尊重角色×风险的默认模型档位（`low → medium effort`，`medium/high → high effort`）。
- **新增命令与接口**：
  - `ap pool list`：展示全部池的启用/暂停态、剩余下限、窗口策略与实时余量。
  - `ap pool pause <pool> --reason "..."` / `ap pool resume <pool>`：动态冻结/解冻指定池，立即写入审计日志并阻断新派工。
  - `ap pool config <pool> [--min-remaining 5] [--window-policy all|weekly_only]`：按池调整阈值或窗口策略。
  - `ap route <task> [--review] [--role ...]`：只读试算，返回推荐的 `{agent, model, effort, pool, reason}` 与各候选池打分/拦截原因。
  - `ap dispatch <task> --auto [--review] [--role ...]`：自动调用路由引擎选定 `(agent, model, effort)` 后走既有派工流；手动指定 `--agent/--model` 时同样受 `paused` 与 `min_remaining_pct` 护栏约束。

### 3.3 主控单写租约与会话自检（`server/src/ap/lease.py`）

- **租约语义**：
  - 每个项目同一时间最多 1 个活跃主控租约（`expires_at > now`）。
  - 会话通过 HTTP 头 `X-AP-Session` 传自身会话标识（CLI 从环境变量 `AP_SESSION_ID` 读取，未设时按终端会话/本机文件稳定生成）。
  - **拦截范围**：仅拦截 `actor.kind == "agent"` 对目标项目的写操作（建/改任务、派工、退回、验收、关闭、归档、发起/批准部署）。**不拦截**看板用户操作（`actor.kind == "user"`）与已获签发令牌的运行中 Worker（`actor.kind == "worker"`）。
  - **平滑兼容**：当项目**当前无活跃租约**时，允许直接写入（不破坏既有单会话习惯与全部旧测试）；一旦有活跃租约，非持有者写入一律返回 `409 Refused`，提示 `ap claim <project> --takeover`；持有者每次写入自动续期。
- **新增命令**：
  - `ap claim <project> [--ttl 1800] [--takeover]`：申请或显式接管主控租约；接管时写入追加日志，旧会话立即降为只读，同时返回该项目当前 `head`、待办摘要与在途 Worker。
  - `ap unclaim <project>`：主动释放租约（避免与部署命令 `ap release <project> <env>` 冲突）。
  - `ap doctor [project]`：一站式主会话只读自检（服务/DB 健康、各项目配置是否需重确认、当前租约归属与本会话读写权限、失联/未登记 Worker、全部额度池余量与暂停态）。
- **看板同步**：
  - `GET /api/state` 增加 `poolPolicies` 与 `leases`；
  - `/session` 页展示各项目当前主控租约状态并支持用户一键释放；
  - `/workers` 页展示每个额度池的暂停/恢复切换按钮与下限配置。

---

## 4. Phase 2（P1）：评分卡指标 + 按域规则装配 + 分档验证与卫生棘轮

### 4.1 质量-效率-成本评分卡（`server/src/ap/scorecard.py`）

- **精确口径定义（严格对齐 [PRODUCT.md §5](PRODUCT.md)，杜绝假大空）**：
  - **可信完成率（North Star）** = 同时满足以下 4 项的已关闭任务数 ÷ 全部已关闭任务数：
    1. 全部验收标准均已通过 `ap accept` 绑定证据；
    2. 每次派工均有明确 `outcome`（非空）；
    3. 有非豁免审查通过记录（或低风险显式合理豁免单列透明展示）；
    4. 无紧急跳过门禁标记且 `usage` 已采集或写明缺失原因。
  - **首次通过率（First-Pass Rate）**：按任务维度统计首次实现派工即通过审查进入验收的比例（护栏线：总计 ≥ 73%、高风险 ≥ 63%）。
  - **单交付净 Token（Net Tokens / Delivery）**：对已关闭任务累加其所有派工的 `(usage.input + usage.output)`（**剔除 `usage.cached` 缓存命中读取**，区分总 Token 与净 Token），并单独列示 `usage_known / total_dispatches` 覆盖分母。
  - **耗时分位（P50 / P95）**：按 `ended_at - started_at` 精确计算（需在 `0009` 迁移或 `0008` 中为 `dispatch` 补充 `finished_at` 时间戳，彻底解决 Orca `worker-list` 无耗时的问题）。
- **输出入口**：
  - `ap scorecard [--project P] [--since-days N] [--markdown]`：返回北极星汇总 + `模型 × 池 × 类型 × 风险` 矩阵。
  - 看板 `/review` 页展示北极星卡片与模型对照表。

### 4.2 按改动域裁切的任务书规范装配（`config.py` + `workers.py`）

- 在 `project.yaml` 增加严格可选字段 `rules`：
  ```yaml
  rules:
    - match: ["server/**", "worker/src/**"]
      read: ["AGENTS.md#api", "docs/DESIGN.md"]
      notes: ["所有写接口必须走 POST /api/do/{name} 并补充失败用例"]
    - match: ["web/**"]
      read: ["AGENTS.md#frontend"]
      notes: ["新页面必须补齐 Playwright e2e 断言"]
  ```
- `workers.py:brief()` 生成任务书时，用 `task.scope` 匹配 `rules[*].match`，只注入命中的 `read` 与 `notes`（条数和字符数设上限，防止任务书膨胀）；未配置 `rules` 时 100% 沿用现有 `instructions`。
- 新增 `ap context <project>`：返回项目规范文件列表、当前摘要哈希（用于主会话感知规范变更）与可用 `rules` / `verify_profiles` 摘要。

### 4.3 按改动域/风险分档验证 + 内置卫生棘轮（`config.py` + `pipeline.py` + `hygiene.py`）

- **分档验证（`verify_profiles`）**：
  - 在 `project.yaml` 支持严格可选的 `verify_profiles`（不配时 100% 沿用现有 `verify` 列表；档位只能引用顶层 `verify` 已信任的步骤名）：
    ```yaml
    verify_profiles:
      docs_only:
        match: ["docs/**", "*.md"]
        steps: ["卫生检查"]
    ```
  - **防降级安全规则**：
    1. `task.risk == "high"` 时**强制跑 `default` 全量档**，不可降档；
    2. 实际 `git diff` 改动路径跨多个档位、或命中任意未匹配路径、或修改了 `test_files` 外共享配置时，**自动升级为 `default` 全量档**；
    3. `ap test <task> [--profile full]` 只允许人工显式升档，不允许降档；回执明确记录选档名称与升级原因。
- **内置卫生棘轮步骤（`use: hygiene`，`server/src/ap/hygiene.py`）**：
  - 可在任意项目的 `verify` 中以 `{ name: 卫生检查, use: hygiene, max_py_lines: 800, max_ui_lines: 600, check_links: true }` 启用。
  - **棘轮原则（Ratchet）**：仅对本次提交**新增或行数净增长**的文件校验行数上限，避免历史遗留大文件误伤无关任务；同步校验新增/修改 Markdown 的相对路径断链，并输出结构化计数进入 `<= 1 KB` 回执。

---

## 5. Phase 3（改造验收后）：优化 `agent-platform` 自身规范

待 Phase 1 与 Phase 2 全部代码、迁移与前后端测试通过后，再统一升级平台文档与规范（确保文档与代码 100% 一致，不写「计划态当现状」）：
1. **升级 [agent-platform/AGENTS.md](../AGENTS.md)**：
   - 顶部沉淀精简版 **`user_protocol` 四条协作红线**（复述目标与非目标、理顺边界与反问、精确专业术语、实证交付闭环）；
   - 更新工作流表纳入 `ap doctor / claim / pool / route / scorecard / context` 与 `ap dispatch --auto`；
   - 补充平台自身开发的分档测试命令与防膨胀约定。
2. **同步更新 [docs/DESIGN.md](DESIGN.md) 与 [README.md](../README.md)**：修正过时的「尚未实现」标记，补齐新能力入口。

---

## 6. 实施拆分、验证门禁与回退策略

### 实施波次与估算

| 波次 | 范围 | 预计改动文件 | 独立验收门禁 |
| --- | --- | --- | --- |
| **Phase 1A** | `0008` 迁移（`pool_policy`、`lease`、`dispatch` 新列与 `finished_at`）+ `routing.py` + `ap pool / route / dispatch --auto` | `db.py`, `migrations/0008_*.py`, `routing.py`, `workers.py`, `core.py`, `cli.py`, `tests/test_routing.py` | 临时 SQLite 正逆序迁移；`pytest` 覆盖全池默认开、5% 下限边界（4.9% 拒/5.0% 过）、`pause/resume`、`pace` 临期优先、高风险异构 QA 拦截 |
| **Phase 1B** | `lease.py` + `ap claim / release / doctor` + `/session` & `/workers` 看板交互 | `lease.py`, `api.py`, `core.py`, `cli.py`, `web/src/**`, `tests/test_lease.py`, `web/tests/**` | `pytest` 覆盖单写互斥、过期自动释放、显式 `--takeover`、用户/Worker 不受阻；`pnpm test && pnpm build && pnpm e2e` |
| **Phase 2A** | `scorecard.py` + `ap scorecard` + 看板北极星与模型评分卡 | `scorecard.py`, `core.py`, `cli.py`, `web/src/**`, `tests/test_scorecard.py` | 合成多任务/返修/实测 Token 夹具验证可信完成率、首过率、P50/P95、净 Token 分母准确性 |
| **Phase 2B** | `project.yaml` `rules` 按域装配 + `ap context` + `verify_profiles` 分档验证 + `hygiene.py` | `config.py`, `workers.py`, `pipeline.py`, `hygiene.py`, `tests/test_profiles_hygiene.py` | 正反例验证高风险强制全量、跨路径自动升档、棘轮仅拦新增膨胀、现有项目配置 0 破坏 |
| **Phase 3** | 优化 `agent-platform/AGENTS.md`、`docs/DESIGN.md`、`README.md` | 文档 | 链接与命令核对 + 全量回归（`pytest` + `pnpm test/build/e2e` + `cargo test`） |

### 失败模式与回退策略
- **数据库迁移回退**：`0008` 严格采用纯加法新表与可空列，升级前沿用 `agent-platform` 既有 SQLite 自动备份机制（`data/backups/`），异常时可直接执行 `alembic downgrade` 或恢复升级前 `.sqlite` 备份，历史任务/派工/发布记录零损失。
- **配置向后兼容**：`rules`、`verify_profiles`、`use: hygiene` 全部为可选字段；已导入项目无需任何改动即可继续运行，且修改 `project.yaml` 仍触发既有 `config_hash` 重确认保护。
- **池策略安全兜底**：若 `pool_policy` 未初始化或 Orca 额度读取失败，默认按 `min_remaining_pct = 5.0` 与「查不到额度即拒派」安全降级，不发生无保护裸跑。

---

## 7. 待确认细节（评审通过即开动 Phase 1）

1. **主控租约默认模式**：无活跃租约时放行（兼容单会话快速操作），有活跃租约时拦截其他会话写入——是否符合预期，还是希望任何写操作都必须先显式 `ap claim`？
2. **默认 `5%` 下限校验窗口**：对 `antigravity:gemini`、`antigravity:claude/gpt`、`claude`、`codex` 四个池，默认都同时校验 `5 小时` 和 `本周` 窗口（任一窗口剩余 `< 5%` 即停派，可通过 `ap pool config <pool> --window-policy weekly_only` 按需单独放开 5h），是否确认？
3. **实施组织方式**：由我在本仓库的独立分支上直接分批实现并用完整测试套件（`pytest` + `pnpm test/build/e2e`）实证交付，还是希望走多 Worker 派工？
