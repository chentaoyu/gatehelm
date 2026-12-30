import { CheckCircleFilled, ClockCircleOutlined, CloseCircleFilled, LoadingOutlined, MinusCircleOutlined, PauseCircleOutlined } from '@ant-design/icons'
import { Link, useParams } from '@tanstack/react-router'
import { Alert, Button, Card, Image, Result, Table } from 'antd'
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { stripAnsi } from '../ansi'
import { openEventStream } from '../log-stream'
import { clock, day } from '../model'
import { onStreamState, readRunStatus } from '../live'
import { RUN, bytes, missingForVerify, queueLabel, receipt, type Artifact, type Run, type StepState } from '../pipeline'
import { Mark, SourceTag } from '../parts'
import { live, useScoped, useStore } from '../store'
import { readVisible, whileVisible } from '../visibility'

export const icon: Record<StepState, React.ReactNode> = {
  pass: <CheckCircleFilled style={{ color: 'var(--ok)' }} />, fail: <CloseCircleFilled style={{ color: 'var(--bad)' }} />,
  running: <LoadingOutlined style={{ color: 'var(--accent)' }} />, waiting: <PauseCircleOutlined style={{ color: 'var(--warn)' }} />,
  pending: <ClockCircleOutlined className="muted" />, skipped: <MinusCircleOutlined className="muted" />,
}
export const word: Record<StepState, string> = { pass: '通过', fail: '失败', running: '运行中', waiting: '等待主会话处理', pending: '未开始', skipped: '已跳过' }
const total = (r: Run) => r.artifacts.reduce((a, x) => a + x.bytes, 0)
const tests = (r: Run) => (r.tests ? `${r.tests.passed}/${r.tests.total} 通过${r.tests.failed ? `，${r.tests.failed} 失败` : ''}` : '—')

function RunStatusMark({ run }: { run: Run }) {
  return <Mark tone={run.queue ? 'neutral' : RUN[run.status]}>{run.queue ? queueLabel(run.queue) : run.status === '等待批准' ? '等待主会话处理' : run.status}</Mark>
}

export function Runs() {
  const { runs } = useScoped()
  return (
    <Card size="small" title={`流水线（${runs.length}）`}>
      <Table<Run> rowKey="id" size="small" pagination={{ pageSize: 20, hideOnSinglePage: true }} scroll={{ x: 820 }} dataSource={runs} locale={{ emptyText: '还没有运行过流水线' }} columns={[
        { title: '编号', width: 90, render: (_, r) => <Link to="/runs/$id" params={{ id: r.id }}>{r.id}</Link> },
        { title: '状态', width: 100, render: (_, r) => <RunStatusMark run={r} /> },
        { title: '类型', width: 110, render: (_, r) => (r.trial ? `${r.kind}（试跑）` : r.kind) },
        { title: '对象', render: (_, r) => (r.task ? <Link to="/task/$id" params={{ id: r.task }}>{r.task}</Link> : <Link to="/releases">{r.release}</Link>) },
        { title: '提交', width: 100, render: (_, r) => <span className="mono">{r.commit}</span> },
        { title: '测试', render: (_, r) => tests(r) },
        { title: '由谁启动', dataIndex: 'trigger', width: 110 },
        { title: '开始', width: 130, render: (_, r) => <span className="mono">{day(r.startedAt)} {clock(r.startedAt)}</span> },
      ]} />
    </Card>
  )
}

function Preview({ a }: { a: Artifact }) {
  if (a.type === '图片') return <Image src={a.url} alt={a.name} style={{ maxWidth: '100%', borderRadius: 6 }} />
  if (a.type === '视频') return <video src={a.url} controls preload="metadata" aria-label={a.name} style={{ width: '100%', borderRadius: 6 }} />
  return <TextFile a={a} />
}

