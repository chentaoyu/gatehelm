import type { Decision, Environment, LogEvent, Milestone, Project, Quota, Release, Task } from './model'

const now = Date.now()
const ago = (min: number) => now - min * 60_000
const inDays = (d: number) => now + d * 86_400_000

export const projects: Project[] = [
  { id: 'demo-report', name: '示例 · 日报服务', path: '~/demo/report', branch: 'main', trusted: true, mode: '半自动', paused: false, controller: 'Claude · 会话 A', doing: '等你确认邮件订阅的范围，同时跟进 PDF 导出', testCommand: 'pnpm test' },
  { id: 'demo-ui', name: '示例 · 组件站点', path: '~/demo/ui', branch: 'main', trusted: true, mode: '手动', paused: false, controller: 'Codex · 会话 B', doing: '核实失联的 Worker，并为表格任务找审查模型', testCommand: 'pnpm test' },
  { id: 'demo-new', name: '示例 · 刚导入', path: '~/demo/new', branch: 'main', trusted: false, mode: '手动', paused: false },
]

const pool = (name: string, week: number, fiveHour: number) => ({ name, windows: [{ name: '5 小时', used: fiveHour, resetsAt: now + 7_200_000 }, { name: '本周', used: week, resetsAt: inDays(3) }] })
export const quota: Quota = { pools: [pool('claude', 45, 12), pool('codex', 88, 41), pool('antigravity:gemini', 100, 0)], at: now }

export const selfChecks = [
  { name: '管理服务与数据库', state: 'pass', detail: '正常' },
  { name: '工具版本', state: 'pass', detail: 'MCP 与服务版本一致' },
  { name: '主控租约', state: 'pass', detail: '两个项目各有一个主会话' },
  { name: '未完成派工', state: 'pass', detail: '2 个执行中，已对账' },
  { name: '模型额度', state: 'warn', detail: 'Antigravity 周额度已用完，不参与派工' },
  { name: '示例 · 刚导入', state: 'block', detail: '还没有确认信任，不能派工' },
] as const

export const milestones: Milestone[] = [
  { id: 'R1', project: 'demo-report', name: '日报稳定可用', goal: '每天准时生成一份正确的日报。', target: inDays(-6), planned: 3, exit: [{ text: '连续 7 天准时生成', met: true }] },
  {
    id: 'R2', project: 'demo-report', name: '可导出、可追溯', goal: '日报能导出 PDF，每条内容都能查到来源。',
    nonGoals: '暂不做定时邮件投递，不回填历史来源。',
    designDoc: '1. 日报明细表新增 source_url 与 source_title 字段。\n2. 导出服务复用 headless 渲染，空日报返回明确提示而不落空文件。\n3. 线上版本 ID 绑定 R2 便于发布回溯。',
    plan: [
      { step: '补齐来源字段与迁移脚本', detail: '含正向与回滚索引测试', done: true },
      { step: '完成 PDF 导出与周末调度去重', detail: '覆盖空日报边界', done: false },
    ],
    target: inDays(3), planned: 3, exit: [{ text: '导出与页面内容一致', met: false }, { text: '每条内容显示来源', met: false }],
  },
  { id: 'R3', project: 'demo-report', name: '读者订阅', goal: '读者可以按天收到日报。', target: inDays(10), planned: 1, exit: [{ text: '订阅和退订都能完成', met: false }] },
  { id: 'U1', project: 'demo-ui', name: '操作顺畅', goal: '键盘可用，大表格不卡。', target: inDays(2), planned: 4, exit: [{ text: '一万行表格滚动流畅', met: false }, { text: '全程可用键盘完成搜索', met: false }] },
  { id: 'U2', project: 'demo-ui', name: '新版发布', goal: '文档与版本一致，新版本可以安装。', target: inDays(7), planned: 2, exit: [{ text: '全新环境可按文档安装', met: false }] },
]

