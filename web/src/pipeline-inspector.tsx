import { CheckCircleFilled, ClockCircleOutlined, CloseOutlined } from '@ant-design/icons'
import { Link } from '@tanstack/react-router'
import { Alert, App, Button, Descriptions, Drawer, Input, Modal, Switch } from 'antd'
import { useState } from 'react'
import { RELEASE, canApprove, clock, day, isClosed, milestoneState, needsUserApproval, type DeliveryMode, type Environment, type Milestone, type Release, type Task, type TopicIntegration } from './model'
import { Mark, useAct } from './parts'
import { buildTopicPipelineGraph, targetEnvOf, type PipelineNodeSpec } from './pipeline-graph'
import type { Run } from './pipeline'
import { ReleaseTimeline } from './pages/runs'
import { live, store, useStore } from './store'
import { TaskInspectorBody } from './workbench'

const FAILED_INT = ['合并冲突', '验证失败', '合入失败', '已取消']
/** 「合并中」超过这个时间视为卡住：单条 git 命令的超时是 5 分钟 */
const STUCK_MERGE_MS = 10 * 60_000

/** 后台在 topic_integrate / topic_merge 里返回的内容（原型数据源不返回） */
interface IntResult { status?: string; existing?: boolean; release?: string; releaseSkipped?: string; approver?: string }

const stuckInt = (integ: TopicIntegration, runs: Run[]) => {
  if (integ.status === '合并中') return Date.now() - integ.updatedAt > STUCK_MERGE_MS
  const run = integ.status === '验证中' ? runs.find((r) => r.id === integ.run) : undefined
  return run?.status === '失败' || run?.status === '已回退'
}

/** 合入后会不会直接上线。只在页面拿得到依据时才断言停靠或直通，拿不到就如实说明 */
export function mergePlan(topic: Milestone, scoped: Task[], environments: Environment[]): { deploys: boolean; label: string; note: string } {
  const mine = environments.filter((e) => e.project === topic.project)
  const env = targetEnvOf(topic, environments)
  if (topic.autoDeploy === false) return { deploys: false, label: '', note: '该主题已关闭自动部署，合入后不会发起发布。' }
  if (!mine.length) return { deploys: false, label: '', note: '项目没有配置部署环境，合入后不会发起发布。' }
  if (!env) return { deploys: true, label: '合入主线并发起发布', note: `目标环境「${topic.targetEnv}」不在当前环境列表里，请先核对主题配置。` }
  // 高风险在任何环境都停；approve=user 只对生产环境停（needsUserApproval）
  const holds = [
    scoped.some((t) => t.risk === 'high' && t.status !== 'cancelled') && '包含高风险任务',
    needsUserApproval(env) && `「${env.name}」要求用户批准`,
  ].filter(Boolean)
  if (holds.length) return { deploys: true, label: '合入主线（发布将停在待批准）', note: `${holds.join('、')}：这次点击只写入主线，发布停在「待批准」，再批准一次才会上线。` }
  if (!env.production) return { deploys: true, label: '批准合入主线并部署', note: `「${env.name}」不是生产环境，发布准备完成后直接部署；改到高风险路径、含数据库迁移或人工处理变更时仍停在「待批准」。` }
  const also = '含数据库迁移、人工处理变更或命中避让窗口时仍停在「待批准」。'
  return env.approve === 'agent'
    ? { deploys: true, label: '批准合入主线并部署', note: `纯代码改动会直接上线到「${env.name}」；${also}` }
    : { deploys: true, label: '合入主线并发起发布', note: `本页拿不到「${env.name}」的审批配置：要求用户批准时发布停在「待批准」，否则纯代码改动会直接上线。${also}` }
}

/**
 * 需求节点上自动部署开关的说明。纯代码合并交付的主题没有部署这一步，开关只决定是否自动集成，
 * 与画布用同一个判断，不能写成自动部署。
 */
export function specPolicy(topic: Milestone, tasks: Task[], releases: Release[], environments: Environment[], deliveryMode?: DeliveryMode): { label: string; text: string; merging: boolean } {
  const auto = topic.autoDeploy !== false
  const graph = buildTopicPipelineGraph(topic, tasks, releases, environments, deliveryMode)
  const noTarget = deliveryMode === 'merge_only' && !topic.targetEnv && !targetEnvOf(topic, environments)
  if (!noTarget && graph.stageCount === 5) return { label: '自动部署', text: auto ? graph.riskPolicy : '仅手动操作', merging: false }
  const text = noTarget ? '纯代码合并交付（无需部署环境）' : graph.riskPolicy
  return { label: '自动集成', text: auto ? text : `${text} · 手动触发集成`, merging: true }
}

