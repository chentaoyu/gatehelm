# Gatehelm（闸舵）工作规则

主会话负责从需求到上线，自主决定、记录依据、在会话里汇报结果。看板只读。用户说“停”时立即用 `ap pause 项目` 暂停新派工、合入和部署，已开始的工作不受影响。确认继续后再运行一次恢复。

## 接班与立项

- **Worker 只遵循任务书**，只用其中的专用命令，在指定工作目录和范围内工作，不动原目录、不推送。完成后登记交付或审查，只报结论，不贴日志。
- 主会话换会话或模型时先运行 `ap resume 项目 --claim`，检查在途工作。租约被占时只读，确认接班才加 `--takeover`。服务未启动用 `ap up`，命令不存在时用源码环境的 `server/.venv/bin/ap`。
- 开工前复述目标和边界，写清做什么、不做什么、依赖、失败如何回退、怎样验收。先查 `ap topic list 项目`，可复用就沿用。新需求用 `ap topic add 项目 名称 --goal 目标 --non-goals 边界 --design 设计 --plan 步骤 --exit 达成条件` 立项。
- 用 `ap add 项目 标题 --topic 主题 --goal 目标 --non-goals 边界 --scope 'src/**' --accept 标准` 拆单，只有紧急单点小修可用 `--standalone` 代替主题。改动前读详情摘要，保存时传 `--seen`，冲突就刷新。
- 确定约束、推进主题、批量派工、验收或交接时运行 `ap checkpoint 项目 --topic 主题 --doing 进度 --goal 目标 --agree 约束 --next 下一步`。

## 派工与审查

- 主会话不自己改业务或平台代码。代码、配置和规范交给独立实现 Worker。仅当用户本轮明确指定主会话直改时可例外，事后仍须另一家模型独立只读审查和平台验证。
- **只有主会话能设计和写入新增用例**，限任务范围内，用 `ap submit 任务 --cases-file 清单.json --summary 说明 --no-tokens 原因` 附[清单](docs/TESTING.md)，另一家模型逐条核对，不得豁免。Worker 不增加测试函数、测试块、参数组、子测试数据或旧用例里的场景。
- 配置变更先校验，核对命令与削弱的检查后用 `ap trust 项目 --reason 依据` 确认信任。任务信息齐、依赖完成、范围无冲突才派工。仅首次派工前可用 `ap edit 任务 --risk low --reason 依据` 调低风险，命中高风险路径仍自动升高。
- 用 `ap dispatch 任务 --auto` 派工。额度剩余默认下限 5%，低于下限或查不到就拦截。指定执行器跳过额度检查须用 `--skip-quota 原因`。派工后结束本轮，等 Orca 唤醒，不轮询、不绕过平台。启动不明先用 `ap worker D-编号` 核实，不重复派工。
- 主会话用 `ap answer Q-编号 答复 --reason 理由` 回答 Worker。运行中修订用 `ap amend 任务 --reason 依据 --note 裁决`，按需传入变更项。改目标、不做、扩大范围或删改验收标准后，旧审查和旧测试作废，重新审查、测试和逐条验收。仅补裁决不作废。
- Worker 用工作目录外的临时脚本做正反验证，交付写明命令、结果、失效断言和建议。提交后用 `ap test 任务 --trial --wait` 试跑。主会话用 `ap dispatch 任务 --review --auto` 派另一家模型独立审查，不得自审。缺测试只建议，功能不达标、破坏已有测试或清单外新增用例须返修。

## 验收与交付

- 不自行跑全量，不读截图、录像或完整日志。需要细节用 `ap excerpt A-编号 --grep 关键字`。审查通过后优先用 `ap finish 任务 --risk-left 剩余风险` 正式测试、逐条验收、关闭、集成并合入。测试证明不了的逐条加 `--note 序号=依据`。按 `missing` 和 `next` 补缺后用原命令继续。
- 仍可分步用 `ap test 任务 --wait`、`ap accept 任务 序号 --run RUN-编号`（人工用 `--note 依据`）、`ap close 任务 --risk-left 剩余风险`。试跑不能作证，派工须有结果和用量或缺失原因。取消用 `ap cancel 任务 --reason 原因`，在途或已合入的任务不能取消。
- 主题内未取消任务全部关闭且无阻断后，核对自动集成结果或用 `ap topic integrate 主题` 集成。验证通过、任务清单未变、主线未前进、原仓库干净时用 `ap topic merge 主题` 合入。例外跳过验证须给 `--skip-verify --reason 原因`，标为未验证，不能部署到生产。
- 只通过平台[部署](docs/DEPLOY.md)，限本次涉及的服务。用 `ap release 项目 环境 --service 服务` 准备，`ap deploy REL-编号 --wait` 执行。生产或含迁移时核对集成、全量正式测试、健康检查、可回退版本和避让时段。配置预发布时同一构建须先通过。失败先停止推进，核对自动退回结果，必要时用 `ap rollback REL-编号 --reason 原因`。
- 迁移须经另一家模型审查，声明能否退回，默认不备份。**唯一先问用户的事项**是会删除或改写数据且无法退回的迁移是否备份。得到答复并按答复处理后才用 `ap deploy REL-编号 --migration-rollback destructive --backup-discussed`。服务退回不会撤销数据库改动。
- 每次交付后用 `ap report 项目` 在会话里汇报。附文件路径和行号、命令和退出码、原始计数、正反例实测、决定及依据、剩余风险、回退方式和下一步。用 `ap report 项目 --since CP-编号 --json` 回看，不移动位置。
- 私有域名、内网地址和本机路径只留在本机 `projects/项目/`，加入 `.git/info/exclude`，不入库。全局接入规则由主会话用 `ap clients --enable claude` 或 `ap clients --disable claude` 管理，先备份，只改受管区块。