const SHOW = 200_000
export function TextFile({ a }: { a: Artifact }) {
  const [text, setText] = useState(() => (a.text === undefined ? undefined : stripAnsi(a.text) || '（没有输出）'))
  const { url, text: inline } = a
  useEffect(() => {
    if (inline !== undefined) { setText(stripAnsi(inline) || '（没有输出）'); return }
    if (!url) return
    return readVisible(async (signal) => {
      const r = await fetch(url, { signal })
      if (!r.ok) throw new Error()
      return stripAnsi(await r.text())
    }, (clean) => {
      setText(clean.length > SHOW ? `只显示最后一部分，完整内容请点“打开原文件”\n…\n${clean.slice(-SHOW)}` : clean || '（没有输出）')
    }, () => setText('读取失败，文件可能已到期清理'))
  }, [inline, url])
  return <pre className="log" tabIndex={0} aria-label={a.name}>{text ?? '正在读取…'}</pre>
}

interface LiveLogData {
  step: string
  text: string
  bytes: number
}

/** 正在执行的步骤的日志，经原生文件变更与状态事件流推送。停在末尾时自动跟随，向上翻看时不打断 */
export function LiveLog({ id, step }: { id: string; step?: number }) {
  const url = `/api/runs/${id}/log/stream${step === undefined ? '' : `?step=${step}`}`
  return <LogTail key={url} url={url} />
}

