# 测试清单与准入规则

主会话自主交付，平台核对任务、审查、测试和发布证据。看板只读。
测试只保护这个承诺，不逐个验证函数，不为覆盖率写用例。文末清单共 64 条，保留原编号，参数组不单独计数。

## 准入规则

**所有项目只有主会话能设计和写入新增用例，交付时附清单，由其他模型家族的独立审查 Worker 逐条核对。Worker 不增加测试用例。**

- 新测试函数、新测试块、新参数组、新的子测试数据、在原有用例里加场景，都算增加用例。
- Worker 用工作目录外的临时脚本做正反验证，不提交脚本。交付摘要写命令、结果和建议长期保留的检查，由主会话决定是否设计新用例。
- 审查者可以建议补测试，但不能因为缺测试要求返修。
- 产品行为变了、原有断言不再成立时，Worker 在交付摘要里说明是哪一条、为什么，由主会话修改。

### 所有项目的用例清单

主会话逐项填写清单。每项除了 `case`（相对路径和用例名）必须回答以下五个问题，答不全不提交。

| 字段 | 必答问题 |
| --- | --- |
| `rule` | 保护哪条规则？ |
| `impact` | 规则被破坏会造成什么实际后果？ |
| `gap` | 最接近的已有用例是哪一条，为什么发现不了？ |
| `merge` | 能否并入现有用例？ |
| `mutation` | 怎样故意改坏实现，证明检查会失败？ |

清单是非空 UTF-8 JSON 数组（最多 32000 字），每项含上述六个非空字符串。普通用例写 `相对路径::用例名`，Python 方法写 `路径::类名::方法名`，参数组及子测试追加 `::param[值]` 或 `::subTest[描述]`，重复数据逐项列出。以交付回执中的标识为准。平台托管的路径相对于项目测试目录。无法静态识别的场景也要列出，注明所在用例和场景，供 QA 人工比对。

### 交付与审查

1. 主会话在任务允许范围内写入新用例。已有交付时先退回，按原派工规则用 `--manual` 建立工作目录，注明实际使用的模型。Gatehelm 自身新增用例时同步更新本页清单。
2. 先写用例后交实现 Worker 时，提交后由主会话运行专用交接动作：`ap handoff 任务 --cases-file 清单.json --summary … --seen 摘要`。交接校验合法状态、完整清单和当前要求版本，保留清单并把任务回到就绪态，不计返修；同提交、同清单、同要求版本重复执行幂等。之后用 `ap dispatch 任务 --auto` 派首次实现 Worker，任务书会自动附带已登记清单，Worker 交付时自动沿用该清单。
3. 若由主会话直接交付等待独立审查，提交后运行 `ap submit 任务 --cases-file 清单.json --summary … --no-tokens 原因`。清单随交付记录保存。退回和重新派工后，只要新增用例仍在原清单内，任何身份交付都自动沿用。清单外的新增用例会被拒绝。Worker 不能调用 `ap handoff` 或附清单，应移除新增用例，把建议写进交付说明。
4. 平台对照任务基线，跨文件匹配同名用例，参数组和子测试只看数量增量。剩余新名字多于消失的旧名字时，列出新增的文件和名字。新名字不多于消失的旧名字时，交给 QA 核对两边的名字。托管测试目录会扣除同项目其他任务已登记的新增用例。
5. 附清单的交付必须由平台派出其他模型家族的独立审查 Worker，逐项核对实现、清单和临时验证，不能豁免。改名、移动、合并、删除及因规则变化调整已有用例都要核对。动态写法按文件和行号人工核对，旧用例内有没有新场景也要查。功能不达标、破坏原有测试或清单外新增用例须返修。
6. 审查通过后运行正式测试。有计数时回执展示本次 `executed` 和本任务上次正式运行的 `previousExecuted`（总数减去跳过数）。数量变化不影响验收，原有测试报告门禁仍然生效。

