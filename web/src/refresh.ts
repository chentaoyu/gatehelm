import type { State } from './store'

async function load(signal: AbortSignal) {
  const r = await fetch('/api/state', { cache: 'no-store', signal: AbortSignal.any([signal, AbortSignal.timeout(15000)]) })
  if (!r.ok) throw new Error('读取数据失败')
  const state = await r.json() as State
  if (!Array.isArray(state?.runs) || !Array.isArray(state.tasks)) throw new Error('后台返回了无法识别的内容')
  return state
}

/** 手动刷新至少等到点击之后发起的读取。取消、断线或读取失败都不能当成成功。 */
export function stateRefresh(publish: (state: State) => void, failed: () => void) {
  let active: AbortController | undefined
  let stale: AbortController | undefined
  let pending = false
  let timer: ReturnType<typeof setTimeout> | undefined
  let manual: { promise: Promise<void>; resolve: () => void; reject: (e: unknown) => void } | undefined

  const read = async (trailing: boolean) => {
    const mine = new AbortController()
    active = mine
    pending = false
    const requested = manual
    let state: State | undefined
    try {
      state = await load(mine.signal)
    } catch (e) {
      if (active === mine && requested) {
        requested.reject(e)
        manual = undefined
      }
    }
    if (stale === mine) stale = undefined
    if (active !== mine) return
    active = undefined
    clearTimeout(timer)
    // 首读期间来了变化就只用补读的结果。持续变化时每次补读都能更新画面，手动刷新也能结束。
    const result = pending && !trailing ? undefined : state
    if (result && requested) manual = undefined
    if (pending) void read(true)
    if (!state) failed()
    if (result) {
      publish(result)
      requested?.resolve()
    }
  }

  const sync = () => {
    if (!active) { void read(false); return }
    if (pending) return
    pending = true
    // 旧请求卡住时仍能追上变化。最多留一个只等结束、不能再写入的请求。
    if (!stale) timer = setTimeout(() => {
      stale = active
      void read(true)
    }, 1500)
  }
  const refresh = () => {
    if (manual) return manual.promise
    let resolve!: () => void, reject!: (e: unknown) => void
    const promise = new Promise<void>((ok, fail) => { resolve = ok; reject = fail })
    manual = { promise, resolve, reject }
    sync()
    return promise
  }
  const cancel = () => {
    clearTimeout(timer)
    active?.abort()
    stale?.abort()
    active = stale = undefined
    pending = false
    manual?.reject(new Error('刷新已中断'))
    manual = undefined
  }
  return { sync, refresh, cancel }
}
