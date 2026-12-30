/** 基于 fetch ReadableStream 的只读 SSE 客户端：支持同源身份头、AbortSignal 立即取消，不触碰全局 EventSource，也不做定时轮询兜底。 */

export interface StreamCallbacks {
  onEvent: (event: string, data: string) => void
  onJson?: (data: unknown) => void
  onHttpError?: (status: number, message: string) => void
  onError?: (err: unknown) => void
  onClose?: () => void
}

function parseFrames(buffer: string, onEvent: (event: string, data: string) => void, flush = false): string {
  const normalized = buffer.replace(/\r\n/g, '\n').replace(/\r/g, '\n')
  const blocks = normalized.split('\n\n')
  const rest = flush ? '' : (blocks.pop() ?? '')
  for (const block of blocks) {
    if (!block) continue
    let event = 'message'
    const data: string[] = []
    for (const line of block.split('\n')) {
      if (!line || line.startsWith(':')) continue
      const idx = line.indexOf(':')
      const field = idx < 0 ? line : line.slice(0, idx)
      const rawValue = idx < 0 ? '' : line.slice(idx + 1)
      const value = rawValue.startsWith(' ') ? rawValue.slice(1) : rawValue
      if (field === 'event') event = value || 'message'
      else if (field === 'data') data.push(value)
    }
    if (data.length > 0) onEvent(event, data.join('\n'))
  }
  return rest
}

export async function openEventStream(url: string, signal: AbortSignal, cb: StreamCallbacks): Promise<void> {
  try {
    const r = await fetch(url, {
      cache: 'no-store',
      headers: { Accept: 'text/event-stream', 'X-AP-Web': '1' },
      signal,
    })
    if (signal.aborted) return
    const contentType = (r.headers.get('content-type') ?? '').toLowerCase()
    if (!r.ok) {
      let message = `请求失败（HTTP ${r.status}）`
      if (contentType.includes('json')) {
        const body = await r.json().catch(() => undefined) as { error?: string } | undefined
        if (body?.error) message = body.error
      }
      if (!signal.aborted) cb.onHttpError?.(r.status, message)
      return
    }
    if (!contentType.includes('text/event-stream')) {
      if (contentType.includes('json')) {
        const data = await r.json().catch(() => undefined)
        if (!signal.aborted) {
          if (cb.onJson) cb.onJson(data)
          else cb.onHttpError?.(501, '后端不支持流式日志推送')
        }
        return
      }
      if (!signal.aborted) cb.onHttpError?.(501, '后端未返回事件流')
      return
    }
    if (!r.body) {
      const text = await r.text()
      if (!signal.aborted) {
        parseFrames(text, cb.onEvent, true)
        cb.onClose?.()
      }
      return
    }
    const reader = r.body.getReader()
    const decoder = new TextDecoder('utf-8')
    let buffer = ''
    try {
      for (;;) {
        const { done, value } = await reader.read()
        if (signal.aborted) return
        if (done) break
        buffer = parseFrames(buffer + decoder.decode(value, { stream: true }), cb.onEvent, false)
      }
      buffer += decoder.decode()
      if (!signal.aborted) {
        if (buffer) parseFrames(buffer, cb.onEvent, true)
        cb.onClose?.()
      }
    } finally {
      reader.cancel().catch(() => {})
      reader.releaseLock()
    }
  } catch (err) {
    if (!signal.aborted) cb.onError?.(err)
  }
}
