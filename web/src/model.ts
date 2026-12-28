export type Status =
  | 'clarify' | 'ready' | 'running' | 'review' | 'accept'
  | 'done' | 'archived' | 'blocked' | 'cancelled'
export type Risk = 'low' | 'medium' | 'high'
/** observed：平台采集；claimed：Agent 自述；user：用户操作 */
export type Source = 'observed' | 'claimed' | 'user'
export type Category = '管理' | '任务' | 'Worker' | '系统'

export interface Criterion { text: string; state: 'pending' | 'pass' | 'fail'; evidence?: string }
export interface Dispatch {
  id: string; kind: '实现' | '审查' | '返修'; tool: string; model: string; family: string
  pool?: string; effort?: string; role?: string; routeReason?: string; finishedAt?: number
  state: 'running' | 'finished' | 'lost'; action: string; startedAt: number; lastBeat: number
  minutes: number; outcome?: '通过' | '需返修' | '已核收' | '未交付' | '未启动'; tokens?: number; tokensMissing?: string
  /** 平台从会话文件读到的明细。没有时 tokens 是 Agent 自述 */
  usage?: { input: number; cached: number; output: number; calls: number; models: string[] }
}
/** 各额度池。at 为最近一次查到的时间，error 为最近一次失败的原因 */
export interface Quota { pools: { name: string; windows: { name: string; used: number; resetsAt?: number }[] }[]; at: number; error?: string | null }
export interface PoolPolicy {
  pool: string; paused: boolean; pauseReason?: string | null; minRemainingPct: number
  windowPolicy: 'all' | 'weekly_only'; available: boolean; reason?: string | null
  maxUsedPct?: number | null; minRemaining?: number | null; weeklyRemaining?: number | null
  expiryBoost?: boolean
}
export interface Lease {
  project: string; sessionId: string; actor: string; acquiredAt: number
  expiresAt: number; lastSeenAt: number; active: boolean; head?: string | null
}
export interface Checkpoint {
  id: string; project: string; sessionId: string; actor: string
  goal: string; doing: string; agreements: string[]; nextAction: string; notes: string; createdAt: number
}
export interface DoctorCheck { name: string; state: 'pass' | 'warn' | 'block'; detail: string }
export interface ModelEntry {
  agent: string; model: string; pool: string; family: string; label: string
  efforts: string[]; available: boolean; disabled: boolean; small: boolean; updatedAt: number
}
export interface PoolEffectiveModels {
  pool: string
  lead: { agent: string; model: string; effort: string; source: 'pin' | 'catalog' | 'fallback' }
  sub: { agent: string; model: string; effort: string; source: 'pin' | 'catalog' | 'fallback' }
}
export interface ModelCatalogState {
  effective: PoolEffectiveModels[]; items: ModelEntry[]; count: number; updatedAt: number; error?: string | null
}
export interface ScorecardRow {
  model: string; family: string; pool: string; kind: string; risk: Risk
  attempts: number; firstEvaluated: number; firstPass: number; firstPassRate: number | null
  reworkCount: number; incompleteCount: number; deliveries: number
  durationP50s: number | null; durationP95s: number | null
  netTokens: number; totalTokens: number
  netTokensPerDelivery: number | null; totalTokensPerDelivery: number | null
  usageKnown: number; usageMissing: number
}
export interface Scorecard {
  project?: string | null; sinceDays?: number | null
  coordinator?: {
    netTokens: number | null; cachedTokens: number | null; calls: number | null
    avgContext: number | null; netShare: number | null; unknownSessions: number; reason: string | null
  }
  northStar: {
    closedTasks: number; trustedClosedTasks: number; trustedCompletionRate: number | null
    finishedDispatches: number; outcomeRecorded: number; dispatchOutcomeRate: number | null
    usageCovered: number; usageCoverageRate: number | null
  }
  rows: ScorecardRow[]
}
export const QUOTA_LIMIT = 99
export interface Finding { text: string; blocking: boolean; resolution?: string }
export interface Evidence { id: string; command: string; exitCode: number; commit: string; seconds: number }
export interface Task {
  cancelledDependencies?: string[]
  id: string; project: string; title: string; goal: string; nonGoals: string
  status: Status; risk: Risk; scope: string[]; criteria: Criterion[]; dispatches: Dispatch[]
  findings: Finding[]; reviewExempt?: string; evidence: Evidence[]; remainingRisk?: string
  dependsOn?: string[]; blockedReason?: string; updatedAt: number
  milestone?: string
  /** QA 对测试代码的查验。两个摘要不一致，说明查验后又改过 */
  testReview?: { by: string; reviewedHash: string; currentHash: string }
  /** 最近一次通过的验证流水线 */
  verified?: { run: string; commit: string }
  delivery?: { branch: string; commit: string; files: number; merged: boolean; summary: string }
}
export interface TopicPlanStep { step: string; detail: string; done: boolean }
export type IntegrationStatus = '合并中' | '验证中' | '待合入' | '已合入' | '合并冲突' | '验证失败' | '合入失败' | '已取消'
export interface TopicIntegration {
  id: string; topic: string; project: string; baseCommit: string; commit?: string | null
  tasks: string[]; branches: string[]; run?: string | null; status: IntegrationStatus
  conflicts: string[]; error?: string | null; release?: string | null
  mergedBy?: string | null; mergedAt?: number | null; createdAt: number; updatedAt: number
}
export const DEPLOY = {
  已上线: 'ok', 部分上线: 'accent', 已回退: 'warn', 本机已生效: 'ok', 已合入交付: 'ok',
  '已合入，待部署': 'warn', 部分合入: 'accent', 未合入: 'neutral', 无任务: 'neutral',
} satisfies Record<string, Tone>
export function deployLabel(dep: TopicDeploy) {
  return dep.state === '部分上线' ? `${dep.state} ${dep.liveTasks}/${dep.totalTasks}` : dep.state
}
export interface TopicDeploy {
  state: keyof typeof DEPLOY
  liveTasks: number; closedTasks: number; totalTasks: number
  latestVersion?: string | null; latestRelease?: string | null; deployedAt?: number | null
  releases: { id: string; version: string; env: string; status: ReleaseStatus; updatedAt: number }[]
}
export const topicStatuses = { draft: '草稿', active: '进行中', done: '已完成', archived: '已归档' }
export interface Milestone {
  id: string; project: string; name: string; goal: string; target: number
  /** 建立需求主题/里程碑时计划的任务数，用来显示范围变化 */
  planned: number
  exit: { text: string; met: boolean }[]
  slug?: string; nonGoals?: string; designDoc?: string; specPath?: string | null
  plan?: TopicPlanStep[]; status?: 'draft' | 'active' | 'done' | 'archived'
  autoDeploy?: boolean; targetEnv?: string | null
  integration?: TopicIntegration | null; integrations?: TopicIntegration[]
  deploy?: TopicDeploy
  checkpoints?: { id: string; actor: string; doing: string; nextAction: string; createdAt: number }[]
  createdAt?: number; updatedAt?: number
}
export interface LogEvent {
  seq: number; time: number; project: string; task?: string
  category: Category; source: Source; actor: string; text: string
}
export interface Decision {
  id: string; project: string; task?: string; question: string; why: string
  answer?: string; createdAt: number
}
export interface Project {
  id: string; name: string; path: string; branch: string; trusted: boolean; mode: '手动' | '半自动' | '自动'
  paused: boolean; controller?: string
  /** 主会话当前在做什么（自述） */
  doing?: string; testCommand?: string; configDiff?: string
  /** 交付形态与 project.yaml 原文；旧后台不返回。configError 为配置解析失败的原因 */
  deliveryMode?: DeliveryMode; configYaml?: string; configError?: string
}

