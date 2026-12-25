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
    importProject: (name: string, path: string) => call('project_add', { name, path }),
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

class Refused extends Error { constructor(message: string, public missing: string[]) { super(message) } }

export async function send(name: string, args: Record<string, unknown>): Promise<unknown> {
  const r = await fetch(`/api/do/${name}`, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-AP-Web': '1' }, body: JSON.stringify(args) })
  const body = await r.json() as { error?: string; missing?: string[]; next?: string }
  if (!r.ok) throw new Refused([body.error, body.missing?.length ? '' : body.next].filter(Boolean).join('。'), body.missing ?? [])
  return body
}
