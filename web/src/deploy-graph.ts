import { needsUserApproval, type Environment, type Release, type Service } from './model'
import type { Run } from './pipeline'

export type FactoryNodeKind = 'source' | 'build' | 'gate' | 'rollout' | 'service' | 'infra' | 'smoke' | 'rollback' | 'zone'
export type FactoryNodeState = 'ok' | 'run' | 'warn' | 'bad' | 'wait' | 'infra'

export interface FactoryNodeSpec {
  id: string
  kind: FactoryNodeKind
  state: FactoryNodeState
  x: number
  y: number
  w: number
  /** 仅分组容器指定高度；卡片高度由样式统一固定 */
  h?: number
  /** 当前部署中或待批准发布单的目标服务 */
  targeted?: boolean
  tag: string
  title: string
  sub: string
  badge?: string
  serviceName?: string
  releaseId?: string
}

export interface FactoryEdgeSpec {
  id: string
  source: string
  target: string
  sourceHandle?: string
  targetHandle?: string
  active: boolean
  animated?: boolean
  dashed?: boolean
  danger?: boolean
}

export interface DeployFactoryGraph {
  nodes: FactoryNodeSpec[]
  edges: FactoryEdgeSpec[]
  activeRelease?: Release
  latestRelease?: Release
  summary: {
    managed: number
    healthy: number
    updating: number
    behind: number
    abnormal: number
    infra: number
  }
  height: number
}

const BUSY_STATUS = new Set(['准备中', '待批准', '部署中', '观察中', '退回中'])

function serviceState(s: Service, env: Environment, deployingSet: Set<string>): FactoryNodeState {
  if (!s.managed) return 'infra'
  if (deployingSet.has(s.name)) return 'run'
  const raw = s.whole
    ? ({ 正常: '正常', 异常: '异常', 检查中: '更新中', 未检查: '未知' } as const)[env.health]
    : s.state
  if (raw === '异常') return 'bad'
  if (raw === '更新中') return 'run'
  if (raw === '已停止' || raw === '未运行') return 'warn'
  if (s.need && ((s.behind ?? 0) > 0 || (s.drift?.length ?? 0) > 0)) return 'warn'
  if (raw === '正常') return 'ok'
  return 'wait'
}

function serviceBadge(s: Service, env: Environment, deployingSet: Set<string>): string | undefined {
  if (!s.managed) return '第三方只读'
  if (deployingSet.has(s.name)) return '发布中'
  if (s.state === '异常' || (s.whole && env.health === '异常')) return '异常'
  if (s.state === '更新中' || (s.whole && env.health === '检查中')) return '更新中'
  if (s.state === '未运行') return '未运行'
  if (s.state === '已停止') return '已停止'
  if (s.drift?.length) return `${s.drift.length} 开关漂移`
  if (s.behind && s.behind > 0) return `落后 ${s.behind} 提交`
  if (s.ready) return `就绪 ${s.ready}`
  return s.need === false ? '最新' : undefined
}

// 画布几何：顶部单轨 6 工位，下方分组框对齐整条单轨的中轴，总宽不超出单轨
const STATION_W = 160, STATION_STEP = 186, RAIL_Y = 20
/** CARD_H 与 styles.css 的 .df-node 高度一致 */
const CARD_W = 196, CARD_MIN_W = 150, CARD_H = 102, GAP_X = 16, GAP_Y = 12
const ZONE_HEAD = 36, ZONE_PAD = 16, ZONE_GAP = 20, FLEET_Y = 160
const RAIL_CENTER = (5 * STATION_STEP + STATION_W) / 2

const zoneHeight = (rows: number) => ZONE_HEAD + rows * CARD_H + (rows - 1) * GAP_Y + ZONE_PAD
const cardAt = (idx: number, cols: number, w: number, zoneX: number, zoneY: number) => ({
  x: zoneX + ZONE_PAD + (idx % cols) * (w + GAP_X),
  y: zoneY + ZONE_HEAD + Math.floor(idx / cols) * (CARD_H + GAP_Y),
  w,
})

