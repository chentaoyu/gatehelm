import { STATUS, isClosed, milestoneState, needsUserApproval, type DeliveryMode, type Environment, type Milestone, type Release, type Task } from './model'

export type StageNodeKind = 'spec' | 'task' | 'merge' | 'build' | 'gate' | 'prod' | 'undo'
export type StageNodeState = 'ok' | 'run' | 'warn' | 'bad' | 'wait' | 'undo'

export interface PipelineNodeSpec {
  id: string
  kind: StageNodeKind
  stage: 1 | 2 | 3 | 4 | 5
  state: StageNodeState
  x: number
  y: number
  tag: string
  title: string
  sub: string
  taskId?: string
  releaseId?: string
  integrationId?: string
}

export interface PipelineEdgeSpec {
  id: string
  source: string
  target: string
  active: boolean
  dashed?: boolean
  danger?: boolean
}

export interface TopicPipelineGraph {
  nodes: PipelineNodeSpec[]
  edges: PipelineEdgeSpec[]
  latestRelease?: Release
  hasHighRisk: boolean
  riskPolicy: string
  height: number
  /** 纯代码合并交付只有前三个阶段 */
  stageCount: 3 | 5
}

const COL_X: Record<1 | 2 | 3 | 4 | 5, number> = { 1: 12, 2: 224, 3: 454, 4: 668, 5: 882 }
const ROW_H = 92

function taskNodeState(t: Task): StageNodeState {
  if (isClosed(t)) return 'ok'
  if (t.status === 'blocked') return 'bad'
  if (t.status === 'accept') return 'warn'
  if (t.status === 'running' || t.status === 'review') return 'run'
  return 'wait'
}

/** 主题的目标环境。写了 targetEnv 就只认它（与后台按配置键匹配一致），找不到返回 undefined，不改用别的环境 */
export function targetEnvOf(topic: Milestone, environments: Environment[]): Environment | undefined {
  const mine = environments.filter((e) => e.project === topic.project)
  if (topic.targetEnv) return mine.find((e) => e.id === `${topic.project}/${topic.targetEnv}` || e.id === topic.targetEnv)
  return mine.find((e) => e.production) ?? mine[0]
}

/**
 * 主题是否以「合入主线」作为交付终点：项目是纯代码合并形态，主题没有目标环境，也从来没有发布过。
 * 只要有过发布记录就保留五阶段，避免历史版本从画布上消失。
 */
export function isMergeDelivery(topic: Milestone, allTasks: Task[], releases: Release[], deliveryMode?: DeliveryMode): boolean {
  if (deliveryMode !== 'merge_only' || topic.targetEnv) return false
  if (topic.integration?.release || topic.deploy?.latestRelease || topic.deploy?.releases?.length) return false
  const ids = new Set(milestoneState(topic, allTasks).tasks.map((t) => t.id))
  return !releases.some((r) => r.project === topic.project && (r.topics?.includes(topic.id) || r.tasks.some((id) => ids.has(id))))
}

/** 代码是否已在主线：有集成记录时以它为准，否则看任务是否全部关闭并合入 */
function inMainline(topic: Milestone, scoped: Task[]): boolean {
  if (topic.integration) return topic.integration.status === '已合入'
  return scoped.length > 0 && scoped.every((t) => isClosed(t) && t.delivery?.merged)
}

/** 合并交付是否完成：代码在主线，并且主题下没有未关闭的任务 */
export function mergeDelivered(topic: Milestone, allTasks: Task[]): boolean {
  const scoped = milestoneState(topic, allTasks).tasks
  return inMainline(topic, scoped) && scoped.every(isClosed)
}

