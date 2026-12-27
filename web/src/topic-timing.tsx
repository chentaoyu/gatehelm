import { Button, Card } from 'antd'
import { useEffect, useState } from 'react'
import { errorText, readTopicTiming } from './live'
import { clock, day } from './model'
import { Mark } from './parts'

const stages = {
  dispatchWait: ['派工前等待', 'var(--muted)'],
  development: ['开发到全部关闭', 'var(--accent)'],
  integration: ['集成验证', 'color-mix(in srgb, var(--accent) 45%, var(--text))'],
  mergeWait: ['等合入', 'var(--warn)'],
  effectWait: ['等生效', 'var(--ok)'],
}
const parts = {
  test: '执行测试', queue: '测试排队', review: '独立审查', rework: '返工',
  development: '开发', userWait: '等主会话处理', mergeWait: '等合入', handoff: '交接等待',
}
type Part = keyof typeof parts
type Metrics = {
  totalMs: number
  partsMs: Record<Part, number>
  trialMs: { test: number; queue: number }
  shares?: Record<Part, number | null>
  flowEfficiency: number | null
  bottleneck: Part | null
}
type Batch = {
  batch: number
  topic: string
  integration: string | null
  failures: number
  totalMs: number
  stages: { key: keyof typeof stages; ms: number }[]
  effect: { status: string }
}
type Timing = {
  topic: string
  status: string
  asOf: number
  batches: Batch[]
  tasks: (Metrics & { task: string; batch: number; startedAt: number | null })[]
  summary: Metrics & { wallMs: number; cancelledCount: number }
}

function elapsed(ms: number) {
  if (ms < 1000) return ms ? `${ms} 毫秒` : '0 秒'
  const sec = Math.floor(ms / 1000)
  const min = Math.floor(sec / 60)
  const hr = Math.floor(min / 60)
  if (hr >= 24) return `${Math.floor(hr / 24)} 天 ${hr % 24} 小时 ${min % 60} 分`
  if (hr) return `${hr} 小时 ${min % 60} 分`
  if (min) return `${min} 分 ${sec % 60} 秒`
  return `${sec} 秒`
}

function percent(ms: number, total: number, share?: number | null) {
  if (!total) return '占比暂无'
  const value = (share ?? ms / total) * 100
  if (ms && value < 0.1) return '<0.1%'
  if (ms < total && value > 99.9) return '>99.9%'
  return `${Number(value.toFixed(1))}%`
}

function BatchTiming({ batch: b, topic, archived }: { batch: Batch; topic: string; archived: boolean }) {
  const longest = Math.max(...b.stages.map((s) => s.ms))
  const ongoing = !archived && ['未合入', '等待上线'].includes(b.effect.status)
  const label = `第 ${b.batch} 批`
  return (
    <section aria-label={`${label}交付阶段`} className="stack" style={{ gap: 8 }}>
      <div className="between">
        <strong>{label} · {elapsed(b.totalMs)}</strong>
        <div className="meta">
          {b.topic !== topic && <span>随 {b.topic} 合入</span>}
          {b.integration && <span className="mono">{b.integration}</span>}
          {b.failures > 0 && <Mark tone="warn">集成失败 {b.failures} 次</Mark>}
          <span>{b.effect.status === '未记录' ? '生效时间未记录，计至合入' : b.effect.status}</span>
        </div>
      </div>
      {b.totalMs > 0 && (
        <div role="img" aria-label={`${label}时间条，` + b.stages.map(({ key, ms }) =>
          `${stages[key][0]} ${elapsed(ms)} ${percent(ms, b.totalMs)}`).join('，')}
          style={{ display: 'flex', height: 10, borderRadius: 5, overflow: 'hidden' }}>
          {b.stages.map(({ key, ms }) => (
            <span key={key} style={{ width: `${ms / b.totalMs * 100}%`, background: stages[key][1] }} />
          ))}
        </div>
      )}
      <ol style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 148px), 1fr))', gap: 10, padding: 0, margin: 0, listStyle: 'none' }}>
        {b.stages.map(({ key, ms }, i) => (
          <li key={key} style={{ borderLeft: `3px solid ${stages[key][1]}`, paddingLeft: 8 }}>
            <div>{i + 1}. {stages[key][0]}</div>
            <div className="meta"><span>{elapsed(ms)}</span><strong>{percent(ms, b.totalMs)}</strong></div>
            {ms > 0 && ms === longest && <Mark tone="warn">最慢阶段</Mark>}
            {ongoing && i === b.stages.length - 1 && <Mark tone="accent">进行中</Mark>}
          </li>
        ))}
      </ol>
    </section>
  )
}

