import { CheckCircleFilled, ClockCircleOutlined, CloseOutlined } from '@ant-design/icons'
import { Link } from '@tanstack/react-router'
import { Alert, Button, Descriptions, Drawer } from 'antd'
import { clock, day, isClosed, milestoneState, type DeliveryMode, type Environment, type Milestone, type Release, type Task, type TopicIntegration } from './model'
import { Mark, MigrationNotice, ReleaseTag } from './parts'
import { buildTopicPipelineGraph, integrationQueue, targetEnvOf, type PipelineNodeSpec } from './pipeline-graph'
import { queueLabel, type Run } from './pipeline'
import { ReleaseTimeline } from './pages/runs'
import { live, useStore } from './store'
import { TaskInspectorBody } from './workbench'

/** 「合并中」超过这个时间视为卡住：单条 git 命令的超时是 5 分钟 */
const STUCK_MERGE_MS = 10 * 60_000

const stuckInt = (integ: TopicIntegration, runs: Run[]) => {
  if (integ.status === '合并中') return Date.now() - integ.updatedAt > STUCK_MERGE_MS
  const run = integ.status === '验证中' ? runs.find((r) => r.id === integ.run) : undefined
  return run?.status === '失败' || run?.status === '已回退'
}

function specPolicy(topic: Milestone, tasks: Task[], releases: Release[], environments: Environment[], deliveryMode?: DeliveryMode): { label: string; text: string } {
  const auto = topic.autoDeploy !== false
  const graph = buildTopicPipelineGraph(topic, tasks, releases, environments, deliveryMode)
  const noTarget = deliveryMode === 'merge_only' && !topic.targetEnv && !targetEnvOf(topic, environments)
  if (!noTarget && graph.stageCount === 5) return { label: '自动部署', text: auto ? graph.riskPolicy : '由主会话管理' }
  const text = noTarget ? '纯代码合并交付（无需部署环境）' : graph.riskPolicy
  return { label: '自动集成', text: auto ? text : `${text} · 由主会话管理` }
}

