import { stateRefresh } from './refresh'
import type { Sample, State, View } from './store'
import { whileVisible } from './visibility'

export type UpdateEventHandler = (detail?: unknown) => void
export type StreamStateHandler = (connected: boolean) => void
const updateListeners = new Set<UpdateEventHandler>()
const streamStateListeners = new Set<StreamStateHandler>()

/** 复用现有 /api/stream SSE 接收发布完成或更新状态事件，不再另建连接或定时轮询。 */
export function onUpdateEvent(fn: UpdateEventHandler) {
  updateListeners.add(fn)
  return () => { updateListeners.delete(fn) }
}

/** 订阅主事件流 /api/stream 的断线（false）与重连（true）通知，用于恢复后补读快照。 */
export function onStreamState(fn: StreamStateHandler) {
  streamStateListeners.add(fn)
  return () => { streamStateListeners.delete(fn) }
}

/** 真实后台的数据源。方法与示例数据源相同，只是返回 Promise。 */
export function createLive(first: State): Sample {
  let offline = navigator.onLine === false
  let view: View = { ...first, connected: !offline, syncedAt: Date.now(), project: 'all' }
  const listeners = new Set<() => void>()
  const set = (change: Partial<View>) => { view = { ...view, ...change }; listeners.forEach((f) => f()) }
  const failed = () => set({ connected: false })
  const reads = stateRefresh((state) => set({ ...state, connected: true, syncedAt: Date.now() }), failed)
  let visible = false
  let streamDown = false
  let lastSeq = ''
  const ready = () => visible && !document.hidden && !streamDown && !offline
  const sync = () => { if (ready()) reads.sync() }
  const notifyStream = (connected: boolean) => { streamStateListeners.forEach((f) => f(connected)) }
  const disconnect = () => {
    const wasConnected = view.connected
    reads.cancel()
    failed()
    if (wasConnected) notifyStream(false)
  }
  const refresh = () => ready() ? reads.refresh() : Promise.reject(new Error('当前无法刷新'))

  const listen = () => {
    offline = navigator.onLine === false
    const stream = new EventSource('/api/stream')
    const onUpdate = (event?: MessageEvent<string>) => {
      let detail: unknown
      if (typeof event?.data === 'string' && event.data) {
        try { detail = JSON.parse(event.data) } catch { detail = event.data }
      }
      updateListeners.forEach((f) => f(detail))
    }
    // 服务端在每次建立连接时都会推送 change，包括断线重连。
    // update 监听注册在 change 之前，确保测试替身 FakeSource 的 __push 仍指向 change。
    const change = (event?: MessageEvent<string>) => {
      const reconnected = streamDown
      streamDown = false
      const seq = typeof event?.data === 'string' ? event.data : ''
      if (reconnected && !offline) notifyStream(true)
      if (seq && !reconnected && seq === lastSeq) return
      if (seq) lastSeq = seq
      sync()
    }
    const down = () => { offline = true; disconnect() }
    const up = () => {
      const wasOffline = offline
      offline = false
      if (wasOffline && !streamDown) notifyStream(true)
      sync()
    }
    stream.addEventListener('update', onUpdate as EventListener)
    stream.addEventListener('change', change as EventListener)
    stream.onerror = () => { streamDown = true; disconnect() }
    window.addEventListener('offline', down)
    window.addEventListener('online', up)
    let resume = document.hidden
    const unwatch = whileVisible(() => {
      visible = true
      if (resume) sync()
      resume = true
      return () => { visible = false; reads.cancel() }
    })
    const unload = (event: PageTransitionEvent) => { if (!event.persisted) stop() }
    window.addEventListener('pagehide', unload)
    const stop = () => {
      unwatch()
      stream.removeEventListener?.('update', onUpdate as EventListener)
      stream.removeEventListener?.('change', change as EventListener)
      stream.onerror = null
      stream.close()
      window.removeEventListener('offline', down)
      window.removeEventListener('online', up)
      window.removeEventListener('pagehide', unload)
    }
    return stop
  }
  let stop: (() => void) | undefined
  return {
    get: () => view,
    subscribe: (f: () => void) => {
      listeners.add(f)
      stop ??= listen()
      return () => {
        listeners.delete(f)
        if (!listeners.size) { stop?.(); stop = undefined }
      }
    },
    selectProject: (project: string) => set({ project }),
    refresh,
  }
}

class Refused extends Error { constructor(message: string, public missing: string[]) { super(message) } }

/** 给界面看的错误说明：带上门禁缺少的内容 */
export const errorText = (e: unknown) => [(e as Error).message, ...(e instanceof Refused ? e.missing : [])].filter(Boolean).join('；')

export const readRunStatus = (run: string, signal: AbortSignal) => request('/api/do/run_status', {
  method: 'POST', headers: { 'Content-Type': 'application/json', 'X-AP-Web': '1' }, body: JSON.stringify({ run }), signal,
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