export type DeliveryMode = 'merge_only' | 'local_service' | 'docker_compose' | 'kubernetes' | 'package_release' | 'custom_command'
export const DELIVERY: Record<DeliveryMode, string> = {
  merge_only: '仅合并',
  local_service: '本地服务',
  docker_compose: 'Docker 编排',
  kubernetes: 'K8s 集群',
  package_release: '发包发布',
  custom_command: '自定义命令',
}
/** 颜色含义：neutral 不强调，accent 进行中，ok 完成，warn 等待处理，bad 有问题 */
export type Tone = 'neutral' | 'accent' | 'ok' | 'warn' | 'bad'
export const STATUS: Record<Status, { label: string; tone: Tone }> = {
  clarify: { label: '待澄清', tone: 'neutral' },
  ready: { label: '就绪', tone: 'neutral' },
  running: { label: '执行中', tone: 'accent' },
  review: { label: '待审查', tone: 'neutral' },
  accept: { label: '待验收', tone: 'warn' },
  done: { label: '已完成', tone: 'ok' },
  archived: { label: '已归档', tone: 'neutral' },
  blocked: { label: '阻塞', tone: 'bad' },
  cancelled: { label: '已取消', tone: 'neutral' },
}
export const FLOW: Status[] = ['clarify', 'ready', 'running', 'review', 'accept', 'done']
export const COLUMNS: Status[] = ['blocked', ...FLOW]
export const RISK: Record<Risk, { label: string; tone: Tone }> = {
  low: { label: '低风险', tone: 'neutral' },
  medium: { label: '中风险', tone: 'neutral' },
  high: { label: '高风险', tone: 'bad' },
}
export const SOURCE: Record<Source, { label: string; hint: string; tone: Tone }> = {
  observed: { label: '实测', hint: '由平台直接采集', tone: 'ok' },
  claimed: { label: '自述', hint: 'Agent 自己说的，不能单独作为完成依据', tone: 'neutral' },
  user: { label: '用户', hint: '历史用户操作', tone: 'accent' },
}