const closed = (id: string, project: string, milestone: string, title: string, daysAgo: number, tokensUsed: number): Task => ({
  id, project, milestone, title, status: 'archived', risk: 'low', goal: title, nonGoals: '无', scope: ['src/**'], updatedAt: ago(daysAgo * 1440),
  criteria: [{ text: '自动测试覆盖', state: 'pass', evidence: `EV-${id}` }],
  dispatches: [{ id: `D-${id}`, kind: '实现', tool: 'Claude', model: '示例模型 B', family: 'claude', state: 'finished', action: '已交付', startedAt: ago(daysAgo * 1440 + 20), lastBeat: ago(daysAgo * 1440), minutes: 20, outcome: '通过', tokens: tokensUsed }],
  testReview: { by: 'QA', reviewedHash: 'ok', currentHash: 'ok' }, verified: { run: '历史记录', commit: 'f00d123' },
  findings: [], reviewExempt: '低风险小修', remainingRisk: '无已知风险。',
  evidence: [{ id: `EV-${id}`, command: 'pnpm test', exitCode: 0, commit: 'f00d123', seconds: 12 }],
  delivery: { branch: `task/${id}`, commit: 'f00d123', files: 3, merged: true, summary: title },
})

export const tasks: Task[] = [
  closed('RP-07', 'demo-report', 'R1', '修正日报时区', 9, 64_000),
  closed('RP-08', 'demo-report', 'R1', '失败后自动重试', 8, 91_000),
  closed('RP-06', 'demo-report', 'R2', '内容来源字段的展示设计', 4, 38_000),
  closed('UI-04', 'demo-ui', 'U1', '表格支持键盘选中', 2, 72_000),
  {
    id: 'UI-09', project: 'demo-ui', title: '发布新版本', status: 'ready', risk: 'high', milestone: 'U2',
    goal: '发布包含本轮改动的新版本。', nonGoals: '不自动推广。', scope: ['package.json', 'CHANGELOG.md'], updatedAt: ago(60),
    criteria: [{ text: '全新环境可以安装', state: 'pending' }], dispatches: [], findings: [], evidence: [], dependsOn: ['UI-05', 'UI-08'],
  },
  {
    id: 'RP-12', milestone: 'R2', project: 'demo-report', title: '日报支持导出 PDF', status: 'running', risk: 'medium',
    goal: '在日报页增加导出按钮，生成与页面内容一致的 PDF。', nonGoals: '不改日报内容和排版，不做定时发送。',
    scope: ['src/export/**', 'src/pages/report.tsx'], updatedAt: ago(1),
    criteria: [
      { text: '导出的 PDF 与页面条目数一致', state: 'pass', evidence: 'EV-31' },
      { text: '中文不出现缺字', state: 'pass', evidence: 'EV-32' },
      { text: '空日报给出提示，不生成空文件', state: 'pending' },
      { text: '导出失败可以重试', state: 'pending' },
    ],
    dispatches: [{ id: 'D-41', kind: '实现', tool: 'Codex', model: '示例模型 A', family: 'codex', state: 'running', action: '正在补空日报的提示', startedAt: ago(14), lastBeat: now, minutes: 14 }],
    testReview: { by: 'Claude · QA', reviewedHash: '77a', currentHash: '81e' },
    delivery: { branch: 'task/RP-12', commit: 'a1f39c2', files: 3, merged: false, summary: '导出按钮和 PDF 生成，空日报还在处理。' },
    findings: [], evidence: [
      { id: 'EV-31', command: 'pnpm test export-count', exitCode: 0, commit: 'a1f39c2', seconds: 11 },
      { id: 'EV-32', command: 'pnpm test export-font', exitCode: 0, commit: 'a1f39c2', seconds: 18 },
    ],
  },
  {
    id: 'RP-11', milestone: 'R2', project: 'demo-report', title: '修正周末日报重复生成', status: 'accept', risk: 'low',
    goal: '周末只生成一份日报。', nonGoals: '不清理历史重复数据。', scope: ['src/schedule.ts'], updatedAt: ago(9),
    criteria: [
      { text: '周六、周日各只生成一份', state: 'pass', evidence: 'EV-28' },
      { text: '工作日行为不变', state: 'pass', evidence: 'EV-29' },
    ],
    dispatches: [{ id: 'D-38', kind: '实现', tool: 'Claude', model: '示例模型 B', family: 'claude', state: 'finished', action: '已交付', startedAt: ago(40), lastBeat: ago(28), minutes: 12, outcome: '通过', tokens: 86_000 }],
    testReview: { by: 'Codex · QA', reviewedHash: '9c1', currentHash: '9c1' }, verified: { run: 'RUN-51', commit: '7c20be1' },
    delivery: { branch: 'task/RP-11', commit: '7c20be1', files: 2, merged: false, summary: '周末调度加了去重，工作日逻辑没有改动。' },
    findings: [], reviewExempt: '单文件小修，两条验收都有自动测试覆盖', remainingRisk: '历史重复数据仍在，需要时另建任务清理。',
    evidence: [
      { id: 'EV-28', command: 'pnpm test weekend', exitCode: 0, commit: '7c20be1', seconds: 6 },
      { id: 'EV-29', command: 'pnpm test weekday', exitCode: 0, commit: '7c20be1', seconds: 7 },
    ],
  },
  {
    id: 'RP-10', milestone: 'R2', project: 'demo-report', title: '日报表结构增加来源字段', status: 'accept', risk: 'high',
    goal: '记录每条内容的来源，便于追溯。', nonGoals: '不回填历史数据。', scope: ['migrations/**', 'src/store.ts'], updatedAt: ago(22),
    criteria: [
      { text: '新库和旧库都能升级', state: 'pass', evidence: 'EV-25' },
      { text: '回滚后旧版本可正常读取', state: 'pass' },
    ],
    dispatches: [
      { id: 'D-33', kind: '实现', tool: 'Codex', model: '示例模型 A', family: 'codex', state: 'finished', action: '已交付', startedAt: ago(95), lastBeat: ago(70), minutes: 25, outcome: '通过', tokens: 210_000 },
      { id: 'D-35', kind: '审查', tool: 'Codex', model: '示例模型 C', family: 'codex', state: 'finished', action: '已提交报告', startedAt: ago(60), lastBeat: ago(48), minutes: 12, outcome: '已核收', tokensMissing: '执行器没有返回用量' },
    ],
    testReview: { by: 'Codex · QA', reviewedHash: '4d7', currentHash: '4d7' }, verified: { run: 'RUN-44', commit: 'e90d4aa' },
    delivery: { branch: 'task/RP-10', commit: 'e90d4aa', files: 4, merged: false, summary: '新增来源字段和迁移脚本。' },
    findings: [{ text: '回滚脚本没有处理索引', blocking: true }],
    evidence: [{ id: 'EV-25', command: 'pnpm test migrate', exitCode: 0, commit: 'e90d4aa', seconds: 34 }],
  },
  {
    id: 'RP-13', milestone: 'R3', project: 'demo-report', title: '增加邮件订阅', status: 'clarify', risk: 'medium',
    goal: '让读者按天收到日报。', nonGoals: '待确认', scope: [], criteria: [], dispatches: [], findings: [], evidence: [], updatedAt: ago(5),
  },
  {
    id: 'UI-07', milestone: 'U1', project: 'demo-ui', title: '搜索框支持键盘操作', status: 'running', risk: 'low',
    goal: '不用鼠标也能完成搜索。', nonGoals: '不改搜索算法。', scope: ['src/search/**'], updatedAt: ago(2),
    criteria: [
      { text: '上下键切换结果', state: 'pass', evidence: 'EV-17' },
      { text: 'Esc 关闭并恢复焦点', state: 'pending' },
    ],
    dispatches: [{ id: 'D-22', kind: '实现', tool: 'Claude', model: '示例模型 B', family: 'claude', state: 'running', action: '正在处理焦点恢复', startedAt: ago(8), lastBeat: now, minutes: 8 }],
    findings: [], evidence: [{ id: 'EV-17', command: 'pnpm test search-keys', exitCode: 0, commit: '3be8810', seconds: 9 }],
  },
  {
    id: 'UI-06', milestone: 'U1', project: 'demo-ui', title: '表格滚动卡顿', status: 'review', risk: 'medium',
    goal: '一万行数据下滚动流畅。', nonGoals: '不改表格外观。', scope: ['src/table/**'], updatedAt: ago(17),
    criteria: [{ text: '滚动时没有明显掉帧', state: 'pass', evidence: 'EV-15' }],
    dispatches: [{ id: 'D-20', kind: '实现', tool: 'Codex', model: '示例模型 A', family: 'codex', state: 'finished', action: '等待审查', startedAt: ago(50), lastBeat: ago(17), minutes: 33, outcome: '通过', tokens: 174_000 }],
    testReview: { by: 'Claude · QA', reviewedHash: 'b20', currentHash: 'b20' },
    delivery: { branch: 'task/UI-06', commit: 'b77f015', files: 5, merged: false, summary: '改为只渲染可见的行。' },
    findings: [], evidence: [{ id: 'EV-15', command: 'pnpm bench table', exitCode: 0, commit: 'b77f015', seconds: 41 }],
  },
  {
    id: 'UI-08', milestone: 'U2', project: 'demo-ui', title: '更新安装说明', status: 'ready', risk: 'low',
    goal: '安装步骤与当前版本一致。', nonGoals: '不改其他文档。', scope: ['README.md'], updatedAt: ago(30),
    criteria: [{ text: '按说明能从零启动', state: 'pending' }], dispatches: [], findings: [], evidence: [],
  },
  {
    id: 'UI-05', milestone: 'U1', project: 'demo-ui', title: '升级图标库', status: 'blocked', risk: 'medium',
    goal: '升级到新版图标。', nonGoals: '不替换现有图标含义。', scope: ['src/icons/**'], updatedAt: ago(120),
    criteria: [{ text: '现有页面图标不缺失', state: 'fail' }], dispatches: [
      { id: 'D-15', kind: '实现', tool: 'Antigravity', model: '示例模型 D', family: 'antigravity', state: 'lost', action: '13 分钟没有心跳', startedAt: ago(140), lastBeat: ago(13), minutes: 7 },
    ], findings: [], evidence: [], blockedReason: 'Worker 失联，正在核实旧进程，没有自动重派。',
  },
  {
    id: 'RP-09', milestone: 'R1', project: 'demo-report', title: '日报标题过长时换行', status: 'archived', risk: 'low',
    goal: '长标题完整显示。', nonGoals: '不改字号。', scope: ['src/pages/report.tsx'], updatedAt: ago(1500),
    criteria: [{ text: '60 字标题不溢出', state: 'pass', evidence: 'EV-20' }],
    dispatches: [{ id: 'D-29', kind: '实现', tool: 'Claude', model: '示例模型 B', family: 'claude', state: 'finished', action: '已交付', startedAt: ago(1540), lastBeat: ago(1520), minutes: 9, outcome: '通过', tokens: 52_000 }],
    testReview: { by: 'QA', reviewedHash: 'ok', currentHash: 'ok' }, verified: { run: '历史记录', commit: '91d00fe' },
    delivery: { branch: 'task/RP-09', commit: '91d00fe', files: 1, merged: true, summary: '长标题自动换行。' },
    findings: [], reviewExempt: '纯样式改动', remainingRisk: '无已知风险。',
    evidence: [{ id: 'EV-20', command: 'pnpm test title-wrap', exitCode: 0, commit: '91d00fe', seconds: 5 }],
  },
]

