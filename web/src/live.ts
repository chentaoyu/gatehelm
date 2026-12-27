import type { Sample, State, View } from './store'

/** 真实后台的数据源。方法与示例数据源相同，只是返回 Promise。 */
export function createLive(first: State): Sample {
  let view: View = { ...first, connected: true, syncedAt: Date.now(), project: 'all' }
  const listeners = new Set<() => void>()
  const set = (change: Partial<View>) => { view = { ...view, ...change }; listeners.forEach((f) => f()) }
  let asked = 0
  let streamDown = false
  const refresh = async () => {
    const mine = ++asked
    try {
      const r = await fetch('/api/state', { cache: 'no-store', signal: AbortSignal.timeout(15000) })
      if (!r.ok) throw new Error('读取数据失败')
      const state = await r.json() as State
      if (mine !== asked) return // 较早发出的请求晚到时丢弃
      set({ ...state, connected: !streamDown && globalThis.navigator?.onLine !== false, syncedAt: Date.now() })
    } catch (e) {
      if (mine !== asked) return
      set({ connected: false })
      throw e
    }
  }
  const sync = () => { refresh().catch(() => {}) }
  const stream = new EventSource('/api/stream')
  stream.addEventListener('change', () => { streamDown = false; sync() })
  const disconnect = () => {
    ++asked // 丢弃断线前发出的读取
    set({ connected: false })
  }
  stream.onerror = () => { streamDown = true; disconnect() }
  globalThis.addEventListener?.('offline', disconnect)
  globalThis.addEventListener?.('online', sync)

  return {
    get: () => view,
    subscribe: (f: () => void) => { listeners.add(f); return () => { listeners.delete(f) } },
    selectProject: (project: string) => set({ project }),
    refresh,
  }
}

class Refused extends Error { constructor(message: string, public missing: string[]) { super(message) } }

/** 给界面看的错误说明：带上门禁缺少的内容 */
export const errorText = (e: unknown) => [(e as Error).message, ...(e instanceof Refused ? e.missing : [])].filter(Boolean).join('；')

export const readRunStatus = (run: string) => request('/api/do/run_status', {
  method: 'POST', headers: { 'Content-Type': 'application/json', 'X-AP-Web': '1' }, body: JSON.stringify({ run }),
})

export const readReleasePreview = (query: string, signal: AbortSignal) => request('/api/do/release_preview', {
  method: 'POST', headers: { 'Content-Type': 'application/json', 'X-AP-Web': '1' }, body: query, signal,
})

export const readTopicTiming = (topic: string, signal: AbortSignal) =>
  request(`/api/topics/${encodeURIComponent(topic)}/timing`, {
    cache: 'no-store', headers: { 'X-AP-Web': '1' }, signal: AbortSignal.any([signal, AbortSignal.timeout(15000)]),
  })

async function request(url: string, init: RequestInit): Promise<unknown> {
  const r = await fetch(url, init)
  // 旧后台没有的接口可能返回 HTML 或空内容
  const body = await r.json().catch(() => undefined) as { error?: string; missing?: string[]; next?: string } | undefined
  if (!r.ok) throw new Refused([body?.error, body?.missing?.length ? '' : body?.next].filter(Boolean).join('。') || `请求失败（${r.status}）`, body?.missing ?? [])
  if (body === undefined) throw new Error('后台返回了无法识别的内容')
  return body
}