function LogTail({ url }: { url: string }) {
  const [log, setLog] = useState<LiveLogData>()
  const [notice, setNotice] = useState('')
  const box = useRef<HTMLPreElement>(null)
  const follow = useRef(true)
  const previous = useRef<string>(undefined)
  useEffect(() => whileVisible(() => {
    let controller: AbortController | undefined
    let ended = false
    const apply = (raw: unknown) => {
      const data = raw as Partial<LiveLogData> | undefined
      if (!data || typeof data.text !== 'string') return false
      setLog({ step: typeof data.step === 'string' ? data.step : '', text: data.text, bytes: typeof data.bytes === 'number' ? data.bytes : 0 })
      setNotice('')
      return true
    }
    const connect = () => {
      controller?.abort()
      const ac = controller = new AbortController()
      void openEventStream(url, ac.signal, {
        onEvent(event, raw) {
          if (ac.signal.aborted) return
          let payload: unknown
          try { payload = JSON.parse(raw) } catch { return }
          if (event === 'snapshot' || event === 'log') {
            apply(payload)
          } else if (event === 'done') {
            ended = true
            apply(payload)
          } else if (event === 'error') {
            const msg = (payload as { error?: string })?.error
            setNotice(msg || '实时日志流读取失败')
          }
        },
        onJson(data) {
          if (ac.signal.aborted) return
          ended = true
          if (!apply(data)) setNotice('当前后台不支持运行日志流式推送')
        },
        onHttpError(status, message) {
          if (ac.signal.aborted) return
          ended = true
          setNotice(message || `实时日志请求失败（HTTP ${status}）`)
        },
        onError() {
          if (!ac.signal.aborted && !ended) setNotice('实时日志连接已断开，等待服务恢复后自动续连')
        },
        onClose() {
          if (!ac.signal.aborted && !ended) setNotice('实时日志连接已断开，等待服务恢复后自动续连')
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
  }), [url])
  useLayoutEffect(() => {
    if (previous.current !== log?.step) follow.current = true
    previous.current = log?.step
    if (follow.current && box.current) box.current.scrollTop = box.current.scrollHeight
  }, [log])
  return (
    <Card size="small" title={`实时日志${log?.step ? ` · ${log.step}` : ''}`} extra={<span className="muted">{log ? `${bytes(log.bytes)}，显示末尾` : ''}</span>}>
      {notice && <Alert type="warning" showIcon title={notice} style={{ marginBottom: 8 }} />}
      <pre ref={box} className="log" tabIndex={0} aria-label="实时日志" onScroll={(e) => { const x = e.currentTarget; follow.current = x.scrollHeight - x.scrollTop - x.clientHeight < 40 }}>{stripAnsi(log?.text ?? '') || '还没有输出'}</pre>
    </Card>
  )
}

export const took = (s: number) => (s >= 60 ? `${Math.floor(s / 60)} 分 ${Math.round(s % 60)} 秒` : `${s} 秒`)

function QueueNotice({ since }: { since: number }) {
  const [now, setNow] = useState(Date.now)
  useEffect(() => whileVisible(() => {
    setNow(Date.now())
    const timer = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(timer)
  }), [])
  return <Alert type="info" showIcon title="前面的测试结束后自动开始" description={`已排队 ${took(Math.max(0, Math.floor((now - since) / 1000)))}`} />
}

/** 真实后台时显示 Agent 实际收到的回执，示例数据时在本地生成 */
function useReceipt(run?: Run) {
  const [result, setResult] = useState<{ key: string; text: string }>()
  const id = run?.id
  const key = run && `${run.id} ${run.status} ${run.steps.map((s) => s.state).join()}`
  useEffect(() => {
    if (!id || !key || !live) return
    return readVisible((signal) => readRunStatus(id, signal),
      (r) => setResult({ key, text: JSON.stringify(r) }),
      () => setResult({ key, text: '读取失败' }))
  }, [id, key])
  if (!live) return run ? receipt(run) : ''
  return result && result.key === key ? result.text : '正在读取…'
}

/** 先看失败步骤的日志，没有失败时看测试日志，准备步骤的日志放在最后 */
function first(run: Run) {
  const failed = run.steps.find((s) => s.state === 'fail')?.name
  return run.artifacts.find((a) => failed && a.name.startsWith(failed)) ?? run.artifacts.find((a) => a.name.includes('测试') && !a.name.startsWith('准备')) ?? run.artifacts[0]
}

/** 一次部署从准备到结束的完整时间线：谁做了什么、每一步何时开始、用了多久 */
export function ReleaseTimeline({ id }: { id: string }) {
  const { runs, events } = useStore()
  const own = runs.filter((r) => r.release === id)
  const rows = [
    ...events.filter((e) => new RegExp(`${id}(?!\\d)`).test(e.text)).map((e) => ({ key: `e${e.seq}`, time: e.time, order: e.seq, mark: <SourceTag value={e.source} />, text: <>{e.text}<span className="meta">{e.actor}</span></> })),
    ...own.flatMap((r) => r.steps.map((s, i) => ({ r, s, i })).filter(({ s }) => s.startedAt).map(({ r, s, i }) => ({
      key: `${r.id}-${i}`, time: s.startedAt!, order: i, mark: icon[s.state],
      text: <>{s.name}<span className="meta"><Link to="/runs/$id" params={{ id: r.id }}>{r.id} {s.state === 'running' ? '看实时日志' : '日志'}</Link><span>{s.seconds !== undefined && s.state !== 'running' ? took(s.seconds) : word[s.state]}</span></span></>,
    }))),
  ].sort((a, b) => a.time - b.time || a.order - b.order)
  if (!rows.length) return <div className="empty">还没有记录</div>
  return <ul className="feed" aria-label={`${id} 的时间线`}>{rows.map((x) => <li key={x.key}><span className="mono muted">{clock(x.time)}</span><span>{x.mark}</span><span className="feed-text">{x.text}</span></li>)}</ul>
}

export function RunPage() {
  const { id } = useParams({ from: '/runs/$id' })
  const run = useStore().runs.find((r) => r.id === id)
  const [open, setOpen] = useState<string>()
  const told = useReceipt(run)
  if (!run) return <Result status="404" title="没有这次运行" extra={<Link to="/runs">返回流水线</Link>} />
  const shown = run.artifacts.find((a) => a.id === open) ?? first(run)
  return (
    <div className="stack">
      <div>
        <Link to="/runs">← 流水线</Link>
        <div className="between" style={{ marginTop: 8, justifyContent: 'flex-start' }}><h1 className="h1">{run.id} · {run.kind}</h1><RunStatusMark run={run} />{run.trial && <Mark tone="neutral">试跑，不能用来关闭任务</Mark>}</div>
        <div className="meta" style={{ marginTop: 8 }}>
          {run.task ? <Link to="/task/$id" params={{ id: run.task }}>{run.task}</Link> : <Link to="/releases">{run.release}</Link>}
          <span className="mono">{run.commit}</span><span>{run.trigger} 启动</span><span>{day(run.startedAt)} {clock(run.startedAt)}</span><span>测试 {tests(run)}</span>
        </div>
      </div>
      {run.failures?.map((f) => <Alert key={f.name} type="error" showIcon title={`失败：${f.name}`} description={f.message} />)}
      {!!run.moreFailures && <div className="muted">另有 {run.moreFailures} 项失败，见测试报告</div>}
      {run.status === '等待批准' && <Alert type="warning" showIcon title="部署尚未开始，由主会话处理" action={<Link to="/releases">查看发布</Link>} />}
      {run.queue && <QueueNotice since={run.queue.since} />}
      <div className="split">
        <div className="stack">
          {live && run.status === '运行中' && !run.queue && <LiveLog key={run.steps.findIndex((s) => s.state === 'running')} id={run.id} />}
          <Card size="small" title={`运行结果（${run.artifacts.length} 份，${bytes(total(run))}）`}>
            {shown ? <div className="stack" style={{ gap: 12 }}>
              <div className="between" style={{ justifyContent: 'flex-start' }}>
                {run.artifacts.map((a) => <Button key={a.id} size="small" aria-pressed={a.id === shown.id} type={a.id === shown.id ? 'primary' : 'default'} onClick={() => setOpen(a.id)}>{a.name}</Button>)}
              </div>
              <Preview key={shown.id} a={shown} />
              <div className="meta"><span className="mono">{shown.id}</span><span>{shown.type} · {bytes(shown.bytes)}</span><span>保留 {shown.keep}</span>{live && <a href={shown.url} target="_blank" rel="noreferrer">打开原文件</a>}</div>
            </div> : <div className="empty">运行结束后，日志、截图和录像会保存在这里</div>}
          </Card>
          <Card size="small" title="Agent 只收到这些" extra={<span className="muted">{bytes(new TextEncoder().encode(told).length)}</span>}>
            <pre className="log" tabIndex={0} aria-label="Agent 收到的回执">{told}</pre>
            <div className="muted" style={{ marginTop: 8 }}>完整内容 {bytes(total(run))} 留在平台，不进入 Agent 的上下文。</div>
          </Card>
        </div>
        <Card size="small" title="步骤">
          <ul className="rows">{run.steps.map((s) => <li key={s.name}><div className="between"><span>{icon[s.state]} {s.name}</span><span className="muted">{s.seconds && s.state !== 'pending' ? took(s.seconds) : word[s.state]}</span></div>{s.startedAt && <div className="meta"><span className="mono">{clock(s.startedAt)} 开始</span></div>}</li>)}</ul>
        </Card>
      </div>
    </div>
  )
}

/** 任务详情里的流水线卡片 */
export function TaskRuns({ id }: { id: string }) {
  const { runs, tasks } = useStore()
  const task = tasks.find((t) => t.id === id)!
  const own = runs.filter((r) => r.task === id)
  const missing = missingForVerify(task)
  const active = task.status === 'running' || task.status === 'review' || task.status === 'accept'
  return (
    <Card size="small" title="验证流水线">
      <div className="stack" style={{ gap: 8 }}>
        {task.testReview && <div><span className="muted">测试代码：</span>{task.testReview.reviewedHash === task.testReview.currentHash ? `${task.testReview.by} 已查验` : `${task.testReview.by} 查验后又有改动`}</div>}
        {active && missing.map((m) => <div key={m} className="muted">还不能运行：{m}</div>)}
        {own.length ? <ul className="rows">{own.map((r) => <li key={r.id}><div className="between"><span><Link to="/runs/$id" params={{ id: r.id }}>{r.id}</Link> <span className="mono muted">{r.commit}</span> {tests(r)}</span><RunStatusMark run={r} /></div></li>)}</ul> : <div className="empty">还没有运行过</div>}
      </div>
    </Card>
  )
}