export const environments: Environment[] = [
  { id: 'report-test', project: 'demo-report', name: '测试', production: false, url: 'http://127.0.0.1:9001', version: 'v1.4.2', commit: '5be2c10', deployedAt: ago(190), health: '正常' },
  { id: 'report-prod', project: 'demo-report', name: '生产', production: true, url: 'https://report.example.com', version: 'v1.4.1', commit: '91d00fe', deployedAt: ago(1300), health: '正常' },
  { id: 'ui-prod', project: 'demo-ui', name: '生产', production: true, url: 'https://ui.example.com', version: 'v1.9.0', commit: '20ac7f4', deployedAt: ago(20_000), health: '正常' },
]

export const releases: Release[] = [
  { id: 'REL-8', project: 'demo-report', env: 'report-prod', version: 'v1.4.2', commit: '5be2c10', tasks: ['RP-06'], status: '准备中', updatedAt: ago(35), rollbackTo: { version: 'v1.4.1', commit: '91d00fe' },
    checks: [{ name: '构建', state: 'pass', evidence: 'EV-41' }, { name: '测试环境运行正常', state: 'pass', evidence: 'EV-42' }, { name: '数据已备份', state: 'pass', evidence: 'EV-43' }] },
  { id: 'REL-5', project: 'demo-ui', env: 'ui-prod', version: 'v2.0.0', commit: '3be8810', tasks: ['UI-04', 'UI-05', 'UI-08'], status: '准备中', updatedAt: ago(90), rollbackTo: { version: 'v1.9.0', commit: '20ac7f4' },
    checks: [{ name: '构建', state: 'pass', evidence: 'EV-18' }, { name: '全新环境可以安装', state: 'pending' }] },
  { id: 'REL-7', project: 'demo-report', env: 'report-prod', version: 'v1.4.1', commit: '91d00fe', tasks: ['RP-07', 'RP-08', 'RP-09'], status: '已上线', updatedAt: ago(1300), rollbackTo: { version: 'v1.4.0', commit: 'c0b7712' },
    checks: [{ name: '构建', state: 'pass', evidence: 'EV-21' }, { name: '数据已备份', state: 'pass', evidence: 'EV-22' }] },
]