/** 关闭门禁。返回缺少的内容，空数组表示可以关闭。 */
export function missingForClose(task: Task): string[] {
  const missing: string[] = []
  if (!task.criteria.length) missing.push('没有验收标准')
  for (const c of task.criteria) {
    if (c.state !== 'pass') missing.push(`验收未通过：${c.text}`)
    else if (!c.evidence) missing.push(`缺少证据：${c.text}`)
  }
  if (!task.dispatches.length) missing.push('没有派工记录')
  for (const d of task.dispatches) {
    if (!d.outcome) missing.push(`派工 ${d.id} 没有登记结果`)
    if (d.tokens === undefined && !d.tokensMissing) missing.push(`派工 ${d.id} 没有用量，也没写原因`)
  }
  if (!task.verified) missing.push('没有通过的验证流水线')
  else if (task.verified.commit !== task.delivery?.commit) missing.push('验证流水线跑的不是当前提交')
  const gap = reviewGap(task)
  if (gap) missing.push(gap)
  for (const f of task.findings) if (f.blocking && !f.resolution) missing.push(`阻断问题未处理：${f.text}`)
  if (!task.remainingRisk) missing.push('没有写明剩余风险')
  return missing
}

export function reviewGap(task: Task) {
  const builders = new Set(task.dispatches.filter((d) => d.kind !== '审查').map((d) => d.family))
  const reviews = task.dispatches.filter((d) => d.kind === '审查' && d.outcome === '已核收')
  if (task.risk === 'high') {
    if (!reviews.some((d) => !builders.has(d.family))) return '高风险任务缺少不同模型家族的审查'
  } else if (!reviews.length && !(task.risk === 'low' && task.reviewExempt)) {
    return task.risk === 'low' ? '没有审查，也没写豁免理由' : '缺少独立审查'
  }
}

/** 派工门禁。 */
export function missingForDispatch(task: Task, tasks: Task[], project?: Project): string[] {
  const missing: string[] = []
  if (!project?.trusted) missing.push('项目还没有确认信任')
  if (project?.paused) missing.push('项目已暂停派工')
  if (!task.criteria.length) missing.push('没有验收标准')
  if (!task.scope.length) missing.push('没有确定允许修改的范围')
  for (const id of task.dependsOn ?? []) {
    const d = tasks.find((t) => t.id === id)
    if (d?.status === 'cancelled') missing.push(`依赖已取消：${id} ${d.title}`)
    else if (!d || !isClosed(d)) missing.push(`依赖未完成：${id}${d ? ` ${d.title}` : ''}`)
  }
  return missing
}

export const isClosed = (t: Task) => t.status === 'done' || t.status === 'archived'

export type Health = '已达成' | '有阻塞' | '已逾期' | '进行中' | '未开始'
export const HEALTH: Record<Health, Tone> = { 已达成: 'ok', 有阻塞: 'bad', 已逾期: 'bad', 进行中: 'accent', 未开始: 'neutral' }
export function milestoneState(m: Milestone, all: Task[], now = Date.now()) {
  const tasks = all.filter((t) => t.milestone === m.id && t.status !== 'cancelled')
  const closed = tasks.filter(isClosed).length
  const unmet = m.exit.filter((e) => !e.met).length
  const blocked = tasks.filter((t) => t.status === 'blocked')
  const overdue = m.target > 0 && now > m.target
  const health: Health = tasks.length > 0 && closed === tasks.length && !unmet ? '已达成'
    : blocked.length ? '有阻塞' : overdue ? '已逾期'
    : tasks.some((t) => !['clarify', 'ready'].includes(t.status)) ? '进行中' : '未开始'
  return { tasks, closed, unmet, blocked, health, added: m.planned > 0 ? tasks.length - m.planned : 0 }
}