在支持新规则的 macOS 安装版中，闸舵自身项目的普通交付（包括高风险）可由平台派同家族、同型号的新独立会话审查，自动选派优先考虑合格的其他家族。交付含新增用例清单时，仍按第 5 项派审。安装版生效条件和迁移专项要求见[审查规则](DESIGN.md#审查规则)。

## 什么时候跑

| 场景 | 跑什么 |
| --- | --- |
| 写代码时定位问题 | 只跑相关文件或单条用例 |
| 提交后试跑 | `ap test 任务 --trial --wait` |
| 正式测试、集成验证 | 全套。看板用例在 WebKit（App 同款内核）的默认窗口尺寸下跑 |
| 发布前 | 全套，加上看板用例在 WebKit 的默认和最小窗口尺寸下各跑一遍：`pnpm --dir web run e2e:full` |

实际跑哪些步骤由项目配置决定，试跑不算正式证据。全套由平台执行，下面的命令只用于定位问题：

```sh
cd server && uv run --frozen pytest tests/test_merge.py    # 一个文件
cd server && uv run --frozen pytest -k 用例名               # 一条用例
pnpm --dir web test                                         # 关闭门禁
pnpm --dir web run e2e:critical --grep 断线                 # 一条看板用例
cargo test --manifest-path app/src-tauri/Cargo.toml         # 桌面 App
```

发布用例使用本机 Docker，Docker 没有运行时会跳过并写明原因，这时的结果不能当作发布已验证。首次运行要联网拉取 `nginx:alpine`。Kubernetes 用替身命令，不连接真实集群。

桌面 App 的通知筛选规则有用例，但发送通知的那几行要在真实窗口里才会执行，没有自动检查，改动后需手动确认。

更新用例只在 macOS 上运行，用模拟的 App 和本机下载源，其他系统会跳过。真实安装包和桌面窗口没有自动检查，发布前需在真机上更新一次。

检查私有数据的用例只认通用写法：本机用户目录、内网网段、不在公开名单里的网址。其他私有词可在本机设置环境变量 `GATEHELM_PRIVATE_PATTERN`（正则）检查，流水线里不生效。

## 编写规则

1. 从用户能看到的入口操作：命令行、接口、页面。只有需要穷举的纯规则（如范围重叠）和难以触发的故障，才直接调用函数或改测试库里的记录。
2. 先证明正常情况能通过，再逐个去掉条件，确认被拒绝，而且没有留下副作用。
3. 等待明确的结果并设上限，不自动重试。只有证明“某件事没有发生”时才用固定等待，并写明原因。跳过也要写明原因。
4. 不依赖外网、执行顺序或其他用例留下的内容。每条用例使用独立的临时目录和端口，结束时清理。
5. 新写或修改的用例，要故意改坏它保护的代码，确认它会失败。

## 清单

| 编号 | 类别 | 保护的行为 | 文件 |
| --- | --- | --- | --- |
| 1 | 身份与隔离 | 看板只读，任何写请求都被拒绝且不留下改动；会话自报的名称不能冒充用户 | [test_gates.py](../server/tests/test_gates.py) |
| 2 | 证据真实 | 主会话独立完成高风险任务，从派工到合入主线；一条命令收尾时缺审查或测试失败就停下，再次运行接着做、不重复测试；要求改过后，旧审查和旧测试都不能再用，重新审查能看到改动前后 | [test_gates.py](../server/tests/test_gates.py) |
| 8 | 身份与隔离 | Worker 只能操作自己的任务和角色，不能派工、修订、取消、关闭、合入或回答问题；失效令牌、伪造来源被拒 | [test_gates.py](../server/tests/test_gates.py) |
| 9 | 身份与隔离 | 只有持租会话能写；遍历受租约保护的项目写命令；过期和接管正确 | [test_gates.py](../server/tests/test_gates.py) |
| 10 | 证据真实 | 从导入到关闭走完整流程，缺任何一项证据都不能关闭 | [test_gates.py](../server/tests/test_gates.py) |
| 11 | 证据真实 | 提交或测试改变后旧证据失效；配置改变后，新的正式测试不复用旧结果（之前已通过的运行仍可用于关闭）；试跑永远不算正式证据 | [test_gates.py](../server/tests/test_gates.py) |
| 12 | 证据真实 | 没有测试、全部跳过、失败、超时，都判为不通过 | [test_gates.py](../server/tests/test_gates.py) |
| 13 | 证据真实 | 不能自己审自己；普通项目的高风险交付须跨模型家族审查；返修清空旧证据 | [test_gates.py](../server/tests/test_gates.py) |
| 14 | 证据真实 | 精简检查不能冒充全套，跨环境复用结果要求内容完全一致 | [test_gates.py](../server/tests/test_gates.py) |
| 15 | 范围与隔离 | 范围重叠的任务不能同时进行，判断与 Git 的匹配规则一致 | [test_gates.py](../server/tests/test_gates.py) |
| 16 | 范围与隔离 | 超范围的改动不能交付，并入主线带来的别人的改动不算；审查者不能改代码 | [test_gates.py](../server/tests/test_gates.py) |
| 17 | 执行可靠 | 执行中强杀服务后重启：继续执行，做完的不重复，不能重复的停下 | [test_execution.py](../server/tests/test_execution.py) |
| 18 | 执行可靠 | 取消和超时会停掉全部子进程，不留残余，也不误杀别的进程 | [test_execution.py](../server/tests/test_execution.py) |
| 19 | 执行可靠 | 排队上限、优先级、旧试跑取消正确；异常时释放名额 | [test_execution.py](../server/tests/test_execution.py) |
| 20 | 执行可靠 | Worker 启动失败或失联只报告一次，不重复派工；确认任务没送达时只自动重试一次 | [test_execution.py](../server/tests/test_execution.py) |
| 21 | 合入 | 核对集成提交、任务、主线、分支和暂停状态，跳过验证须说明原因并留痕，重复合入无副作用 | [test_merge.py](../server/tests/test_merge.py) |
| 22 | 合入 | 冲突或中途崩溃后仓库完好，不覆盖用户本地文件；同时合入多次只写入一次 | [test_merge.py](../server/tests/test_merge.py) |
| 58 | 合入 | 合入前先构建受影响的服务，构建失败不能合入；补齐发布要求的测试，发布时直接复用；一次性标签用完即删 | [test_merge.py](../server/tests/test_merge.py) |
| 23 | 发布 | 先测试环境再生产，用同一份构建；健康检查失败自动退回 | [test_release.py](../server/tests/test_release.py) |
| 24 | 发布 | 部署中途崩溃能继续；已完成的迁移不重复执行，显式配置的备份失败时不动现网 | [test_release.py](../server/tests/test_release.py) |
| 25 | 发布 | 拒绝未知环境、未完成任务、未验证提交、缺少迁移审查或回退条件、暂停期间部署。默认不备份，破坏性不可逆迁移须先问备份 | [test_release.py](../server/tests/test_release.py) |
| 26 | 发布 | Compose 与 K8s 只更新有改动的服务，不碰未登记的服务 | [test_release.py](../server/tests/test_release.py) |
| 27 | 发布 | 版本号不重复，失败和取消的版本可回收；已退回的版本号只能用同一提交、明确指定后重发 | [test_release.py](../server/tests/test_release.py) |
| 28 | 数据与隐私 | 从最早的数据库逐级升级，原有数据不变；写入失败整体回滚 | [test_data.py](../server/tests/test_data.py) |
| 29 | 数据与隐私 | 回执、日志、Pod 日志和环境变量里的密钥都被遮盖 | [test_data.py](../server/tests/test_data.py) |
| 30 | 数据与隐私 | 写入客户端全局规则时只改指定客户端的受管区块，先备份，标记损坏时整批拒绝 | [test_data.py](../server/tests/test_data.py) |
| 31 | 数据与隐私 | 仓库里没有私有域名、内网地址和本机路径 | [test_data.py](../server/tests/test_data.py) |
| 54 | 发布 | 同步版本号时只改发布要提交的文件，缺一处就整体不改 | [test_data.py](../server/tests/test_data.py) |
| 63 | 身份与隔离 | 源码默认用独立的调试数据和端口，与安装版互不影响，不覆盖全局命令；明确指定目录和端口时照办 | [test_data.py](../server/tests/test_data.py) |
| 59 | 发布 | 公开发布只带已提交的文件，不带内部说明和私有内容；预演不写远端；短暂断网只重试当前步骤，中断后续发不重复、不混用两次构建的附件；撤下后恢复上一版 | [test_publish.py](../server/tests/test_publish.py) |
| 32 | 协作 | 额度不足、模型停用时拒绝派工，普通项目的高风险审查自动避开同一模型家族 | [test_coordination.py](../server/tests/test_coordination.py) |
| 33 | 协作 | 任务书完整带上目标、范围和裁决，过长明确拒绝，不截断 | [test_coordination.py](../server/tests/test_coordination.py) |
| 34 | 协作 | 换会话接班能拿到完整进度和自主交付规则 | [test_coordination.py](../server/tests/test_coordination.py) |
| 35 | 协作 | 配置改动后必须重新确认信任；错误配置和危险路径被拒 | [test_coordination.py](../server/tests/test_coordination.py) |
| 36 | 协作 | 导入常见类型的项目能得到可运行的配置，过程中不执行仓库代码 | [test_coordination.py](../server/tests/test_coordination.py) |
| 37 | 协作 | 关注清单列出失联、连续失败和未完成发布，解决后移除；主会话待办另列，包括待集成、待部署和计划下一步 | [test_coordination.py](../server/tests/test_coordination.py) |
| 60 | 协作 | 用户报告的问题，上线后按原操作复验通过才算解决；复验失败会重新打开主题并计入一次解决率，新任务、退回使旧结论失效 | [test_coordination.py](../server/tests/test_coordination.py) |
| 61 | 证据真实 | 标了界面、接口、数据的标准，缺当前提交的对应附件就不能交付、通过审查或关闭；提交变了旧附件作废，附件跟着标准走，文本密钥已遮盖 | [test_gates.py](../server/tests/test_gates.py) |
| 38 | 协作 | 用量和绩效数字正确，读不到时说明原因 | [test_coordination.py](../server/tests/test_coordination.py) |
| 39 | 协作 | 文件超限和文档断链只拦新增，不拦历史 | [test_coordination.py](../server/tests/test_coordination.py) |
| 40 | 协作 | 安装与更新失败时保留旧版本 | [test_coordination.py](../server/tests/test_coordination.py) |
| 53 | 协作 | 汇报不漏不重；回看不移动位置；Worker 和没有租约的会话不能登记；密钥和本机目录被遮盖，文件名保留 | [test_coordination.py](../server/tests/test_coordination.py) |
| 55 | 更新 | 安装版更新失败时程序和数据一起退回旧版，不用以前留下的副本；下载卡住会断开重试，一直卡住就放弃；成功后版本一致、数据不变 | [test_update.py](../server/tests/test_update.py) |
| 56 | 更新 | 更新进程被强杀后，下次启动恢复旧版和数据 | [test_update.py](../server/tests/test_update.py) |
| 57 | 更新 | 有工作在进行、源码运行、看板和 Worker 都不能更新；下载后再查一次；重复执行不会更新两次 | [test_update.py](../server/tests/test_update.py) |
| 62 | 更新 | App 空闲时自己更新：流水线、集成、部署在跑就等，Worker 和其他主会话不用停，它们的命令在更新期间等待后成功；坏版本退回后不反复重试 | [test_update.py](../server/tests/test_update.py) |
| 64 | 更新 | 查询新版很慢时仍能查到，连不上时不影响当前服务；每次自动检查的时间、结果和原因都能查到 | [test_update.py](../server/tests/test_update.py) |
| 41 | 看板 | 每个页面在 App 默认和最小窗口都能打开、不溢出、深浅主题可读 | [board.e2e.ts](../web/tests/board.e2e.ts) |
| 42 | 看板 | 证据不齐时如实列出缺项，齐了不再提示 | [gate.test.ts](../web/tests/gate.test.ts) |
| 43 | 看板 | 看板只读，点遍所有按钮也不发写请求 | [board.e2e.ts](../web/tests/board.e2e.ts) |
| 44 | 看板 | 发布详情如实显示迁移、缺少的条件和能否退回 | [board.e2e.ts](../web/tests/board.e2e.ts) |
| 45 | 看板 | 需要关注的事如实列出，解决后消失 | [board.e2e.ts](../web/tests/board.e2e.ts) |
| 46 | 看板 | 断线、请求失败和迟到的旧响应，都不会显示成成功或盖住新数据；恢复后服务换了新版才自动载入新页面 | [board.e2e.ts](../web/tests/board.e2e.ts) |
| 47 | 看板 | 跳过验证、未知环境、失败和排队都如实显示 | [board.e2e.ts](../web/tests/board.e2e.ts) |
| 48 | 看板 | 实时日志能看，颜色代码去掉 | [board.e2e.ts](../web/tests/board.e2e.ts) |
| 50 | 看板 | 键盘和中文输入法操作正常 | [board.e2e.ts](../web/tests/board.e2e.ts) |
| 51 | 桌面 App | 首次启动和升级只安装一次，不覆盖已有命令 | [main.rs](../app/src-tauri/src/main.rs) |
| 52 | 桌面 App | 只通知新事项，只能打开看板内的页面 | [inbox.rs](../app/src-tauri/src/inbox.rs) |
| 65 | 桌面 App | 查询新版失败后很快重试，连续失败逐步拉长到 10 分钟，查到后恢复正常间隔 | [update.rs](../app/src-tauri/src/update.rs) |
| 66 | 看板 | 没有需求时首页带新用户走三步，按实际环境和项目打勾，读不到环境不打勾，复制的提示词与 README、官网一致，有需求后消失 | [board.e2e.ts](../web/tests/board.e2e.ts) |
| 67 | 协作 | 没有项目或没有需求时，`ap next` 依次给出写入规则、导入、确认信任、立项，不只回“没有待办” | [test_coordination.py](../server/tests/test_coordination.py) |
| 68 | 协作 | 停服前因断网或中断失败的自动更新，下次检查接着试；安装包有问题的不反复下载 | [test_update.py](../server/tests/test_update.py) |
| 69 | 协作 | 更新走保存的代理查询和下载，代理没开就直连；不合格的地址不保存；终端已有的代理优先，密码不进更新记录；代理不传给平台服务 | [test_update.py](../server/tests/test_update.py) |
| 70 | 数据与隐私 | 同一份项目配置只解析一次，每个调用方拿到的互不影响；内容一变立即按新的读，无效配置每次照旧报错 | [test_data.py](../server/tests/test_data.py) |
