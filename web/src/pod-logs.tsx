import { ReloadOutlined } from '@ant-design/icons'
import { Alert, Button, Segmented, Select, Skeleton, Switch } from 'antd'
import { useCallback, useEffect, useRef, useState } from 'react'
import { stripAnsi } from './ansi'
import { onStreamState } from './live'
import { openEventStream } from './log-stream'
import { Mark } from './parts'
import { live } from './store'
import { whileVisible } from './visibility'

export interface PodInfo {
  name: string; kind: 'k8s' | 'docker'; phase: string; ready: string; restarts: number
  reason: string; node: string; startedAt: string; ip: string; containers: string[]
}

interface LogPayload {
  pod: string; container: string; previous: boolean; tail: number
  lines: number; truncated: boolean; text: string
  error?: string; notice?: string; unsupported?: string
}

function phaseTone(p: PodInfo): 'ok' | 'accent' | 'warn' | 'bad' | 'neutral' {
  if (p.reason && /CrashLoop|OOMKilled|Error|BackOff|Evicted|ExitCode/i.test(p.reason)) return 'bad'
  if (p.phase === 'Running' && p.ready.startsWith(p.ready.split('/')[1] || '1')) return 'ok'
  if (p.phase === 'Pending' || p.phase === 'Restarting') return 'accent'
  if (p.phase === 'Failed') return 'bad'
  return 'warn'
}

interface PanelProps { project: string; envKey: string; service: string }

/** 只读 Pod / 容器实例列表与脱敏运行日志面板（支持 K8s kubectl logs / Docker logs、--previous 崩溃前日志与按订阅流式跟随） */
export function PodLogsPanel(props: PanelProps) {
  // 换服务或环境时整体重建：旧状态与在途请求随卸载一起丢弃
  return <ServicePodLogs key={`${props.project}/${props.envKey}/${props.service}`} {...props} />
}