/** 点击画布非任务节点（需求设计 / 集成合入 / 构建与闸门 / 生产与回滚）时的右侧联动检视器 */
export function PipelineInspectorBody({ topic, node, onClose }: { topic: Milestone; node: PipelineNodeSpec; onClose?: () => void }) {
  const { projects, tasks, releases, environments, runs, connected } = useStore()
  const deliveryMode = projects.find((p) => p.id === topic.project)?.deliveryMode
  const act = useAct()
  const { message } = App.useApp()
  const [rolling, setRolling] = useState(false)
  const [reason, setReason] = useState('')
  const [skipped, setSkipped] = useState<string>()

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
          {
            key: 'a', label: policy.label,
            children: (
              <span className="between" style={{ justifyContent: 'flex-start' }}>
                <Switch size="small" checked={topic.autoDeploy !== false} disabled={!connected}
                  onChange={(v) => act(() => store.toggleTopicAutoDeploy(topic.id, v), policy.merging
                    ? (v ? '已开启验收后自动集成' : '已切换为手动触发集成')
                    : (v ? '已开启验收后自动集成与分级部署' : '已切换为手动触发部署'))} />
                <span className="muted" style={{ fontSize: 12 }}>{policy.text}</span>
              </span>
            ),
          },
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
    const canIntegrate = allClosed && (!integ || FAILED_INT.includes(integ.status) || stuckInt(integ, runs))
    const canMerge = integ?.status === '待合入'
    const plan = mergePlan(topic, s.tasks, environments)
    const unverified = integ && ['待合入', '已合入'].includes(integ.status) && integ.error?.startsWith('未验证') ? integ.error : undefined
    const integrate = () => act(async () => {
      const res = await (store.integrateTopic(topic.id) as unknown) as IntResult | undefined
      if (res?.existing) message.info(`后台沿用了现有集成记录（${res.status}），没有重新开始`)
      else if (res?.status === '合并冲突') message.warning('合并冲突，需先解决')
      else message.success('已启动分支合并与交叉验证')
    })
    const merge = (autoDeploy: boolean) => act(async () => {
      setSkipped(undefined)
      const res = await (store.mergeTopic(topic.id, autoDeploy) as unknown) as IntResult | undefined
      if (res?.releaseSkipped) {
        setSkipped(res.releaseSkipped)
        message.warning(`已合入主线，但没有启动部署：${res.releaseSkipped}`)
      } else if (res?.release) {
        if (res.approver === '用户') message.warning(`已合入主线；${res.release} 将停在待批准，批准后才会上线`)
        else message.success(`已合入主线，已发起 ${res.release}${res.approver === '主会话' ? '，等待主会话批准' : ''}`)
      } else if (res) message.success('已合入原仓库主线，没有发起发布')
      else message.success(autoDeploy ? '已合入原仓库主线并触发分级部署' : '已合入原仓库主线（未自动部署）')
    })
    return (
      <div className="wb-insp-inner">
        {header}
        <div className="between" style={{ justifyContent: 'flex-start' }}>
          {canMerge && (
            <>
              {plan.deploys && <Button size="small" type="primary" disabled={!connected} onClick={() => merge(true)}>{plan.label}</Button>}
              <Button size="small" type={plan.deploys ? 'default' : 'primary'} disabled={!connected} onClick={() => merge(false)}>仅合入主线</Button>
              {allClosed && <Button size="small" disabled={!connected} onClick={integrate}>重新集成验证</Button>}
            </>
          )}
          {canIntegrate && (
            <Button size="small" type="primary" disabled={!connected} onClick={integrate}>
              {integ ? '重新集成验证' : '启动集成验证'}
            </Button>
          )}
        </div>
        {canMerge && <div className="muted" style={{ fontSize: 12 }}>{plan.note}</div>}
        {skipped && <Alert type="warning" showIcon title="已合入主线，但没有启动部署" description={skipped} />}

        {!allClosed && <Alert type="info" showIcon title={`还有 ${openCount} 个任务未关闭`} description="全部任务验收关闭后，平台会自动在隔离副本合并分支并跑交叉验证，绿灯后在此等你一键合入原仓库 main。" />}
        {integ?.status === '待合入' && <Alert type="warning" showIcon title="半自动集成闸门：等待确认写入原仓库" description="合入前会自动核验原仓库工作树干净且主线未漂移，采用 fast-forward 零覆盖写入。" />}
        {unverified && <Alert type="warning" showIcon title={unverified} />}
        {integ?.status === '合并冲突' && (
          <Alert type="error" showIcon title="合并冲突，需先解决"
            description={<>{integ.conflicts.length > 0 && <ul className="missing">{integ.conflicts.map((f) => <li key={f} className="mono">{f}</li>)}</ul>}{integ.error && <div style={{ marginTop: 6 }}>{integ.error}</div>}</>} />
        )}
        {integ?.status === '验证失败' && <Alert type="error" showIcon title="合并后交叉验证未通过" description={integ.error ?? '请查看运行日志修复后重跑'} />}
        {integ?.status === '合入失败' && <Alert type="error" showIcon title="合入失败" description={integ.error ?? '请重新集成验证'} />}
        {integ && stuckInt(integ, runs) && <Alert type="warning" showIcon title={`集成停在「${integ.status}」，但对应的执行已经结束或超时`} description="可以点「重新集成验证」。" />}

        <Descriptions column={1} size="small" items={[
          { key: 'st', label: '集成状态', children: integ ? <Mark tone={integ.status === '已合入' ? 'ok' : integ.status === '待合入' ? 'warn' : ['合并中', '验证中'].includes(integ.status) ? 'accent' : 'bad'}>{integ.status}</Mark> : '尚未启动' },
          { key: 'c', label: '集成提交', children: integ?.commit ? <span className="mono">{integ.baseCommit} → {integ.commit}</span> : '—' },
          { key: 't', label: '包含任务', children: integ?.tasks?.length ? integ.tasks.join('、') : s.tasks.map((t) => t.id).join('、') || '—' },
          { key: 'r', label: '交叉验证', children: integ?.run ? <Link to="/runs/$id" params={{ id: integ.run }}>{integ.run}</Link> : unverified ? <Mark tone="warn">{unverified}</Mark> : '—' },
          { key: 'rel', label: '触发发布', children: integ?.release ? <Link to="/releases">{integ.release}</Link> : integ?.status === '已合入' ? '没有发起发布' : plan.deploys ? '合入后自动生成' : '不会自动发起' },
          ...(integ?.mergedBy ? [{ key: 'm', label: '合入操作', children: `${integ.mergedBy}${integ.mergedAt ? ` · ${day(integ.mergedAt)} ${clock(integ.mergedAt).slice(0, 5)}` : ''}` }] : []),
        ]} />
      </div>
    )
  }

  // Stage 4-5: 构建 / 安全闸门 / 生产部署 / 自愈回滚
  const canApproveRel = rel && canApprove(rel, tasks, releases)
  const canRollback = rel && rel.rollbackTo && (rel.status === '已上线' || rel.status === '观察中' || rel.status === '部署失败' || rel.status === '退回失败')
  return (
    <div className="wb-insp-inner">
      {header}
      {rel ? (
        <>
          <div className="between" style={{ justifyContent: 'flex-start' }}>
            {canApproveRel && (
              <Button size="small" type="primary" disabled={!connected} onClick={() => act(async () => {
                const left = await store.deploy(rel.id)
                if (left.length) message.warning(`还缺 ${left.length} 项，不能部署`)
                else message.success('已批准并开始部署')
              })}>批准部署</Button>
            )}
            {canRollback && <Button size="small" danger disabled={!connected} onClick={() => setRolling(true)}>退回 {rel.rollbackTo!.version}</Button>}
            <Link to="/releases" className="muted" style={{ fontSize: 12 }}>打开部署页 →</Link>
          </div>
          {!!rel.migrations?.length && (
            <Alert type="warning" showIcon title={`含 ${rel.migrations.length} 个数据库迁移，已强制人工审批`}
              description={<>{rel.migrations.map((m) => <div key={m} className="mono">{m}</div>)}<div>先备份再迁移；回滚仅恢复应用镜像，数据库改动保留。</div></>} />
          )}
          <Descriptions column={1} size="small" items={[
            { key: 'id', label: '发布单', children: <><span className="mono">{rel.id}</span> <Mark tone={RELEASE[rel.status]}>{rel.status}</Mark></> },
            { key: 'v', label: '语义版本', children: <span className="mono">{rel.version}</span> },
            { key: 'e', label: '环境', children: env?.name ?? rel.env },
            { key: 's', label: '改动服务', children: rel.services?.length ? rel.services.join('、') : '整包/命令部署' },
            { key: 'a', label: '审批策略', children: rel.auto ? (needsUserApproval(env) ? '用户已批准' : '风险分级自动放行（CD）') : rel.approver === 'user' ? '强制人工审批闸门' : '主会话/用户可批准' },
            { key: 'rb', label: '回滚基线', children: rel.rollbackTo ? <span className="mono">{rel.rollbackTo.version}</span> : '—' },
          ]} />
          {live && <ReleaseTimeline id={rel.id} />}
          <Modal title={`退回到 ${rel.rollbackTo?.version ?? ''}`} open={rolling} okText="确认退回" cancelText="取消"
            okButtonProps={{ danger: true, disabled: !reason.trim() }} onCancel={() => setRolling(false)}
            onOk={() => act(async () => { await store.rollback(rel.id, reason); setRolling(false); setReason('') }, '已开始退回')}>
            <label htmlFor="wb-rb-reason">退回原因会写入日志</label>
            <Input.TextArea id="wb-rb-reason" rows={3} maxLength={300} value={reason} onChange={(e) => setReason(e.target.value)} style={{ marginTop: 8 }} />
          </Modal>
        </>
      ) : (
        <Alert type="info" showIcon title="尚未生成发布单"
          description={env ? `完成 Stage 3 集成合入后，将自动向「${env.name}」发起带 ${topic.id} 语义版本 ID 的发布准备与分级部署。`
            : topic.targetEnv ? `目标环境「${topic.targetEnv}」不存在，无法向它发起发布；请先修改主题的目标环境。`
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
