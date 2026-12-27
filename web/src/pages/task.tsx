import { CheckCircleFilled, ClockCircleOutlined, CloseCircleFilled } from '@ant-design/icons'
import { Link, useParams } from '@tanstack/react-router'
import { Alert, Card, Descriptions, Result, Steps, Table } from 'antd'
import { FLOW, STATUS, isClosed, liveIn, missingForClose, missingForDispatch, tokens, usageText, type Evidence } from '../model'
import { Feed, Mark, RiskTag, StatusTag, TaskOwner } from '../parts'
import { useStore } from '../store'
import { TaskRuns } from './runs'

const icon = {
  pass: <CheckCircleFilled style={{ color: 'var(--ok)' }} />, fail: <CloseCircleFilled style={{ color: 'var(--bad)' }} />,
  pending: <ClockCircleOutlined className="muted" />,
}
const word = { pass: '通过', fail: '未通过', pending: '待验证' }

export function TaskPage() {
  const { id } = useParams({ from: '/task/$id' })
  const { tasks, events, projects, milestones, releases, environments } = useStore()
  const task = tasks.find((t) => t.id === id)
  if (!task) return <Result status="404" title="没有这个任务" extra={<Link to="/flow">返回工作流</Link>} />
  const missing = missingForClose(task)
  const step = FLOW.indexOf(task.status)
  const milestone = milestones.find((m) => m.id === task.milestone)
  const live = liveIn(task, releases, environments)
  const project = projects.find((p) => p.id === task.project)
  const blockers = task.status === 'ready' ? missingForDispatch(task, tasks, project) : []
  return (
    <div className="stack">
      <div>
        <Link to="/flow">← 工作流</Link>
        <div className="between" style={{ marginTop: 8 }}>
          <h1 style={{ margin: 0, overflowWrap: 'anywhere', fontSize: 22, lineHeight: 1.4 }}>{task.title}</h1>
          <TaskOwner task={task} />
        </div>
        <div className="meta" style={{ marginTop: 8 }}><span className="mono">{task.id}</span><StatusTag value={task.status} /><RiskTag value={task.risk} /><span>{project?.name}</span>{milestone && <span>里程碑：{milestone.name}</span>}</div>
      </div>
      {step >= 0 && <Steps size="small" current={step} responsive items={FLOW.map((s) => ({ title: STATUS[s].label }))} />}
      {task.blockedReason && <Alert type="error" showIcon title="任务阻塞" description={task.blockedReason} />}
      {blockers.length > 0 && <Alert type="info" showIcon title="还不能派工" description={<ul className="missing">{blockers.map((m) => <li key={m}>{m}</li>)}</ul>} />}
      {task.status === 'accept' && (missing.length
        ? <Alert type="warning" showIcon title={`还缺 ${missing.length} 项，暂时不能关闭`} description={<ul className="missing">{missing.map((m) => <li key={m}>{m}</li>)}</ul>} />
        : <Alert type="success" showIcon title="验收证据齐全" />)}
      <div className="split">
        <div className="stack">
          <Card size="small" title="目标与范围">
            <Descriptions column={1} size="small" items={[
              { key: 'g', label: '目标', children: task.goal }, { key: 'n', label: '不做', children: task.nonGoals },
              { key: 's', label: '允许修改', children: task.scope.length ? <span className="mono">{task.scope.join('、')}</span> : '还没确定' },
              ...(task.dependsOn ? [{ key: 'd', label: '依赖', children: <span className="meta">{task.dependsOn.map((x) => { const d = tasks.find((t) => t.id === x); return <span key={x}><Link to="/task/$id" params={{ id: x }}>{x} {d?.title}</Link>{d && (d.status === 'cancelled' ? '（依赖已取消）' : isClosed(d) ? '（已完成）' : '（未完成）')}</span> })}</span> }] : []),
              { key: 'r', label: '剩余风险', children: task.remainingRisk ?? '还没填写' },
            ]} />
          </Card>
          <Card size="small" title="交付结果">
            {task.delivery ? <Descriptions column={1} size="small" items={[
              { key: 'w', label: '改了什么', children: task.delivery.summary },
              { key: 'c', label: '代码', children: <span><span className="mono">{task.delivery.branch} · {task.delivery.commit}</span>，{task.delivery.files} 个文件</span> },
              { key: 'm', label: '主线', children: task.delivery.merged ? '已合入' : '还没有合入' },
              { key: 'l', label: '上线', children: live ? <Link to="/releases">{live.version}（{live.id}）</Link> : '还没有上线' },
            ]} /> : <div className="empty">还没有交付</div>}
          </Card>
          <Card size="small" title="验收标准">
            {task.criteria.length ? <ul className="rows">{task.criteria.map((c) => (
              <li key={c.text}><div className="between"><span>{icon[c.state]} {c.text}</span><span className="muted">{word[c.state]}{c.evidence ? ` · ${c.evidence}` : c.state === 'pass' ? ' · 没有证据' : ''}</span></div></li>
            ))}</ul> : <div className="empty">主会话正在核实需求</div>}
          </Card>
          <TaskRuns id={task.id} />
          <Card size="small" title="实测证据">
            <Table<Evidence> size="small" rowKey="id" pagination={false} scroll={{ x: 560 }} dataSource={task.evidence} locale={{ emptyText: '还没有证据' }} columns={[
              { title: '编号', dataIndex: 'id', width: 80 }, { title: '命令', dataIndex: 'command', render: (v: string) => <span className="mono">{v}</span> },
              { title: '退出码', dataIndex: 'exitCode', align: 'right', width: 80 }, { title: '提交', dataIndex: 'commit', width: 100, render: (v: string) => <span className="mono">{v}</span> },
              { title: '耗时', dataIndex: 'seconds', align: 'right', width: 80, render: (v: number) => `${v} 秒` },
            ]} />
          </Card>
          <Card size="small" title="派工与审查" extra={task.dispatches.some((d) => d.tokens !== undefined) && <span className="muted">合计用量 {tokens(task.dispatches.reduce((a, d) => a + (d.tokens ?? 0), 0))}</span>}>
            {task.dispatches.length ? <ul className="rows">{task.dispatches.map((d) => (
              <li key={d.id}>
                <div className="between"><span><span className="mono">{d.id}</span> {d.kind} · {d.tool} · {d.model}</span>
                  {d.outcome ? <Mark tone={d.outcome === '需返修' ? 'warn' : 'neutral'}>{d.outcome}</Mark> : <Mark tone={d.state === 'lost' ? 'bad' : 'accent'}>{d.state === 'lost' ? '需要核实' : d.state === 'running' ? '执行中' : '未登记结果'}</Mark>}</div>
                <div className="meta"><span>{d.action}</span><span>{d.minutes} 分钟</span><span>{usageText(d)}</span></div>
              </li>
            ))}</ul> : <div className="empty">还没有派工</div>}
            {task.reviewExempt && <div className="muted" style={{ marginTop: 12 }}>审查豁免：{task.reviewExempt}</div>}
            {task.findings.map((f) => <Alert key={f.text} style={{ marginTop: 12 }} type={f.blocking && !f.resolution ? 'error' : 'info'} title={f.text} description={f.resolution ?? '还没有处理'} />)}
          </Card>
        </div>
        <Card size="small" title="任务时间线"><Feed events={events.filter((e) => e.task === task.id)} /></Card>
      </div>
    </div>
  )
}