export const decisions: Decision[] = [
  { id: 'Q-5', project: 'demo-report', task: 'RP-13', question: '邮件订阅第一版要支持退订吗？', why: '没有退订会影响收件体验，但会增加一个页面。', options: ['支持退订', '先不支持'], recommended: '支持退订', createdAt: ago(5) },
  { id: 'Q-4', project: 'demo-ui', task: 'UI-08', question: '是否批准派工：更新安装说明？', why: '这个项目是手动模式，每次派工都要你批准。', options: ['批准派工', '暂不派工'], recommended: '批准派工', createdAt: ago(28) },
]

const raw: Omit<LogEvent, 'seq'>[] = [
  { time: ago(140), project: 'demo-ui', task: 'UI-05', category: 'Worker', source: 'observed', actor: '平台', text: '派工 D-15 已启动' },
  { time: ago(95), project: 'demo-report', task: 'RP-10', category: 'Worker', source: 'observed', actor: '平台', text: '派工 D-33 已启动' },
  { time: ago(70), project: 'demo-report', task: 'RP-10', category: '任务', source: 'observed', actor: '平台', text: '提交 e90d4aa，检查 migrate 通过，退出码 0' },
  { time: ago(48), project: 'demo-report', task: 'RP-10', category: '任务', source: 'claimed', actor: '审查 D-35', text: '发现 1 个阻断问题：回滚脚本没有处理索引' },
  { time: ago(45), project: 'demo-report', category: '管理', source: 'observed', actor: '平台', text: '主会话自检完成：4 项通过，1 项提醒，1 项阻塞' },
  { time: ago(28), project: 'demo-report', task: 'RP-11', category: '任务', source: 'observed', actor: '平台', text: '检查 weekend、weekday 通过，退出码 0' },
  { time: ago(17), project: 'demo-ui', task: 'UI-06', category: '任务', source: 'observed', actor: '平台', text: '进入待审查，等待可用的其他模型' },
  { time: ago(14), project: 'demo-report', task: 'RP-12', category: 'Worker', source: 'observed', actor: '平台', text: '派工 D-41 已启动，独立工作树已建立' },
  { time: ago(13), project: 'demo-ui', task: 'UI-05', category: '系统', source: 'observed', actor: '平台', text: 'D-15 心跳超时，标为失联，未自动重派' },
  { time: ago(9), project: 'demo-report', task: 'RP-11', category: '管理', source: 'claimed', actor: '主会话 A', text: '单文件小修，建议豁免审查' },
  { time: ago(5), project: 'demo-report', task: 'RP-13', category: '管理', source: 'claimed', actor: '主会话 A', text: '需求缺少退订规则，已向你提问' },
  { time: ago(2), project: 'demo-ui', task: 'UI-07', category: 'Worker', source: 'claimed', actor: 'Worker D-22', text: '上下键已完成，开始处理焦点恢复' },
  { time: ago(1), project: 'demo-report', task: 'RP-12', category: '任务', source: 'observed', actor: '平台', text: '检查 export-font 通过，退出码 0' },
]
export const events: LogEvent[] = raw.map((e, i) => ({ ...e, seq: i + 1 }))
