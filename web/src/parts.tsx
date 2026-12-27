import { Link } from '@tanstack/react-router'
import { Alert, Card, Tooltip } from 'antd'
import type { ReactNode } from 'react'
import { RELEASE, releaseLabel, type ReleaseStatus, RISK, SOURCE, STATUS, clock, day, isClosed, missingForClose, type LogEvent, type Risk, type Source, type Status, type Task, type Tone } from './model'
import { progress } from './progress'
import { store, useScoped, useStore } from './store'

export const Mark = ({ tone, children }: { tone: Tone; children: ReactNode }) => <span className={`mark ${tone}`}>{children}</span>
export const StatusTag = ({ value }: { value: Status }) => <Mark tone={STATUS[value].tone}>{STATUS[value].label}</Mark>
export const ReleaseTag = ({ status }: { status: ReleaseStatus }) => <Mark tone={RELEASE[status]}>{releaseLabel(status)}</Mark>
export const RiskTag = ({ value }: { value: Risk }) => <Mark tone={RISK[value].tone}>{RISK[value].label}</Mark>
export const SourceTag = ({ value }: { value: Source }) => (
  <Tooltip title={SOURCE[value].hint}><span className={`mark ${SOURCE[value].tone}`}>{SOURCE[value].label}</span></Tooltip>
)

export function MigrationNotice({ migrations, before, added }: { migrations?: string[]; before?: string[]; added?: string[] }) {
  if (!migrations?.length) return null
  return <Alert type="warning" showIcon title={`包含 ${migrations.length} 个数据库迁移`} description={<>
    {migrations.map((m) => <div key={m} className="mono">{m}</div>)}
    <div>退回只恢复服务版本，数据库改动会保留。{before?.length === 0 && '没有备份步骤。'}</div>
    {!!added?.length && <div>迁移需要一起部署 {added.join('、')}。</div>}
  </>} />
}

export function TaskCard({ task, onPeek }: { task: Task; onPeek?: (id: string) => void }) {
  const { tasks } = useStore()
  const passed = task.criteria.filter((c) => c.state === 'pass').length
  const active = task.dispatches.find((d) => d.state !== 'finished')
  const missing = task.status === 'accept' ? missingForClose(task).length : 0
  const cancelled = task.cancelledDependencies ?? []
  const waiting = isClosed(task) ? [] : (task.dependsOn ?? []).filter((id) => { const d = tasks.find((t) => t.id === id); return !d || (d.status !== 'cancelled' && !isClosed(d)) })
  return (
    <div className="card">
      <div className="meta"><span className="mono">{task.id}</span>{task.milestone && <Mark tone="neutral">{task.milestone}</Mark>}<RiskTag value={task.risk} /></div>
      <Link to="/task/$id" params={{ id: task.id }} className="card-title">{task.title}</Link>
      <div className="between">
        <div className="meta">
          <span>{task.criteria.length ? `验收 ${passed}/${task.criteria.length}` : '还没有验收标准'}</span>
          {active && <span>{active.tool} · {active.state === 'lost' ? '需要核实' : `${active.minutes} 分钟`}</span>}
          {task.status === 'accept' && <span>{missing ? `还缺 ${missing} 项` : '待主会话关闭'}</span>}
          {cancelled.length > 0 && <Mark tone="warn">依赖已取消：{cancelled.join('、')}</Mark>}
          {waiting.length > 0 && <span>等待 {waiting.join('、')}</span>}
        </div>
        {onPeek && <button type="button" className="wb-peek-btn" aria-label={`检视 ${task.id}`} onClick={() => onPeek(task.id)}>检视</button>}
      </div>
      {task.blockedReason && <div className="reason">{task.blockedReason}</div>}
    </div>
  )
}

export function Feed({ events, limit }: { events: LogEvent[]; limit?: number }) {
  const list = [...events].reverse().slice(0, limit)
  if (!list.length) return <div className="empty">没有符合条件的日志</div>
  return (
    <ul className="feed">
      {list.map((e) => (
        <li key={e.seq} className={e.source}>
          <span className="mono muted">{clock(e.time)}</span>
          <SourceTag value={e.source} />
          <span className="feed-text">
            {e.text}
            <span className="meta">{e.actor}{e.task && <Link to="/task/$id" params={{ id: e.task }}>{e.task}</Link>}</span>
          </span>
        </li>
      ))}
    </ul>
  )
}

export function Activity() {
  const { events } = useScoped()
  return <Card size="small" title="实时动态" extra={<Link to="/logs">全部日志</Link>}><Feed events={events} limit={8} /></Card>
}

export function Offline() {
  const { connected, syncedAt } = useScoped()
  if (connected) return null
  return <Alert banner type="warning" title={`连接已断开。画面停在 ${clock(syncedAt)}，不是实时数据，恢复后会自动补齐。`} />
}

export function TaskOwner({ task }: { task: Task }) {
  if (isClosed(task) || task.status === 'cancelled') return null
  const active = task.dispatches.find((d) => d.state === 'running')
  return <span className="muted">{active ? `${active.tool} · ${active.kind}中` :
    task.status === 'review' ? '由主会话跟进，等待独立审查' : '由主会话处理'}</span>
}

export function useInboxCount() {
  return progress(useScoped()).length
}

export function InboxList({ onNavigate }: { onNavigate?: () => void }) {
  const items = progress(useScoped())
  if (!items.length) return <div className="empty">暂无进展或需要关注的事项</div>
  return <ul className="rows progress-list" aria-label="最近进展与需要关注">
    {items.map(({ kind, id, status, title, at, attention }) => (
      <li key={`${kind}-${id}-${status}`}>
        <div className="between">
          <Mark tone={attention || status === '已回退' ? 'warn' : 'ok'}>{status}</Mark>
          {at > 0 && <span className="muted">{day(at)} {clock(at).slice(0, 5)}</span>}
        </div>
        <div>{kind === 'task' ? <Link to="/task/$id" params={{ id }} onClick={onNavigate}>{id}</Link>
          : kind === 'topic' ? <Link to="/topics" search={{ id, history: true }} onClick={onNavigate}>{id}</Link>
          : kind === 'run' ? <Link to="/runs/$id" params={{ id }} onClick={onNavigate}>{id}</Link>
          : kind === 'release' ? <Link to="/release/$id" params={{ id }} onClick={onNavigate}>{id}</Link>
          : <Link to="/" onClick={() => { store.selectProject(id); onNavigate?.() }}>{id}</Link>} {title}</div>
        {attention && <div className="muted">由主会话处理</div>}
      </li>
    ))}
  </ul>
}
