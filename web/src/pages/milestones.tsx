import { CheckCircleFilled, ClockCircleOutlined } from '@ant-design/icons'
import { Link } from '@tanstack/react-router'
import { Card, Collapse, Empty, Progress, Timeline } from 'antd'
import { HEALTH, RELEASE, clock, day, isClosed, milestoneState, type Health, type Milestone, type Task, type Tone } from '../model'
import { Mark, StatusTag } from '../parts'
import { useScoped, useStore } from '../store'

const dot = { ok: 'var(--ok)', bad: 'var(--bad)', warn: 'var(--warn)', accent: 'var(--accent)', neutral: 'var(--muted)' }
const deployTone: Record<string, Tone> = { 已上线: 'ok', 部分上线: 'accent', 未部署: 'neutral', 已回退: 'warn' }

function due(m: Milestone, health: Health) {
  if (!m.target) return '未设截止日'
  if (health === '已达成') return `目标 ${day(m.target)}`
  const left = Math.ceil((m.target - Date.now()) / 86_400_000)
  return `目标 ${day(m.target)} · ${left >= 0 ? `还有 ${left} 天` : `已超过 ${-left} 天`}`
}

function Row({ task, all }: { task: Task; all: Task[] }) {
  const waiting = (task.dependsOn ?? []).filter((id) => { const d = all.find((t) => t.id === id); return !d || !isClosed(d) })
  return (
    <li>
      <div className="between">
        <Link to="/task/$id" params={{ id: task.id }}>{task.id} {task.title}</Link>
        <StatusTag value={task.status} />
      </div>
      {!isClosed(task) && (waiting.length > 0 || task.blockedReason) && (
        <div className="muted">{task.blockedReason ?? <>等待 {waiting.map((id, i) => <span key={id}>{i > 0 && '、'}<Link to="/task/$id" params={{ id }}>{id}</Link></span>)} 完成</>}</div>
      )}
    </li>
  )
}

export function Milestones() {
  const { projects, milestones } = useScoped()
  const { tasks } = useStore()
  const groups = projects.map((p) => ({
    p,
    list: milestones.filter((m) => m.project === p.id).sort((a, b) => (a.target || Number.MAX_SAFE_INTEGER) - (b.target || Number.MAX_SAFE_INTEGER)),
  })).filter((g) => g.list.length)
  if (!groups.length) return <Empty description="还没有需求主题（Topic）。在对话里和主会话说清需求后，它会立项 Topic、写好设计文档与计划并拆分任务。" />
  return (
    <div className="roads">
      {groups.map(({ p, list }) => (
        <section key={p.id} aria-label={`${p.name} 的里程碑`}>
          <h2 className="h2">{p.name} · 需求主题（Topic / 里程碑）</h2>
          <Timeline items={list.map((m) => {
            const s = milestoneState(m, tasks)
            const open = s.tasks.filter((t) => !isClosed(t))
            const plan = m.plan ?? []
            const planDone = plan.filter((x) => x.done).length
            const dep = m.deploy
            const sections = [
              ...(m.designDoc || m.specPath ? [{
                key: 'design',
                label: `设计文档${m.specPath ? `（${m.specPath}）` : ''}`,
                children: (
                  <div className="stack" style={{ gap: 6 }}>
                    {m.specPath && <div className="muted">关联仓库路径：<span className="mono">{m.specPath}</span></div>}
                    {m.designDoc && <pre className="log" style={{ whiteSpace: 'pre-wrap', maxHeight: 360 }}>{m.designDoc}</pre>}
                  </div>
                ),
              }] : []),
              ...(plan.length ? [{
                key: 'plan',
                label: `实施计划（${planDone}/${plan.length}）`,
                children: (
                  <ul className="plain">
                    {plan.map((st, idx) => (
                      <li key={`${idx}-${st.step}`}>
                        {st.done ? <CheckCircleFilled style={{ color: 'var(--ok)' }} /> : <ClockCircleOutlined className="muted" />} <strong>{st.step}</strong>
                        {st.detail && <span className="muted"> — {st.detail}</span>}
                      </li>
                    ))}
                  </ul>
                ),
              }] : []),
              {
                key: 't',
                label: `关联任务（${s.closed}/${s.tasks.length}）`,
                children: s.tasks.length
                  ? <ul className="rows">{[...open, ...s.tasks.filter(isClosed)].map((t) => <Row key={t.id} task={t} all={tasks} />)}</ul>
                  : <div className="muted">尚未拆分子任务</div>,
              },
              ...(dep?.releases?.length ? [{
                key: 'rel',
                label: `发布版本记录（${dep.releases.length}）`,
                children: (
                  <ul className="rows">
                    {dep.releases.map((r) => (
                      <li key={r.id}>
                        <div className="between">
                          <Link to="/releases"><span className="mono">{r.id}</span> · <span className="mono">{r.version}</span></Link>
                          <span className="marks"><Mark tone="neutral">{r.env}</Mark><Mark tone={RELEASE[r.status]}>{r.status}</Mark></span>
                        </div>
                        <div className="muted">{day(r.updatedAt)} {clock(r.updatedAt).slice(0, 5)}</div>
                      </li>
                    ))}
                  </ul>
                ),
              }] : []),
            ]
            return {
              key: m.id, color: dot[HEALTH[s.health]],
              content: (
                <Card
                  size="small"
                  title={<span><span className="mono">{m.id}</span> {m.name}</span>}
                  extra={(
                    <span className="marks">
                      <Mark tone={HEALTH[s.health]}>{s.health}</Mark>
                      {dep && <Mark tone={deployTone[dep.state] ?? 'neutral'}>{dep.state}{dep.state === '部分上线' ? ` ${dep.liveTasks}/${dep.totalTasks}` : ''}</Mark>}
                    </span>
                  )}
                >
                  <div className="stack" style={{ gap: 12 }}>
                    <div>{m.goal}</div>
                    {m.nonGoals && <div className="muted">不做：{m.nonGoals}</div>}
                    {dep?.latestVersion && (
                      <div className="meta">
                        <span>最新版本：<strong className="mono">{dep.latestVersion}</strong></span>
                        {dep.latestRelease && <Link to="/releases">{dep.latestRelease}</Link>}
                        {dep.deployedAt && <span>{day(dep.deployedAt)} {clock(dep.deployedAt).slice(0, 5)} 上线</span>}
                      </div>
                    )}
                    <div>
                      <Progress percent={s.tasks.length ? Math.round((s.closed / s.tasks.length) * 100) : 0} size="small" format={() => `${s.closed}/${s.tasks.length}`} />
                      <div className="meta"><span>{due(m, s.health)}</span>{s.added > 0 && <span>比计划多了 {s.added} 个任务</span>}</div>
                    </div>
                    {s.health !== '已达成' && <div>离完成还差：{open.length} 个任务{m.exit.length > 0 ? `、${s.unmet} 条达成条件` : ''}</div>}
                    {m.exit.length > 0 && (
                      <ul className="plain">{m.exit.map((e) => <li key={e.text}>{e.met ? <CheckCircleFilled style={{ color: 'var(--ok)' }} /> : <ClockCircleOutlined className="muted" />} {e.text}<span className="muted">{e.met ? '（已达成）' : '（未达成）'}</span></li>)}</ul>
                    )}
                    <Collapse size="small" ghost defaultActiveKey={s.health === '已达成' ? [] : ['plan', 't']} items={sections} />
                  </div>
                </Card>
              ),
            }
          })} />
        </section>
      ))}
    </div>
  )
}
