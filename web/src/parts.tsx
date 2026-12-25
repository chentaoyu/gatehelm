import { Link, useNavigate } from '@tanstack/react-router'
import { Alert, App, Button, Card, Input, Modal, Tooltip } from 'antd'
import { useEffect, useState, type ReactNode } from 'react'
import { RISK, SOURCE, STATUS, clock, inbox, isClosed, missingForClose, type Decision, type LogEvent, type Risk, type Source, type Status, type Task, type Tone } from './model'
import { ProjectScaffold } from './project-scaffold'
import { store, useScoped, useStore, live } from './store'

export const Mark = ({ tone, children }: { tone: Tone; children: ReactNode }) => <span className={`mark ${tone}`}>{children}</span>
export const StatusTag = ({ value }: { value: Status }) => <Mark tone={STATUS[value].tone}>{STATUS[value].label}</Mark>
export const RiskTag = ({ value }: { value: Risk }) => <Mark tone={RISK[value].tone}>{RISK[value].label}</Mark>
export const SourceTag = ({ value }: { value: Source }) => (
  <Tooltip title={SOURCE[value].hint}><span className={`mark ${SOURCE[value].tone}`}>{SOURCE[value].label}</span></Tooltip>
)

export function useAct() {
  const { message } = App.useApp()
  return async (f: () => unknown, ok?: string) => {
    try { await f(); if (ok) message.success(ok) } catch (e) { message.error((e as Error).message) }
  }
}