/** 数据驱动构建 Topic 端到端交付 DAG（纯函数，可直接单测，禁止双真相源）。通常五阶段，纯代码合并交付为三阶段 */
export function buildTopicPipelineGraph(
  topic: Milestone,
  allTasks: Task[],
  releases: Release[],
  environments: Environment[],
  deliveryMode?: DeliveryMode,
): TopicPipelineGraph {
  const s = milestoneState(topic, allTasks)
  const scoped = [...s.tasks].sort((a, b) => a.id.localeCompare(b.id))
  const scopedIds = new Set(scoped.map((t) => t.id))
  const openCount = scoped.filter((t) => !isClosed(t)).length
  const allClosed = scoped.length > 0 && openCount === 0
  const hasHighRisk = scoped.some((t) => t.risk === 'high')

  // 查找关联的最新发布（优先 integration.release，其次 deploy.latestRelease，其次按任务/主题匹配）
  const linkedRelId = topic.integration?.release ?? topic.deploy?.latestRelease
  const relatedReleases = releases
    .filter((r) => r.project === topic.project && (r.topics?.includes(topic.id) || r.tasks.some((id) => scopedIds.has(id))))
    .sort((a, b) => b.updatedAt - a.updatedAt)
  const latestRelease = (linkedRelId ? releases.find((r) => r.id === linkedRelId) : undefined) ?? relatedReleases[0]
  const targetEnv = targetEnvOf(topic, environments)
  const envMissing = topic.targetEnv && !targetEnv ? `目标环境「${topic.targetEnv}」不存在` : undefined

  const plan = topic.plan ?? []
  const planDone = plan.filter((x) => x.done).length
  const rows = Math.max(scoped.length, 2)
  const midY = Math.max(76, Math.round(((rows - 1) * ROW_H) / 2) + 18)
  const height = Math.max(300, rows * ROW_H + 56)

  const nodes: PipelineNodeSpec[] = []
  const edges: PipelineEdgeSpec[] = []

  // Stage 1: 需求与设计
  nodes.push({
    id: 'spec', kind: 'spec', stage: 1,
    state: topic.status === 'archived' || s.health === '已达成' ? 'ok' : s.blocked.length ? 'bad' : 'ok',
    x: COL_X[1], y: midY,
    tag: topic.id,
    title: topic.name,
    sub: plan.length ? `计划 ${planDone}/${plan.length} · 任务 ${s.closed}/${scoped.length}` : `任务 ${s.closed}/${scoped.length}`,
  })

  // Stage 2: 并行任务与审查
  if (scoped.length === 0) {
    nodes.push({
      id: 'task-empty', kind: 'spec', stage: 2, state: 'wait', x: COL_X[2], y: midY,
      tag: 'TASKS', title: '等待拆分任务', sub: 'ap add --topic ' + topic.id,
    })
    edges.push({ id: 'spec->task-empty', source: 'spec', target: 'task-empty', active: false })
  } else {
    scoped.forEach((t, idx) => {
      const y = 18 + idx * ROW_H
      const st = taskNodeState(t)
      const commit = t.delivery?.commit ? `${t.delivery.commit} · ` : ''
      const riskLbl = t.risk === 'high' ? '高风险' : t.risk === 'medium' ? '中风险' : '低风险'
      nodes.push({
        id: `task:${t.id}`, kind: 'task', stage: 2, state: st, x: COL_X[2], y,
        tag: `${t.id} · ${riskLbl}`,
        title: t.title,
        sub: `${commit}${STATUS[t.status].label}`,
        taskId: t.id,
      })
      const inTopicDeps = (t.dependsOn ?? []).filter((d) => scopedIds.has(d))
      if (inTopicDeps.length === 0) {
        edges.push({ id: `spec->task:${t.id}`, source: 'spec', target: `task:${t.id}`, active: st !== 'wait' })
      } else {
        for (const dep of inTopicDeps) {
          const depTask = scoped.find((x) => x.id === dep)
          edges.push({ id: `task:${dep}->task:${t.id}`, source: `task:${dep}`, target: `task:${t.id}`, active: Boolean(depTask && isClosed(depTask)) })
        }
      }
    })
  }

  // Stage 3: 集成合入（Merge Train）
  const integ = topic.integration
  const allMergedInferred = allClosed && scoped.every((t) => t.delivery?.merged)
  let mergeState: StageNodeState = 'wait'
  let mergeTitle = '集成合入主线'
  let mergeSub = openCount > 0 ? `还差 ${openCount} 个任务关闭` : scoped.length ? '就绪 · 点击触发集成' : '等待任务'
  if (integ) {
    // 跳过验证或项目没有测试时后台把「未验证（原因）」写在 error 里
    const unverified = Boolean(integ.error?.startsWith('未验证'))
    if (integ.status === '已合入') { mergeState = 'ok'; mergeTitle = '已合入主线'; mergeSub = `${integ.commit ?? integ.baseCommit} · ${integ.mergedBy ?? '已合入'}${unverified ? ' · 未验证' : ''}` }
    else if (integ.status === '待合入') { mergeState = 'warn'; mergeTitle = '待确认合入 main'; mergeSub = `${integ.commit ?? ''} · ${unverified ? '未验证' : '交叉验证 ✓'}` }
    else if (integ.status === '合并中' || integ.status === '验证中') { mergeState = 'run'; mergeTitle = integ.status === '合并中' ? '合并任务分支中' : '交叉验证运行中'; mergeSub = integ.run ?? `${integ.tasks.length} 分支` }
    else if (integ.status === '合并冲突' || integ.status === '验证失败' || integ.status === '合入失败') {
      mergeState = 'bad'; mergeTitle = integ.status
      mergeSub = integ.conflicts.length ? `冲突 ${integ.conflicts.length} 文件` : (integ.error?.slice(0, 22) ?? '需要处理')
    }
  } else if (allMergedInferred) {
    mergeState = 'ok'; mergeTitle = '代码已在主线'; mergeSub = `${scoped.length}/${scoped.length} 分支已合入`
  }
  const mergeOnly = isMergeDelivery(topic, allTasks, releases, deliveryMode)
  if (mergeOnly && mergeState === 'ok') mergeTitle = openCount === 0 ? '已合入主线 · 交付完成' : '已合入主线'

  nodes.push({
    id: 'merge', kind: 'merge', stage: 3, state: mergeState, x: COL_X[3], y: midY,
    tag: integ?.id ?? 'MERGE TRAIN',
    title: mergeTitle,
    sub: mergeSub,
    integrationId: integ?.id,
  })
  const dependedOn = new Set(scoped.flatMap((t) => (t.dependsOn ?? []).filter((d) => scopedIds.has(d))))
  const leafTasks = scoped.filter((t) => !dependedOn.has(t.id))
  if (leafTasks.length) {
    for (const t of leafTasks) {
      edges.push({ id: `task:${t.id}->merge`, source: `task:${t.id}`, target: 'merge', active: isClosed(t) })
    }
  } else {
    edges.push({ id: 'task-empty->merge', source: 'task-empty', target: 'merge', active: false })
  }

  if (mergeOnly) {
    return { nodes, edges, latestRelease, hasHighRisk, riskPolicy: '纯代码合并交付（测试通过合入主线即完成）', height, stageCount: 3 }
  }

  // Stage 4: 构建准备 + 风险分级安全闸门
  const hasMigrations = Boolean(latestRelease?.migrations?.length)
  const envHold = needsUserApproval(targetEnv)
  const forceHuman = hasHighRisk || hasMigrations || envHold || latestRelease?.approver === 'user'
  // 环境要求用户批准时，带 auto 的发布也是用户点出来的，不能写成自动放行
  const releaseHeld = envHold || needsUserApproval(environments.find((e) => e.id === latestRelease?.env))
  const autoOn = topic.autoDeploy !== false
  const riskPolicy = envMissing ?? (!autoOn
    ? '手动发布（已关闭自动部署）'
    : forceHuman
      ? `人工审批闸门（${[hasHighRisk && '高风险任务', hasMigrations && 'SQL 迁移', envHold && `「${targetEnv!.name}」要求用户批准`].filter(Boolean).join('、') || '需人工批准'}）`
      : '纯代码自动部署（CD）')

  const buildY = Math.max(24, midY - 48)
  const gateY = buildY + 104
  let buildState: StageNodeState = envMissing ? 'warn' : 'wait'
  let buildSub = envMissing ?? (targetEnv ? `目标：${targetEnv.name}` : '未配置部署环境')
  if (latestRelease) {
    if (latestRelease.status === '准备中') { buildState = 'run'; buildSub = '构建与增量检查中' }
    else if (latestRelease.status === '准备失败') { buildState = 'bad'; buildSub = '构建或检查失败' }
    else if (latestRelease.status === '已取消') { buildState = 'wait'; buildSub = '上次准备已取消' }
    else { buildState = 'ok'; buildSub = latestRelease.services?.length ? `${latestRelease.services.join('、')}` : `${latestRelease.id} 已就绪` }
  }
  nodes.push({
    id: 'build', kind: 'build', stage: 4, state: buildState, x: COL_X[4], y: buildY,
    tag: latestRelease?.id ?? 'PREPARE',
    title: '增量 Diff & 构建',
    sub: buildSub,
    releaseId: latestRelease?.id,
  })
  edges.push({ id: 'merge->build', source: 'merge', target: 'build', active: mergeState === 'ok' })

  let gateState: StageNodeState = envMissing ? 'warn' : 'wait'
  let gateTitle = envMissing ? '目标环境缺失' : forceHuman ? '人工审批闸门' : autoOn ? '自动放行闸门' : '手动发布闸门'
  let gateSub = envMissing ? '合入部署会被拒绝' : hasHighRisk || hasMigrations ? '命中高风险/迁移强停靠' : envHold ? '环境要求用户批准' : forceHuman ? '需人工批准' : autoOn ? '无迁移·非避让时段直通' : '合入后需手动触发'
  if (latestRelease) {
    if (latestRelease.status === '待批准') { gateState = 'warn'; gateTitle = '等你批准部署'; gateSub = hasMigrations ? `含 ${latestRelease.migrations!.length} 个 SQL 迁移` : '安全闸门等待确认' }
    else if (['部署中', '观察中', '已上线', '已取代', '已回退', '部署失败', '退回失败', '退回中'].includes(latestRelease.status)) {
      gateState = 'ok'; gateTitle = latestRelease.auto && !releaseHeld ? '已自动放行（CD）' : '已批准放行'; gateSub = `${latestRelease.version}`
    }
  }
  nodes.push({
    id: 'gate', kind: 'gate', stage: 4, state: gateState, x: COL_X[4], y: gateY,
    tag: envMissing ? 'ENV GATE' : forceHuman ? 'HUMAN GATE' : 'CD GATE',
    title: gateTitle,
    sub: gateSub,
    releaseId: latestRelease?.id,
  })
  edges.push({ id: 'build->gate', source: 'build', target: 'gate', active: buildState === 'ok' })

  // Stage 5: 生产部署与自愈回滚支路
  let prodState: StageNodeState = 'wait'
  let prodTitle = envMissing ? '发布 & 冒烟' : '生产发布 & 冒烟'
  let prodSub = topic.deploy?.latestVersion ?? '待生成 Topic 版本 ID'
  if (latestRelease) {
    prodSub = latestRelease.version
    if (latestRelease.status === '已上线' || latestRelease.status === '已取代') { prodState = 'ok'; prodTitle = '已上线运行正常' }
    else if (latestRelease.status === '部署中' || latestRelease.status === '观察中') { prodState = 'run'; prodTitle = latestRelease.status === '观察中' ? '健康检查与冒烟中' : '滚动更新发布中' }
    else if (latestRelease.status === '部署失败' || latestRelease.status === '退回失败') { prodState = 'bad'; prodTitle = latestRelease.status }
    else if (latestRelease.status === '已回退' || latestRelease.status === '退回中') { prodState = 'warn'; prodTitle = latestRelease.status }
  } else if (topic.deploy?.state === '已上线') {
    prodState = 'ok'; prodTitle = '已上线运行正常'
  }
  nodes.push({
    id: 'prod', kind: 'prod', stage: 5, state: prodState, x: COL_X[5], y: buildY,
    tag: targetEnv?.name ?? topic.targetEnv ?? 'PROD',
    title: prodTitle,
    sub: prodSub,
    releaseId: latestRelease?.id,
  })
  edges.push({ id: 'gate->prod', source: 'gate', target: 'prod', active: gateState === 'ok' })

  const rolled = latestRelease && ['已回退', '退回中', '退回失败', '部署失败'].includes(latestRelease.status)
  nodes.push({
    id: 'undo', kind: 'undo', stage: 5, state: rolled ? (latestRelease.status === '退回失败' ? 'bad' : 'warn') : 'undo',
    x: COL_X[5], y: gateY,
    tag: 'SELF-HEAL',
    title: rolled ? `已触发回滚` : '失败自动回滚',
    sub: latestRelease?.rollbackTo ? `可退回 ${latestRelease.rollbackTo.version}` : '健康/冒烟失败时自愈',
    releaseId: latestRelease?.id,
  })
  edges.push({ id: 'prod->undo', source: 'prod', target: 'undo', active: Boolean(rolled), dashed: true, danger: true })

  return { nodes, edges, latestRelease, hasHighRisk, riskPolicy, height: Math.max(height, gateY + 96), stageCount: 5 }
}
