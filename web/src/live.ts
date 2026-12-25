import type { DeliveryMode, ImportOptions } from './model'
import type { Sample, State, View } from './store'

/** 真实后台的数据源。方法与示例数据源相同，只是返回 Promise。 */
export function createLive(first: State): Sample {
  let view: View = { ...first, connected: true, syncedAt: Date.now(), project: 'all' }
  const listeners = new Set<() => void>()
  const set = (change: Partial<View>) => { view = { ...view, ...change }; listeners.forEach((f) => f()) }
  let asked = 0
  const refresh = async () => {
    const mine = ++asked
    const r = await fetch('/api/state', { cache: 'no-store' })
    if (!r.ok) throw new Error('读取数据失败')
    const state = await r.json() as State
    if (mine === asked) set({ ...state, connected: true, syncedAt: Date.now() }) // 较早发出的请求晚到时丢弃
  }
  const stream = new EventSource('/api/stream')
  stream.addEventListener('change', () => { refresh().catch(() => set({ connected: false })) })
  stream.onerror = () => set({ connected: false })

  const call = async (name: string, args: Record<string, unknown>) => {
    if (!view.connected) throw new Error('连接已断开，恢复后才能操作')
    const body = await send(name, args)
    await refresh()
    return body
  }
  /** 被门禁拒绝时返回缺少的内容，其他错误直接抛出 */
  const gated = async (name: string, args: Record<string, unknown>): Promise<string[]> => {
    try { await call(name, args); return [] } catch (e) { if (e instanceof Refused && e.missing.length) return e.missing; throw e }
  }
  const later = (what: string) => async (): Promise<never> => { throw new Error(`后台还没有支持${what}`) }

  const live = {
    get: () => view,
    subscribe: (f: () => void) => { listeners.add(f); return () => { listeners.delete(f) } },
    selectProject: (project: string) => set({ project }),
    refresh,
    setConnected: () => {},
    tick: () => {},
    close: (id: string) => gated('close', { task: id }),
    sendBack: (id: string, reason: string) => call('send_back', { task: id, reason }),
    archive: (id: string) => call('archive', { task: id }),
    answer: (id: string, answer: string) => call('answer', { question: id, answer }),
    togglePause: (id: string) => call('pause', { project: id }),
    togglePoolPause: (pool: string, paused: boolean) => call(paused ? 'pool_resume' : 'pool_pause', { pool }),
    releaseLease: (project: string) => call('release_lease', { project }),
    refreshModels: () => call('model_refresh', {}),
    toggleModelDisabled: (model: string, disabled: boolean, agent?: string) => call('model_toggle', { model, disabled, ...(agent ? { agent } : {}) }),
    importProject: (name: string, path: string, options: ImportOptions = {}) => call('project_add', { name, path, ...options }),
    probeProject: (path: string, deliveryMode?: DeliveryMode) => post('/api/projects/probe', { path, ...(deliveryMode ? { deliveryMode } : {}) }),
    // 只读接口也要带 X-AP-Web：浏览器同源 GET 不会自动带，后台据此拒绝
    projectScaffold: (project: string) => request(`/api/projects/${encodeURIComponent(project)}/scaffold`, { cache: 'no-store', headers: { 'X-AP-Web': '1' } }),
    validateProject: (project: string) => call('project_validate', { project }),
    saveProjectConfig: (project: string, yaml: string) => call('project_config_save', { project, yaml_text: yaml }),
    runScaffold: (project: string, agent: string, deliveryMode?: DeliveryMode, notes?: string) =>
      call('project_scaffold_run', { project, agent, ...(deliveryMode ? { delivery_mode: deliveryMode } : {}), ...(notes ? { notes } : {}) }),
    trust: (id: string, seen: string) => call('trust', { project: id, seen }),
    verify: async (id: string) => {
      try { return { missing: [], ...await call('test', { task: id }) as { run: string; reused?: boolean } } } catch (e) {
        if (e instanceof Refused && e.missing.length) throw new Error(e.missing.join('；'))
        throw e
      }
    },
    dispatch: async () => { throw new Error('派工由主会话执行：ap dispatch') },
    deploy: (id: string) => gated('deploy', { release: id }),
    rollback: (id: string, reason: string) => call('rollback', { release: id, reason }),
    cancelRelease: (id: string) => call('release_cancel', { release: id }),
    integrateTopic: (topic: string) => call('topic_integrate', { topic }),
    mergeTopic: (topic: string, autoDeploy = true) => call('topic_merge', { topic, auto_deploy: autoDeploy }),
    toggleTopicAutoDeploy: (topic: string, autoDeploy: boolean) => call('topic_edit', { topic, auto_deploy: autoDeploy }),
    prioritize: later('调整优先级'),
  }
  return live as unknown as Sample
}

export class Refused extends Error { constructor(message: string, public missing: string[]) { super(message) } }

/** 给界面看的错误说明：带上门禁缺少的内容 */
export const errorText = (e: unknown) => [(e as Error).message, ...(e instanceof Refused ? e.missing : [])].filter(Boolean).join('；')

export const send = (name: string, args: Record<string, unknown>) => post(`/api/do/${name}`, args)

const post = (url: string, args: Record<string, unknown>) =>
  request(url, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-AP-Web': '1' }, body: JSON.stringify(args) })

async function request(url: string, init: RequestInit): Promise<unknown> {
  const r = await fetch(url, init)
  // 旧后台没有的接口可能返回 HTML 或空内容
  const body = await r.json().catch(() => undefined) as { error?: string; missing?: string[]; next?: string } | undefined
  if (!r.ok) throw new Refused([body?.error, body?.missing?.length ? '' : body?.next].filter(Boolean).join('。') || `请求失败（${r.status}）`, body?.missing ?? [])
  if (body === undefined) throw new Error('后台返回了无法识别的内容')
  return body
}