export function TaskCard({ task, handle, onPeek }: { task: Task; handle?: ReactNode; onPeek?: (id: string) => void }) {
  const { tasks } = useStore()
  const passed = task.criteria.filter((c) => c.state === 'pass').length
  const active = task.dispatches.find((d) => d.state !== 'finished')
  const missing = task.status === 'accept' ? missingForClose(task).length : 0
  const waiting = isClosed(task) ? [] : (task.dependsOn ?? []).filter((id) => { const d = tasks.find((t) => t.id === id); return !d || !isClosed(d) })
  return (
    <div className="card">
      <div className="between nowrap"><span className="meta"><span className="mono">{task.id}</span>{task.milestone && <Mark tone="neutral">{task.milestone}</Mark>}<RiskTag value={task.risk} /></span>{handle}</div>
      <Link to="/task/$id" params={{ id: task.id }} className="card-title">{task.title}</Link>
      <div className="between">
        <div className="meta">
          <span>{task.criteria.length ? `验收 ${passed}/${task.criteria.length}` : '还没有验收标准'}</span>
          {active && <span>{active.tool} · {active.state === 'lost' ? '需要核实' : `${active.minutes} 分钟`}</span>}
          {task.status === 'accept' && <span>{missing ? `还缺 ${missing} 项` : '可以关闭'}</span>}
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

export function DecisionItem({ d, onNavigate }: { d: Decision; onNavigate?: () => void }) {
  const act = useAct()
  const { connected } = useScoped()
  return (
    <li>
      <div className="meta">{d.task && <Link to="/task/$id" params={{ id: d.task }} onClick={onNavigate}>{d.task}</Link>}</div>
      <div style={{ fontWeight: 500, margin: '2px 0' }}>{d.question}</div>
      <div className="muted" style={{ marginBottom: 8 }}>{d.why}</div>
      <div className="between" style={{ justifyContent: 'flex-start' }}>
        {d.options.map((o) => (
          <Button key={o} size="small" type={o === d.recommended ? 'primary' : 'default'} disabled={!connected}
            onClick={() => act(() => store.answer(d.id, o), '已记录，主会话下次查询时会读到')}>{o}</Button>
        ))}
      </div>
    </li>
  )
}

export function useInboxCount() {
  const box = inbox(useScoped())
  return box.questions.length + box.acceptable.length + box.mergeable.length + box.deployable.length + box.untrusted.length + box.lost.length + box.failed.length
}

// 抽屉只有 400px，操作链接整体换行，不拆字
const whole = { display: 'inline-block', whiteSpace: 'nowrap' } as const

/** 所有等用户处理的事，总览和右上角共用。onNavigate：点了跳转就收起外层抽屉，已在目标页时也一样 */
export function InboxList({ onNavigate }: { onNavigate?: () => void }) {
  const navigate = useNavigate()
  const scoped = useScoped()
  const box = inbox(scoped)
  const [trusting, setTrusting] = useState<string>()
  /** 纯代码合并交付或没有部署环境的项目，合入后没有部署这一步 */
  const deploys = (project: string) => scoped.allProjects.find((p) => p.id === project)?.deliveryMode !== 'merge_only' && scoped.environments.some((e) => e.project === project)
  if (!useInboxCount()) return <div className="empty">没有等你处理的事</div>
  return (
    <>
      <ul className="rows">
        {box.questions.map((d) => <DecisionItem key={d.id} d={d} onNavigate={onNavigate} />)}
        {box.lost.map((d) => (
          <li key={d.id}>
            <div className="meta"><span className="mono">{d.id}</span><Link to="/task/$id" params={{ id: d.task.id }} onClick={onNavigate}>{d.task.id}</Link></div>
            <div style={{ fontWeight: 500, margin: '2px 0' }}>Worker 需要核实：{d.action}</div>
            <div className="muted">平台不会自动重派。请主会话运行 <span className="mono">ap worker {d.id}</span> 处理。</div>
          </li>
        ))}
        {box.acceptable.map((t) => (
          <li key={t.id}>
            <div className="meta"><Link to="/task/$id" params={{ id: t.id }} onClick={onNavigate}>{t.id}</Link></div>
            <div style={{ fontWeight: 500, margin: '2px 0' }}>可以验收：{t.title}</div>
            <div className="muted">证据齐全。<Link to="/task/$id" params={{ id: t.id }} onClick={onNavigate} style={whole}>查看并验收</Link></div>
          </li>
        ))}
        {box.mergeable.map((m) => (
          <li key={`merge-${m.id}`}>
            <div className="meta"><span className="mono">{m.integration?.id}</span><Link to="/topics" search={{ id: m.id }} onClick={onNavigate}>{m.id}</Link></div>
            <div style={{ fontWeight: 500, margin: '2px 0' }}>可以合入主线：{m.name}</div>
            <div className="muted">交叉验证已通过（{m.integration?.commit}）。<Link to="/topics" search={{ id: m.id }} onClick={onNavigate} style={whole}>前往画布{deploys(m.project) ? '合入并部署' : '合入主线'}</Link></div>
          </li>
        ))}
        {box.failed.map((r) => (
          <li key={r.id}>
            <div className="meta"><span className="mono">{r.id}</span></div>
            <div style={{ fontWeight: 500, margin: '2px 0' }}>{r.status}：{scoped.allProjects.find((p) => p.id === r.project)?.name} {r.version}</div>
            <div className="muted">现网可能需要处理。<Link to="/releases" search={{ release: r.id }} onClick={onNavigate} style={whole}>查看</Link></div>
          </li>
        ))}
        {box.deployable.map((r) => (
          <li key={r.id}>
            <div className="meta"><span className="mono">{r.id}</span></div>
            <div style={{ fontWeight: 500, margin: '2px 0' }}>可以部署：{scoped.allProjects.find((p) => p.id === r.project)?.name} {r.version}</div>
            <div className="muted" style={{ marginBottom: 8 }}>检查已通过，可退回 {r.rollbackTo?.version}。</div>
            <Button size="small" type="primary" style={{ whiteSpace: 'nowrap' }}
              onClick={() => { onNavigate?.(); void navigate({ to: '/releases', search: { release: r.id }, resetScroll: false }) }}>查看并批准</Button>
          </li>
        ))}
        {box.untrusted.map((p) => (
          <li key={p.id}>
            <div style={{ fontWeight: 500, marginBottom: 8 }}>确认是否信任：{p.name}</div>
            <Button size="small" disabled={!scoped.connected} onClick={() => setTrusting(p.id)}>查看并确认</Button>
          </li>
        ))}
      </ul>
      <TrustModal id={trusting} onClose={() => setTrusting(undefined)} />
    </>
  )
}

export function TrustModal({ id, onClose }: { id?: string; onClose: () => void }) {
  const act = useAct()
  const project = useStore().projects.find((p) => p.id === id)
  const [command, setCommand] = useState('')
  // 记住打开窗口时看到的配置，期间被改动时后台会拒绝
  const [seen, setSeen] = useState<string>()
  const [shown, setShown] = useState<string>()
  const [diff, setDiff] = useState<string>()
  /** 打开配置与编排时先收起本窗口；回来时配置可能已经改过，重新记录看到的内容 */
  const [configuring, setConfiguring] = useState(false)
  useEffect(() => { setConfiguring(false) }, [id])
  useEffect(() => { if (!configuring) { setSeen(project?.configHash); setShown(project?.testCommand); setDiff(project?.configDiff) } }, [id, configuring])
  return (<>
    <Modal title={`确认信任：${project?.name ?? ''}`} open={!!project && !configuring} okText="确认信任" cancelText="取消" okButtonProps={{ disabled: live ? !!project?.configError : !command.trim() }} onCancel={onClose}
      onOk={() => act(async () => { await store.trust(id!, live ? seen ?? '' : command); setCommand(''); onClose() }, '已确认，可以派工')}>
      <p>确认后，Worker 可以在这个项目的独立工作树里修改代码，平台会运行下面的测试命令。</p>
      {project?.configError && <Alert type="error" showIcon title="项目配置有误" description={project.configError} style={{ marginBottom: 12 }} />}
      {live ? <div>将运行：<b>{shown ?? '配置有误，请先修正'}</b><div className="muted">来自 projects/{id}/project.yaml，之后改动需要重新确认</div>{diff && <><div style={{ marginTop: 12 }}>上次确认后的改动（- 原来，+ 现在）</div><pre className="log" tabIndex={0} aria-label="配置改动">{diff}</pre></>}</div> : <>
        <label htmlFor="command">测试命令</label>
        <Input id="command" className="mono" value={command} onChange={(e) => setCommand(e.target.value)} placeholder="pnpm test" style={{ marginTop: 8 }} />
      </>}
      <Button type="link" style={{ padding: 0, marginTop: 8 }} onClick={() => setConfiguring(true)}>配置与 Agent 编排</Button>
    </Modal>
    <ProjectScaffold id={configuring ? id : undefined} onClose={() => setConfiguring(false)} onTrust={() => setConfiguring(false)} />
  </>)
}

export function ReturnModal({ id, onClose }: { id?: string; onClose: () => void }) {
  const act = useAct()
  const { connected } = useStore()
  const [reason, setReason] = useState('')
  return (
    <Modal title={`退回返修：${id ?? ''}`} open={!!id} okText="退回" cancelText="取消" okButtonProps={{ disabled: !reason.trim() || !connected }} onCancel={onClose}
      onOk={() => act(async () => { await store.sendBack(id!, reason); setReason(''); onClose() }, '已退回，原因已写入日志')}>
      <label htmlFor="reason">原因会写入日志，并交给主会话</label>
      <Input.TextArea id="reason" rows={3} maxLength={300} value={reason} onChange={(e) => setReason(e.target.value)} style={{ marginTop: 8 }} />
    </Modal>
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
