import { STATUS, deployLabel, isClosed, milestoneState, type DeliveryMode, type Environment, type Milestone, type Release, type Task, type TopicIntegration } from './model'
import { queueLabel, type Run } from './pipeline'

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

export function integrationQueue(integration: TopicIntegration | null | undefined, runs: readonly Run[]): Run['queue'] {
  if (integration?.status !== '验证中') return undefined
  return runs.find((run) => run.id === integration.run)?.queue
}

/** 数据驱动构建 Topic 端到端交付 DAG（纯函数，可直接单测，禁止双真相源）。通常五阶段，纯代码合并交付为三阶段 */
export function buildTopicPipelineGraph(
  topic: Milestone,
  allTasks: Task[],
  releases: Release[],
  environments: Environment[],
  deliveryMode?: DeliveryMode,
  runs: readonly Run[] = [],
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
      tag: 'TASKS', title: '等待拆分任务', sub: '由主会话处理',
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
  let mergeSub = openCount > 0 ? `还差 ${openCount} 个任务关闭` : scoped.length ? '就绪 · 等待主会话集成' : '等待任务'
  if (integ) {
    // 跳过验证或项目没有测试时后台把「未验证（原因）」写在 error 里
    const unverified = Boolean(integ.error?.startsWith('未验证'))
    const queue = integrationQueue(integ, runs)
    if (queue) {
      mergeTitle = `交叉验证${queueLabel(queue)}`
      mergeSub = integ.run ?? ''
    }
    else if (integ.status === '已合入') { mergeState = 'ok'; mergeTitle = '已合入主线'; mergeSub = `${integ.commit ?? integ.baseCommit} · ${integ.mergedBy ?? '已合入'}${unverified ? ' · 未验证' : ''}` }
    else if (integ.status === '待合入') { mergeState = 'warn'; mergeTitle = '待主会话合入主线'; mergeSub = `${integ.commit ?? ''} · ${unverified ? '未验证' : '交叉验证 ✓'}` }
    else if (integ.status === '合并中' || integ.status === '验证中') { mergeState = 'run'; mergeTitle = integ.status === '合并中' ? '合并任务分支中' : '交叉验证运行中'; mergeSub = integ.run ?? `${integ.tasks.length} 分支` }
    else if (integ.status === '合并冲突' || integ.status === '验证失败' || integ.status === '合入失败') {
      mergeState = 'bad'; mergeTitle = integ.status
      mergeSub = integ.conflicts.length ? `冲突 ${integ.conflicts.length} 文件` : (integ.error?.slice(0, 22) ?? '需要处理')
    }
  } else if (allMergedInferred) {
    mergeState = 'ok'; mergeTitle = '代码已在主线'; mergeSub = `${scoped.length}/${scoped.length} 分支已合入`
  }
  const mergeOnly = isMergeDelivery(topic, allTasks, releases, deliveryMode)
  const dep = topic.deploy
  // 新增任务后，上一批的「已合入」不能代表整个主题。正在运行或失败的集成仍显示操作进度。
  if (dep && (!integ || integ.status === '已合入') && ['部分合入', '未合入', '无任务'].includes(dep.state)) {
    mergeState = 'wait'
    mergeTitle = dep.state
    if (dep.state === '部分合入') mergeSub = `已合入 ${scoped.filter((t) => t.delivery?.merged).length}/${scoped.length} 个任务`
    else if (integ) mergeSub = scoped.length ? '等待新一批合入' : '等待任务'
  } else if (mergeOnly && mergeState === 'ok') {
    mergeTitle = dep?.state ?? (openCount === 0 ? '已合入交付' : '已合入主线')
  }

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
  const autoOn = topic.autoDeploy !== false
  const riskPolicy = envMissing ?? (!autoOn ? '自动部署已关闭'
    : [hasHighRisk && '高风险任务', hasMigrations && 'SQL 迁移', '按发布条件检查'].filter(Boolean).join(' · '))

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
  let gateTitle = envMissing ? '目标环境缺失' : '发布检查'
  let gateSub = envMissing ? '无法发起发布' : riskPolicy
  if (latestRelease) {
    if (latestRelease.status === '待批准') { gateState = 'warn'; gateTitle = '等待主会话处理'; gateSub = hasMigrations ? `含 ${latestRelease.migrations!.length} 个 SQL 迁移` : '发布尚未完成' }
    else if (['部署中', '观察中', '已上线', '已取代', '已回退', '部署失败', '退回失败', '退回中'].includes(latestRelease.status)) {
      gateState = 'ok'; gateTitle = '已放行'; gateSub = latestRelease.version
    }
  }
  nodes.push({
    id: 'gate', kind: 'gate', stage: 4, state: gateState, x: COL_X[4], y: gateY,
    tag: envMissing ? 'ENV GATE' : 'CD GATE',
    title: gateTitle,
    sub: gateSub,
    releaseId: latestRelease?.id,
  })
  edges.push({ id: 'build->gate', source: 'build', target: 'gate', active: buildState === 'ok' })

  // Stage 5: 生产部署与自愈回滚支路
  let prodState: StageNodeState = 'wait'
  let prodTitle = envMissing ? '发布 & 冒烟' : '生产发布 & 冒烟'
  let prodSub = latestRelease?.version ?? dep?.latestVersion ?? '待生成 Topic 版本 ID'
  // 运行中或失败时保留发布操作信息。发布结束后按主题汇总，避免单次上线掩盖部分上线。
  if (latestRelease && (!dep || !['已上线', '已取代', '已回退'].includes(latestRelease.status))) {
    if (latestRelease.status === '已上线' || latestRelease.status === '已取代') { prodState = 'ok'; prodTitle = '已上线' }
    else if (latestRelease.status === '部署中' || latestRelease.status === '观察中') { prodState = 'run'; prodTitle = latestRelease.status === '观察中' ? '健康检查与冒烟中' : '滚动更新发布中' }
    else if (latestRelease.status === '部署失败' || latestRelease.status === '退回失败') { prodState = 'bad'; prodTitle = latestRelease.status }
    else if (latestRelease.status === '已回退' || latestRelease.status === '退回中') { prodState = 'warn'; prodTitle = latestRelease.status }
  } else if (dep?.state === '本机已生效' || dep?.state === '已合入，待部署') {
    prodState = dep.state === '本机已生效' ? 'ok' : 'wait'
    prodTitle = dep.state
    prodSub = dep.state === '本机已生效' ? '当前运行版本包含全部合入' : '等待部署生效'
  } else if (dep?.state === '已上线' || dep?.state === '部分上线' || dep?.state === '已回退') {
    prodState = dep.state === '已上线' ? 'ok' : 'warn'
    prodTitle = deployLabel(dep)
  }
  nodes.push({
    id: 'prod', kind: 'prod', stage: 5, state: prodState, x: COL_X[5], y: buildY,
    tag: prodTitle === '本机已生效' ? '本机' : targetEnv?.name ?? topic.targetEnv ?? 'PROD',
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