function ServicePodLogs({ project, envKey, service }: PanelProps) {
  const [pods, setPods] = useState<PodInfo[]>()
  const [unsupported, setUnsupported] = useState<string | null>(null)
  const [listErr, setListErr] = useState<string>('')
  const [selectedPod, setSelectedPod] = useState<string>('')
  const [selectedContainer, setSelectedContainer] = useState<string>('')
  const [tail, setTail] = useState<number>(200)
  const [previous, setPrevious] = useState<boolean>(false)
  const [autoFollow, setAutoFollow] = useState<boolean>(false)
  const [log, setLog] = useState<{ target: string; data: LogPayload } | null>(null)
  const [loadingLog, setLoadingLog] = useState<boolean>(false)
  const [followNote, setFollowNote] = useState<string>('')
  const [reloads, setReloads] = useState(0)

  const listReq = useRef<AbortController | null>(null)
  const logSeq = useRef(0)
  /** 最近一次已经返回结果的请求目标，停止跟随时不必重拉 */
  const settled = useRef('')
  const followScroll = useRef(true)
  const preRef = useRef<HTMLPreElement>(null)
  const baseUrl = `/api/services/${encodeURIComponent(project)}/${encodeURIComponent(envKey)}/${encodeURIComponent(service)}`

  const loadPods = useCallback(async () => {
    if (!live) {
      setUnsupported('原型模式仅演示界面；连接本机平台服务后自动拉取真实 K8s Pod 或 Docker 容器运行日志。')
      setPods([])
      return
    }
    listReq.current?.abort()
    const ac = listReq.current = new AbortController()
    setListErr('')
    setUnsupported(null)
    try {
      const r = await fetch(`${baseUrl}/pods`, { signal: ac.signal })
      const body = await r.json() as { pods?: PodInfo[]; unsupported?: string | null; error?: string }
      if (ac.signal.aborted) return
      if (!r.ok) { setListErr(body.error || '读取 Pod 列表失败'); setPods([]); return }
      setUnsupported(body.unsupported ?? null)
      const items = body.pods ?? []
      setPods(items)
      setSelectedPod((cur) => (items.some((x) => x.name === cur) ? cur : (items[0]?.name ?? '')))
    } catch (e) {
      if (!ac.signal.aborted) { setListErr((e as Error).message); setPods([]) }
    }
  }, [baseUrl])

  useEffect(() => {
    void loadPods()
    return () => listReq.current?.abort()
  }, [loadPods])

  const activePod = pods?.find((p) => p.name === selectedPod) ?? pods?.[0]
  const podName = activePod?.name ?? ''
  const container = activePod?.containers.includes(selectedContainer) ? selectedContainer : (activePod?.containers[0] ?? '')
  const showPrevious = previous && activePod?.kind === 'k8s'
  const target = JSON.stringify([podName, container, showPrevious, tail])
  // 只认当前目标的结果：切换的那一帧起就不会把旧日志挂在新标题下
  const logData = log?.target === target ? log.data : null

  useEffect(() => {
    setLog(null)
    setFollowNote('')
    settled.current = ''
    followScroll.current = true
  }, [target])

  const streaming = autoFollow && !showPrevious

  useEffect(() => {
    if (!live || !podName) return
    const wanted = `${target}#${reloads}`
    const scrollBottom = () => {
      requestAnimationFrame(() => {
        if (followScroll.current && preRef.current) preRef.current.scrollTop = preRef.current.scrollHeight
      })
    }
    const failed = (error: string): LogPayload => ({ pod: podName, container, previous: showPrevious, tail, lines: 0, truncated: false, text: '', error })

    if (!streaming) {
      setFollowNote('')
      if (settled.current === wanted) { setLoadingLog(false); return }
      const ac = new AbortController()
      const mine = ++logSeq.current
      const stale = () => ac.signal.aborted || mine !== logSeq.current
      setLoadingLog(true)
      const q = new URLSearchParams({
        pod: podName,
        tail: String(tail),
        ...(container ? { container } : {}),
        ...(showPrevious ? { previous: 'true' } : {}),
      })
      void (async () => {
        try {
          const r = await fetch(`${baseUrl}/logs?${q.toString()}`, { signal: ac.signal })
          const body = await r.json() as LogPayload
          if (stale()) return
          setLog({ target, data: r.ok ? body : failed(body.error || '拉取日志失败') })
          scrollBottom()
        } catch (e) {
          if (!stale()) setLog({ target, data: failed((e as Error).message) })
        } finally {
          if (!stale()) {
            settled.current = wanted
            setLoadingLog(false)
          }
        }
      })()
      return () => { ac.abort() }
    }

    // 实时跟随：仅页面可见且订阅期间保持一条只读跟随流；隐藏、切换、关闭或卸载立即断开并释放服务端跟随进程
    return whileVisible(() => {
      const mine = ++logSeq.current
      let controller: AbortController | undefined
      let ended = false
      const q = new URLSearchParams({
        pod: podName,
        tail: String(tail),
        ...(container ? { container } : {}),
      })
      const streamUrl = `${baseUrl}/logs/stream?${q.toString()}`
      const apply = (raw: unknown) => {
        const body = raw as Partial<LogPayload> | undefined
        if (!body || typeof body.text !== 'string') return false
        setLog({ target, data: body as LogPayload })
        settled.current = wanted
        setLoadingLog(false)
        setFollowNote('')
        scrollBottom()
        return true
      }
      const connect = () => {
        controller?.abort()
        const ac = controller = new AbortController()
        const stale = () => ac.signal.aborted || mine !== logSeq.current
        setLoadingLog(true)
        setFollowNote('')
        void openEventStream(streamUrl, ac.signal, {
          onEvent(event, raw) {
            if (stale()) return
            let body: unknown
            try { body = JSON.parse(raw) } catch { return }
            if (event === 'snapshot' || event === 'log') {
              apply(body)
            } else if (event === 'done') {
              ended = true
              apply(body)
              setFollowNote('容器日志流已结束')
            } else if (event === 'error') {
              ended = true
              const err = (body as { error?: string })?.error
              setLog({ target, data: failed(err || '拉取日志失败') })
              setLoadingLog(false)
            }
          },
          onJson(data) {
            if (stale()) return
            ended = true
            if (!apply(data)) setLoadingLog(false)
          },
          onHttpError(status, message) {
            if (stale()) return
            ended = true
            setLog({ target, data: failed(message || `日志跟随失败（HTTP ${status}）`) })
            setLoadingLog(false)
          },
          onError() {
            if (stale()) return
            setLoadingLog(false)
            if (!ended) setFollowNote('日志流已断开，等待服务恢复后自动重连')
          },
          onClose() {
            if (stale()) return
            setLoadingLog(false)
            if (!ended) setFollowNote('日志流已断开，等待服务恢复后自动重连')
          },
        })
      }
      const unsub = onStreamState((connected) => {
        if (connected && !ended) connect()
      })
      connect()
      return () => {
        ended = true
        unsub()
        controller?.abort()
      }
    })
  }, [baseUrl, target, podName, container, showPrevious, tail, streaming, reloads])

  if (pods === undefined) return <Skeleton active paragraph={{ rows: 4 }} />
  if (unsupported) return <Alert type="info" showIcon title="无容器/Pod 运行实例" description={unsupported} />
  if (listErr) return <Alert type="warning" showIcon title="无法读取 Pod 列表" description={listErr} action={<Button size="small" onClick={() => void loadPods()}>重试</Button>} />
  if (!pods.length) return <Alert type="info" showIcon title={`服务 ${service} 当前没有运行中的 Pod 或容器`} action={<Button size="small" onClick={() => void loadPods()}>刷新</Button>} />

  return (
    <div className="stack" style={{ gap: 10 }}>
      <div>
        <div className="between" style={{ marginBottom: 6 }}>
          <span className="wb-subhead" style={{ marginBottom: 0 }}>运行实例（{pods.length}）</span>
          <Button size="small" type="text" icon={<ReloadOutlined />} onClick={() => { void loadPods(); setReloads((n) => n + 1) }}>刷新</Button>
        </div>
        <div className="picks" role="listbox" aria-label="Pod 实例列表">
          {pods.map((p) => (
            <button type="button" key={p.name} aria-pressed={p.name === activePod?.name} onClick={() => setSelectedPod(p.name)}>
              <span className="mono">{p.name}</span>
              <Mark tone={phaseTone(p)}>{p.reason || p.phase}</Mark>
              <span className="mono muted">就绪 {p.ready}</span>
              <span className="muted">{p.restarts > 0 ? `重启 ${p.restarts} 次` : p.node || p.kind}</span>
            </button>
          ))}
        </div>
      </div>

      {activePod && (
        <>
          <div className="between" style={{ gap: 6 }}>
            <div className="between" style={{ justifyContent: 'flex-start', gap: 6 }}>
              {activePod.containers.length > 1 && (
                <Select size="small" aria-label="选择容器" value={container} onChange={setSelectedContainer} style={{ minWidth: 110 }}
                  options={activePod.containers.map((c) => ({ value: c, label: c }))} />
              )}
              <Segmented size="small" value={tail} onChange={(v) => setTail(Number(v))}
                options={[{ label: '200 行', value: 200 }, { label: '500 行', value: 500 }]} />
              {activePod.kind === 'k8s' && (
                <label className="meta" style={{ cursor: 'pointer' }}>
                  <Switch size="small" checked={previous} onChange={setPrevious} />
                  <span>崩溃前日志</span>
                </label>
              )}
            </div>
            <label className="meta" style={{ cursor: showPrevious ? 'not-allowed' : 'pointer' }} title={showPrevious ? '崩溃前日志为静态历史，不支持实时跟随' : undefined}>
              <Switch size="small" checked={streaming} disabled={showPrevious} onChange={setAutoFollow} />
              <span>实时跟随</span>
            </label>
          </div>

          {logData?.notice && <Alert type="info" showIcon title={logData.notice} />}
          {followNote && !logData?.error && <Alert type="info" showIcon title={followNote} />}
          {logData?.error && <Alert type="error" showIcon title="拉取日志失败" description={logData.error} />}
          {!logData?.error && !logData?.notice && (
            <div>
              <div className="between" style={{ marginBottom: 4, fontSize: 11 }}>
                <span className="mono muted">{podName}{container ? ` / ${container}` : ''}{showPrevious ? ' (--previous)' : ''}</span>
                <span className="muted">{loadingLog || !logData ? '拉取中…' : `${logData.lines} 行${logData.truncated ? '（已截断，敏感信息自动脱敏）' : ' · 已自动脱敏'}`}</span>
              </div>
              <pre
                ref={preRef}
                className="log"
                tabIndex={0}
                aria-label="Pod 运行日志"
                style={{ maxHeight: 300 }}
                onScroll={(e) => {
                  const x = e.currentTarget
                  followScroll.current = x.scrollHeight - x.scrollTop - x.clientHeight < 40
                }}
              >
                {logData ? (stripAnsi(logData.text) || '（暂无输出）') : '加载中…'}
              </pre>
            </div>
          )}
        </>
      )}
    </div>
  )
}