/** 纯函数派生 Railway 式 2D 自动化部署产线与服务机房拓扑（单真相源，可直接单测） */
export function buildDeployFactoryGraph(
  env: Environment,
  releases: Release[],
  runs: Run[],
): DeployFactoryGraph {
  const envRels = releases
    .filter((r) => r.env === env.id && r.status !== '已取消')
    .sort((a, b) => Number(b.id.slice(4)) - Number(a.id.slice(4)))
  const activeRelease = envRels.find((r) => BUSY_STATUS.has(r.status))
  const latestRelease = activeRelease ?? envRels[0]
  const latestRun = latestRelease
    ? runs.filter((x) => x.release === latestRelease.id).sort((a, b) => Number(b.id.slice(4)) - Number(a.id.slice(4)))[0]
    : undefined

  // 正在更新或本次发布目标服务集合
  const deployingSet = new Set<string>(
    activeRelease && ['准备中', '部署中', '观察中', '退回中'].includes(activeRelease.status)
      ? (activeRelease.services ?? [])
      : [],
  )
  const releaseTargets = new Set<string>(latestRelease?.services ?? [])

  // 若处于原型模式（env.services 尚未采集），合成单应用节点以呈现完整产线
  const rawServices: Service[] = env.services?.length
    ? env.services
    : [{
      name: env.name,
      whole: true,
      managed: true,
      state: ({ 正常: '正常', 异常: '异常', 检查中: '更新中', 未检查: '未知' } as const)[env.health],
      version: env.version || '未部署',
      commit: env.commit || '',
      image: env.url || env.target || '',
      need: false,
      behind: 0,
    }]

  const managed = rawServices.filter((s) => s.managed)
  const infra = rawServices.filter((s) => !s.managed)
  const nodes: FactoryNodeSpec[] = []
  const edges: FactoryEdgeSpec[] = []
  const states = managed.map((s) => serviceState(s, env, deployingSet))
  const count = (st: FactoryNodeState) => states.filter((x) => x === st).length
  const healthy = count('ok'), updating = count('run'), behind = count('warn'), abnormal = count('bad')

  // === 顶部产线流水带（Station 1 -> 2 -> 3 -> 4 + 异常回滚轨） ===
  const hasMigrations = Boolean(latestRelease?.migrations?.length)
  const isPreparing = latestRelease?.status === '准备中'
  const isWaitingApprove = latestRelease?.status === '待批准'
  const isDeploying = latestRelease?.status === '部署中' || latestRelease?.status === '观察中'
  const isRolledBack = latestRelease?.status === '已回退' || latestRelease?.status === '退回中'
  // 准备阶段没碰现网：只标红准备工位，探活与回滚轨保持原状
  const isPrepareFailed = latestRelease?.status === '准备失败'
  const isFailed = latestRelease?.status === '部署失败' || latestRelease?.status === '退回失败'

  const srcState: FactoryNodeState = env.head || latestRelease ? 'ok' : 'wait'
  nodes.push({
    id: 'st:source', kind: 'source', state: srcState, x: 0, y: RAIL_Y, w: STATION_W,
    tag: 'SOURCE · HEAD',
    title: env.head ? `主线 ${env.head}` : (latestRelease?.version ?? '等待主线提交'),
    sub: latestRelease?.topics?.length ? `主题 ${latestRelease.topics.join('、')}` : (env.target ?? env.name),
    badge: latestRelease ? latestRelease.id : undefined,
    releaseId: latestRelease?.id,
  })

  const buildState: FactoryNodeState = !latestRelease ? 'wait'
    : isPreparing ? 'run'
    : isPrepareFailed ? 'bad'
    : 'ok'
  const buildSub = latestRun?.kind.endsWith('准备') && latestRun.status === '运行中'
    ? (latestRun.steps.find((x) => x.state === 'running')?.name ?? '构建镜像中')
    : latestRelease?.services?.length ? `目标：${latestRelease.services.slice(0, 2).join('、')}${latestRelease.services.length > 2 ? ` 等 ${latestRelease.services.length} 项` : ''}`
    : '增量 Diff 与镜像构建'
  nodes.push({
    id: 'st:build', kind: 'build', state: buildState, x: STATION_STEP, y: RAIL_Y, w: STATION_W,
    tag: 'BUILD BAY',
    title: '增量构建与检查',
    sub: buildSub,
    badge: isPreparing ? '构建中' : isPrepareFailed ? '准备失败' : latestRelease ? '镜像就绪' : '待机',
    releaseId: latestRelease?.id,
  })
  edges.push({ id: 'src->build', source: 'st:source', target: 'st:build', active: buildState !== 'wait', animated: isPreparing })

  const gateState: FactoryNodeState = !latestRelease ? 'wait'
    : isWaitingApprove ? 'warn'
    : latestRelease.status === '准备中' || isPrepareFailed ? 'wait'
    : 'ok'
  nodes.push({
    id: 'st:gate', kind: 'gate', state: gateState, x: 2 * STATION_STEP, y: RAIL_Y, w: STATION_W,
    tag: hasMigrations ? 'DB & HUMAN GATE' : 'SAFETY GATE',
    title: isWaitingApprove ? '等待人工审批' : hasMigrations ? 'SQL 迁移闸门' : '安全放行闸门',
    sub: hasMigrations ? `含 ${latestRelease!.migrations!.length} 个 SQL 迁移（先备份）`
      : needsUserApproval(env) ? '环境要求用户批准'
      : latestRelease?.auto ? '纯代码自动放行（CD）' : '环境策略与窗口核验',
    badge: isWaitingApprove ? '待批准' : gateState === 'ok' ? '已放行' : '待机',
    releaseId: latestRelease?.id,
  })
  edges.push({ id: 'build->gate', source: 'st:build', target: 'st:gate', active: buildState === 'ok', animated: isWaitingApprove })

  // 滚动更新与探活同一状态机：准备阶段和待批准时现网未动，一律待机
  const rolloutState: FactoryNodeState = !latestRelease ? 'wait'
    : latestRelease.status === '已上线' || latestRelease.status === '已取代' ? 'ok'
    : isDeploying ? 'run'
    : isFailed ? 'bad'
    : isRolledBack ? 'warn'
    : 'wait'
  /** 本次发布已经动到现网 */
  const touched = isDeploying || isRolledBack || isFailed || rolloutState === 'ok'
  const scope = latestRelease?.services?.length || managed.length
  const allLatest = managed.length > 0 && healthy === managed.length && managed.every((s) => !s.need)
  const rolloutSub = isDeploying ? `更新 ${scope} 项服务`
    : isRolledBack ? `${scope} 项服务退回旧版本`
    : isFailed ? `${scope} 项服务更新未成功`
    : isWaitingApprove ? `放行后更新 ${scope} 项服务`
    : isPreparing ? '等待镜像就绪'
    : isPrepareFailed ? '现网未改动'
    : allLatest ? `全部 ${managed.length} 项最新`
    : rolloutState === 'ok' ? `已更新 ${scope} 项服务`
    : `托管服务 ${managed.length} 项`
  nodes.push({
    id: 'st:rollout', kind: 'rollout', state: rolloutState, x: 3 * STATION_STEP, y: RAIL_Y, w: STATION_W,
    tag: 'CLUSTER ROLLOUT',
    title: '集群滚动更新',
    sub: rolloutSub,
    badge: isPrepareFailed ? '现网未改动'
      : ({ ok: '已完成', run: '更新中', warn: '已退回', bad: '失败', wait: '待机', infra: '待机' } as const)[rolloutState],
    releaseId: latestRelease?.id,
  })
  edges.push({ id: 'gate->rollout', source: 'st:gate', target: 'st:rollout', active: gateState === 'ok', animated: isDeploying })

  const smokeState = rolloutState
  nodes.push({
    id: 'st:smoke', kind: 'smoke', state: smokeState, x: 4 * STATION_STEP, y: RAIL_Y, w: STATION_W,
    tag: 'HEALTH & SMOKE',
    title: smokeState === 'ok' ? '探活通过 · 已上线' : isDeploying ? '滚动探活观测中' : isFailed ? '探活/部署失败' : isPrepareFailed ? '现网未改动' : '健康检查与冒烟',
    sub: isPrepareFailed ? `${latestRelease!.version} 未部署` : latestRelease ? latestRelease.version : '40s 零重启与入口核验',
    badge: isPrepareFailed ? '现网未改动' : latestRelease ? latestRelease.status : env.health,
    releaseId: latestRelease?.id,
  })
  edges.push({ id: 'rollout->smoke', source: 'st:rollout', target: 'st:smoke', active: touched, animated: isDeploying })

  const rbState: FactoryNodeState = isRolledBack ? 'warn' : isFailed ? 'bad' : 'wait'
  nodes.push({
    id: 'st:rollback', kind: 'rollback', state: rbState, x: 5 * STATION_STEP, y: RAIL_Y, w: STATION_W,
    tag: 'AUTO ROLLBACK',
    title: isRolledBack ? '已退回旧版本' : '失败自动回滚轨',
    sub: latestRelease?.rollbackTo ? `基线 ${latestRelease.rollbackTo.version}` : '异常时自动恢复旧镜像',
    badge: isRolledBack ? '已回滚' : '自愈待命',
    releaseId: latestRelease?.id,
  })
  edges.push({ id: 'smoke->rollback', source: 'st:smoke', target: 'st:rollback', active: isRolledBack || isFailed, animated: latestRelease?.status === '退回中', dashed: true, danger: true })

  // === 中部托管机房分组框：整组只接一条总干线，卡片本身不连线 ===
  const cols = managed.length >= 7 ? 4 : Math.max(1, Math.min(3, managed.length))
  const innerW = cols * CARD_W + (cols - 1) * GAP_X
  const zoneW = innerW + 2 * ZONE_PAD
  const zoneX = RAIL_CENTER - zoneW / 2
  const fleetH = zoneHeight(Math.max(1, Math.ceil(managed.length / cols)))
  const cards: FactoryNodeSpec[] = managed.map((s, idx) => ({
    id: `svc:${s.name}`, kind: 'service', state: states[idx],
    ...cardAt(idx, cols, CARD_W, zoneX, FLEET_Y),
    targeted: deployingSet.has(s.name)
      || (isWaitingApprove && releaseTargets.has(s.name))
      || Boolean(s.whole && (isDeploying || isWaitingApprove)),
    tag: s.whole ? 'WHOLE ENV' : 'SERVICE',
    title: s.name,
    sub: `${s.version || s.commit || '未运行'}${s.ready ? ` · ${s.ready}` : ''}`,
    badge: serviceBadge(s, env, deployingSet),
    serviceName: s.name,
    releaseId: latestRelease?.id,
  }))
  // 待批准时服务还没动，在原有徽章前标明它在本次发布范围内
  if (isWaitingApprove) {
    for (const c of cards) if (c.targeted) c.badge = c.badge ? `本次目标 · ${c.badge}` : '本次目标'
  }
  const targets = cards.filter((c) => c.targeted).length
  nodes.push({
    id: 'zone:fleet', kind: 'zone', state: 'wait', x: zoneX, y: FLEET_Y, w: zoneW, h: fleetH,
    tag: 'FLEET',
    title: '托管应用机房',
    sub: [
      `共 ${managed.length} 项`, `${healthy} 项正常`,
      updating && `${updating} 项更新中`, behind && `${behind} 项待更新`, abnormal && `${abnormal} 项异常`,
      targets && `本次发布 ${targets} 项`,
    ].filter(Boolean).join(' · '),
  }, ...cards)
  edges.push({
    id: 'rollout->fleet', source: 'st:rollout', sourceHandle: 'out-bottom', target: 'zone:fleet', targetHandle: 'in-top',
    active: touched, animated: isDeploying,
  })

  // === 底部第三方只读基建分组框（与机房同宽，无任何发布连线） ===
  let bottom = FLEET_Y + fleetH
  if (infra.length) {
    const n = Math.max(1, Math.min(infra.length, Math.floor((innerW + GAP_X) / (CARD_MIN_W + GAP_X))))
    const w = Math.min(CARD_W, Math.floor((innerW - (n - 1) * GAP_X) / n))
    const y = bottom + ZONE_GAP
    const h = zoneHeight(Math.ceil(infra.length / n))
    nodes.push({
      id: 'zone:infra', kind: 'zone', state: 'infra', x: zoneX, y, w: zoneW, h,
      tag: 'INFRA',
      title: '第三方只读基建区',
      sub: `共 ${infra.length} 项 · 只读观测，不参与发布`,
    }, ...infra.map((s, idx): FactoryNodeSpec => ({
      id: `infra:${s.name}`, kind: 'infra', state: s.state === '异常' ? 'bad' : 'infra',
      ...cardAt(idx, n, w, zoneX, y),
      tag: 'INFRA · 只读',
      title: s.name,
      sub: `${s.state}${s.version ? ` · ${s.version}` : ''}`,
      badge: s.ready ?? '第三方组件',
      serviceName: s.name,
    })))
    bottom = y + h
  }

  return {
    nodes,
    edges,
    activeRelease,
    latestRelease,
    summary: { managed: managed.length, healthy, updating, behind, abnormal, infra: infra.length },
    height: Math.min(540, Math.max(360, bottom + RAIL_Y)),
  }
}