/** 点击画布非任务节点（需求设计 / 集成合入 / 构建与闸门 / 生产与回滚）时的右侧联动检视器 */
export function PipelineInspectorBody({ topic, node, onClose }: { topic: Milestone; node: PipelineNodeSpec; onClose?: () => void }) {
  const { projects, tasks, releases, environments, runs } = useStore()
  const deliveryMode = projects.find((p) => p.id === topic.project)?.deliveryMode

  if (node.kind === 'task' && node.taskId) {
    return <TaskInspectorBody taskId={node.taskId} onClose={onClose} />
  }

  const s = milestoneState(topic, tasks)
  const openCount = s.tasks.filter((t) => !isClosed(t)).length
  const allClosed = s.tasks.length > 0 && openCount === 0
  const integ = topic.integration
  const rel = node.releaseId ? releases.find((r) => r.id === node.releaseId) : undefined
  const env = rel ? environments.find((e) => e.id === rel.env) : targetEnvOf(topic, environments)

  const header = (
    <div className="between" style={{ alignItems: 'flex-start', flexWrap: 'nowrap' }}>
      <div className="stack" style={{ gap: 4 }}>
        <div className="meta">
          <span className="mono">{node.tag}</span>
          <Mark tone={node.state === 'ok' ? 'ok' : node.state === 'bad' ? 'bad' : node.state === 'warn' ? 'warn' : node.state === 'run' ? 'accent' : 'neutral'}>
            阶段 {node.stage}
          </Mark>
        </div>
        <div className="wb-insp-title">{node.title}</div>
      </div>
      {onClose && <Button size="small" type="text" icon={<CloseOutlined />} aria-label="关闭检视面板" onClick={onClose} />}
    </div>
  )

  if (node.kind === 'spec') {
    const plan = topic.plan ?? []
    const policy = specPolicy(topic, tasks, releases, environments, deliveryMode)
    return (
      <div className="wb-insp-inner">
        {header}
        <Descriptions column={1} size="small" items={[
          { key: 'g', label: '目标', children: topic.goal || '—' },
          { key: 'n', label: '不做', children: topic.nonGoals || '—' },
          { key: 'p', label: '进度', children: `${s.closed}/${s.tasks.length} 任务已关闭` },
          { key: 'a', label: policy.label, children: `${topic.autoDeploy === false ? '已关闭' : '已开启'} · ${policy.text}` },
        ]} />
        {plan.length > 0 && (
          <div>
            <div className="wb-subhead">实施计划</div>
            <ul className="plain">{plan.map((st, i) => (
              <li key={`${i}-${st.step}`}>
                {st.done ? <CheckCircleFilled style={{ color: 'var(--ok)' }} /> : <ClockCircleOutlined className="muted" />} <strong>{st.step}</strong>
                {st.detail && <span className="muted"> — {st.detail}</span>}
              </li>
            ))}</ul>
          </div>
        )}
      </div>
    )
  }

  if (node.kind === 'merge') {
    const queue = integrationQueue(integ, runs)
    const unverified = integ && ['待合入', '已合入'].includes(integ.status) && integ.error?.startsWith('未验证') ? integ.error : undefined
    return (
      <div className="wb-insp-inner">
        {header}

        {!allClosed && <Alert type="info" showIcon title={`还有 ${openCount} 个任务未关闭`} description="全部任务验收关闭后，由主会话跟进集成验证。" />}
        {topic.targetEnv && !env && <Alert type="warning" showIcon title={`目标环境「${topic.targetEnv}」不存在`} description="发布配置由主会话处理。" />}
        {integ?.status === '待合入' && <Alert type="warning" showIcon title="等待主会话合入主线" description="合入前会自动核验原仓库工作树干净且主线未漂移，采用 fast-forward 零覆盖写入。" />}
        {unverified && <Alert type="warning" showIcon title={unverified} />}
        {integ?.status === '合并冲突' && (
          <Alert type="error" showIcon title="合并冲突，由主会话处理"
            description={<>{integ.conflicts.length > 0 && <ul className="missing">{integ.conflicts.map((f) => <li key={f} className="mono">{f}</li>)}</ul>}{integ.error && <div style={{ marginTop: 6 }}>{integ.error}</div>}</>} />
        )}
        {integ?.status === '验证失败' && <Alert type="error" showIcon title="合并后交叉验证未通过" description={integ.error ?? '由主会话跟进'} />}
        {integ?.status === '合入失败' && <Alert type="error" showIcon title="合入失败" description={integ.error ?? '由主会话跟进'} />}
        {integ && stuckInt(integ, runs) && <Alert type="warning" showIcon title={`集成停在「${integ.status}」，但对应的执行已经结束或超时`} description="由主会话跟进。" />}

        <Descriptions column={1} size="small" items={[
          { key: 'st', label: '集成状态', children: queue ? <Mark tone="neutral">{queueLabel(queue)}</Mark> : integ ? <Mark tone={integ.status === '已合入' ? 'ok' : integ.status === '待合入' ? 'warn' : ['合并中', '验证中'].includes(integ.status) ? 'accent' : 'bad'}>{integ.status}</Mark> : '尚未启动' },
          { key: 'c', label: '集成提交', children: integ?.commit ? <span className="mono">{integ.baseCommit} → {integ.commit}</span> : '—' },
          { key: 't', label: '包含任务', children: integ?.tasks?.length ? integ.tasks.join('、') : s.tasks.map((t) => t.id).join('、') || '—' },
          { key: 'r', label: '交叉验证', children: integ?.run ? <Link to="/runs/$id" params={{ id: integ.run }}>{integ.run}</Link> : unverified ? <Mark tone="warn">{unverified}</Mark> : '—' },
          { key: 'rel', label: '触发发布', children: integ?.release ? <Link to="/releases">{integ.release}</Link> : integ?.status === '已合入' ? '没有发起发布' : topic.autoDeploy !== false && env ? '合入后自动生成' : '不会自动发起' },
          ...(integ?.mergedBy ? [{ key: 'm', label: '合入操作', children: `${integ.mergedBy}${integ.mergedAt ? ` · ${day(integ.mergedAt)} ${clock(integ.mergedAt).slice(0, 5)}` : ''}` }] : []),
        ]} />
      </div>
    )
  }

  // Stage 4-5: 构建 / 安全闸门 / 生产部署 / 自愈回滚
  return (
    <div className="wb-insp-inner">
      {header}
      {rel ? (
        <>
          <div className="between" style={{ justifyContent: 'flex-start' }}>
            {rel.status === '待批准' && <span className="muted">等待主会话处理</span>}
            <Link to="/releases" className="muted" style={{ fontSize: 12 }}>打开部署页 →</Link>
          </div>
          <MigrationNotice migrations={rel.migrations} before={rel.before} />
          <Descriptions column={1} size="small" items={[
            { key: 'id', label: '发布单', children: <><span className="mono">{rel.id}</span> <ReleaseTag status={rel.status} /></> },
            { key: 'v', label: '语义版本', children: <span className="mono">{rel.version}</span> },
            { key: 'e', label: '环境', children: env?.name ?? rel.env },
            { key: 's', label: '改动服务', children: rel.services?.length ? rel.services.join('、') : '整包/命令部署' },
            { key: 'a', label: '发起方', children: rel.by ?? '平台' },
            { key: 'rb', label: '回滚基线', children: rel.rollbackTo ? <span className="mono">{rel.rollbackTo.version}</span> : '—' },
          ]} />
          {live && <ReleaseTimeline id={rel.id} />}
        </>
      ) : (
        <Alert type="info" showIcon title="尚未生成发布单"
          description={env ? `目标环境「${env.name}」，发布由主会话管理。`
            : topic.targetEnv ? `目标环境「${topic.targetEnv}」不存在，无法向它发起发布，由主会话处理。`
              : '当前项目尚未配置部署环境（project.yaml → environments）。'} />
      )}
    </div>
  )
}

export function PipelineInspectorDrawer({ topic, node, onClose }: { topic?: Milestone; node?: PipelineNodeSpec; onClose: () => void }) {
  return (
    <Drawer title={node ? `${node.tag} · ${node.title}` : '阶段检视'} open={Boolean(topic && node)} onClose={onClose} size={460} destroyOnHidden>
      {topic && node && <PipelineInspectorBody topic={topic} node={node} />}
    </Drawer>
  )
}