export interface Environment {
  id: string; project: string; name: string; production: boolean; url: string
  version: string; commit: string; deployedAt: number; health: '正常' | '检查中' | '异常' | '未检查'
  target?: string
  /** 以下由真实后台定时读取。services 为空表示还没有读到 */
  services?: Service[] | null; servicesAt?: number; servicesError?: string | null; head?: string
}
export type ServiceState = '正常' | '更新中' | '异常' | '已停止' | '未运行' | '未知'
export const SERVICE: Record<ServiceState, Tone> = { 正常: 'ok', 更新中: 'accent', 异常: 'bad', 已停止: 'neutral', 未运行: 'neutral', 未知: 'neutral' }
export interface Service {
  name: string; managed: boolean; state: ServiceState; version: string; commit: string; image: string; ready?: string
  /** 整个环境作为一个服务部署，例如只更新配置文件 */
  whole?: boolean
  need?: boolean; behind?: number | null; drift?: string[]; avoid?: string[]
}
export type ReleaseStatus = '准备中' | '待批准' | '部署中' | '观察中' | '已上线' | '已取代' | '退回中' | '已回退' | '已取消' | '准备失败' | '部署失败' | '退回失败'
export const releaseLabel = (status: ReleaseStatus) => status === '待批准' ? '待处理' : status
export const RELEASE: Record<ReleaseStatus, Tone> = {
  准备中: 'accent', 待批准: 'warn', 部署中: 'accent', 观察中: 'accent', 已上线: 'ok', 已取代: 'neutral', 退回中: 'accent', 已回退: 'warn', 已取消: 'neutral',
  准备失败: 'bad', 部署失败: 'bad', 退回失败: 'bad',
}
export interface Release {
  id: string; project: string; env: string; version: string; commit: string; tasks: string[]; topics?: string[]; status: ReleaseStatus
  checks: { name: string; state: Criterion['state']; evidence?: string }[]
  /** 上一个可用版本，部署失败时退回到它 */
  rollbackTo?: { version: string; commit: string }
  updatedAt: number
  /** 以下由真实后台提供 */
  missing?: string[]; services?: string[]; images?: Record<string, string>; note?: string; runs?: string[]
  before?: string[]; autoRollback?: boolean; avoid?: string[]
  migrations?: string[]; auto?: boolean; by?: string
}
/** 示例发布的检查缺项。 */
export function missingForRelease(r: Release, tasks: Task[], releases: Release[]): string[] {
  const missing: string[] = []
  if (!r.tasks.length) missing.push('没有包含任何任务')
  for (const id of r.tasks) {
    const t = tasks.find((x) => x.id === id)
    if (!t || !isClosed(t)) missing.push(`任务未完成：${id}${t ? ` ${t.title}` : ''}`)
    else if (!t.delivery?.merged) missing.push(`代码还没有合入主线：${id}`)
  }
  if (!r.checks.length) missing.push('没有部署前检查')
  for (const c of r.checks) {
    if (c.state !== 'pass') missing.push(`检查未通过：${c.name}`)
    else if (!c.evidence) missing.push(`检查缺少证据：${c.name}`)
  }
  if (!r.rollbackTo) missing.push('没有可退回的版本')
  if (releases.some((x) => x.id !== r.id && x.env === r.env && (x.status === '部署中' || x.status === '观察中'))) missing.push('同一环境还有部署没结束')
  return missing
}

/** 任务有没有上线到生产环境 */
export function liveIn(task: Task, releases: Release[], environments: Environment[]): Release | undefined {
  return releases.find((r) => r.tasks.includes(task.id) && (r.status === '已上线' || r.status === '观察中' || r.status === '已取代') && environments.some((e) => e.id === r.env && e.production))
}

export const day = (t: number) => new Date(t).toLocaleDateString('zh-CN', { month: 'numeric', day: 'numeric' })
export const clock = (t: number) => new Date(t).toLocaleTimeString('zh-CN', { hour12: false })
export const tokens = (n: number) => (n >= 10_000 ? `${(n / 10_000).toFixed(1)} 万` : String(n))
/** 一次派工的用量说明 */
export const usageText = (d: Dispatch) =>
  d.tokens === undefined ? (d.tokensMissing ? `用量未知：${d.tokensMissing}` : '用量待统计')
    : d.usage ? `用量 ${tokens(d.tokens)}（新输入 ${tokens(d.usage.input)}，缓存 ${tokens(d.usage.cached)}，输出 ${tokens(d.usage.output)}），${d.usage.calls} 次调用`
    : `用量 ${tokens(d.tokens)}（自述）`