function TaskParts({ metrics: m, name }: { metrics: Metrics; name: string }) {
  if (!m.totalMs) return <div className="muted">暂无任务用时，无法计算占比和流动效率。</div>
  return (
    <div className="stack" style={{ gap: 8 }}>
      <div className="meta">
        {m.bottleneck && <Mark tone="warn">最慢环节 · {parts[m.bottleneck]}</Mark>}
        {m.flowEfficiency != null && <span>流动效率 {(m.flowEfficiency * 100).toFixed(1)}%</span>}
      </div>
      <dl aria-label={`${name}环节用时与占比`} style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 220px), 1fr))', margin: 0, gap: '4px 20px' }}>
        {(Object.keys(parts) as Part[]).map((key) => {
          const ms = m.partsMs[key]
          const trial = key === 'test' || key === 'queue' ? m.trialMs[key] : 0
          return (
            <div key={key} className="between" style={{ borderTop: '1px solid var(--line)', paddingTop: 4 }}>
              <dt>{parts[key]}</dt>
              <dd style={{ margin: 0, textAlign: 'right' }}>
                {elapsed(ms)} · {percent(ms, m.totalMs, m.shares?.[key])}
                {trial > 0 && <div className="muted">其中试跑 {elapsed(trial)}</div>}
              </dd>
            </div>
          )
        })}
      </dl>
    </div>
  )
}

function Breakdown({ timing: t }: { timing: Timing }) {
  const { summary, tasks } = t
  return (
    <section aria-label="交付耗时" className="stack" style={{ fontVariantNumeric: 'tabular-nums' }}>
      <div>
        <div className="between">
          <strong>主题总耗时 {elapsed(summary.wallMs)}</strong>
          <span className="muted">{t.status === 'archived' && '已归档 · '}查询于 {day(t.asOf)} {clock(t.asOf)}</span>
        </div>
        <div className="muted">时间包含夜间和非工作日。各阶段占比按本批耗时计算。</div>
      </div>
      {t.batches.map((b) => <BatchTiming key={b.batch} batch={b} topic={t.topic} archived={t.status === 'archived'} />)}
      <div className="stack" style={{ borderTop: '1px solid var(--line)', paddingTop: 10, gap: 8 }}>
        <strong>{tasks.length ? `任务累计用时 ${elapsed(summary.totalMs)} · ${tasks.length} 个任务` : '没有任务参与统计'}</strong>
        <div className="muted">
          并行任务的用时会累加，可能超过主题总耗时。汇总占比按任务累计用时计算。
          {summary.cancelledCount > 0 && `已排除 ${summary.cancelledCount} 个已取消任务。`}
        </div>
        {tasks.length > 0 && <TaskParts metrics={summary} name="任务汇总" />}
        {tasks.map((t) => (
          <details key={t.task}>
            <summary style={{ cursor: 'pointer', paddingBlock: 4 }}>
              <strong className="mono">{t.task}</strong> · 第 {t.batch} 批 · {t.startedAt == null ? '尚未派工' : elapsed(t.totalMs)} · 环节明细
            </summary>
            <TaskParts metrics={t} name={t.task} />
          </details>
        ))}
      </div>
    </section>
  )
}

// 父级按主题编号重建组件，切换时立即清空旧数据，并取消仍在途的读取。
export function TopicTiming({ topic }: { topic: string }) {
  const [attempt, setAttempt] = useState(0)
  const [data, setData] = useState<Timing>()
  const [error, setError] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    readTopicTiming(topic, signal).then((response) => {
      const result = response as Timing
      if (result?.topic !== topic || !result.summary || !Array.isArray(result.batches) || !Array.isArray(result.tasks)) {
        throw new Error('后台返回的主题耗时数据不完整')
      }
      if (!signal.aborted) setData(result)
    }).catch((e) => {
      if (!signal.aborted) setError(errorText(e))
    })
    return () => controller.abort()
  }, [topic, attempt])

  const reload = () => {
    setData(undefined)
    setError('')
    setAttempt((n) => n + 1)
  }
  return (
    <Card size="small" title="交付耗时" style={{ overflowWrap: 'anywhere' }}
      extra={data && <Button size="small" onClick={reload}>刷新耗时</Button>}>
      {error ? (
        <div role="alert" className="between">
          <span>读取交付耗时失败。{error}</span>
          <Button size="small" onClick={reload}>重试</Button>
        </div>
      ) : data ? <Breakdown timing={data} /> : <div role="status">正在读取交付耗时…</div>}
    </Card>
  )
}
