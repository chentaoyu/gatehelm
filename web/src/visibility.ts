/** 每段可见期只启动一次。进入页面缓存也暂停，恢复时可能没有 visibilitychange。 */
export function whileVisible(start: () => () => void) {
  let stop: (() => void) | undefined
  let away = false
  const update = () => {
    if (away || document.hidden) {
      stop?.()
      stop = undefined
    } else {
      stop ??= start()
    }
  }
  const hide = () => { away = true; update() }
  const show = () => { away = false; update() }
  document.addEventListener('visibilitychange', update)
  window.addEventListener('pagehide', hide)
  window.addEventListener('pageshow', show)
  update()
  return () => {
    document.removeEventListener('visibilitychange', update)
    window.removeEventListener('pagehide', hide)
    window.removeEventListener('pageshow', show)
    stop?.()
  }
}

/** 一次性详情读取。隐藏时取消，成功后不再随前后台切换重复读取。 */
export function readVisible<T>(load: (signal: AbortSignal) => Promise<T>, show: (data: T) => void, fail: () => void) {
  const unwatch = whileVisible(() => {
    const controller = new AbortController()
    const { signal } = controller
    load(signal).then((data) => {
      if (signal.aborted) return
      show(data)
      unwatch()
    }).catch(() => { if (!signal.aborted) fail() })
    return () => controller.abort()
  })
  return unwatch
}
