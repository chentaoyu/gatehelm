import { CheckCircleFilled, ClockCircleOutlined } from '@ant-design/icons'
import { Link, useNavigate, useSearch } from '@tanstack/react-router'
import { Card, Collapse, Empty, Progress, Segmented } from 'antd'
import { useEffect, useMemo, useState } from 'react'
import { DEPLOY, HEALTH, clock, day, deployLabel, isClosed, milestoneState, topicStatuses, type Milestone } from '../model'
import { Mark, StatusTag, ReleaseTag } from '../parts'
import { buildTopicPipelineGraph } from '../pipeline-graph'
import { PipelineInspectorBody, PipelineInspectorDrawer } from '../pipeline-inspector'
import { live, useScoped, useStore } from '../store'
import { TopicTiming } from '../topic-timing'
import { ListFilters, useFilters } from '../workbench'
import { TopicPipelineCanvas } from './topic-canvas'

function dueText(m: Milestone, health: string) {
  if (!m.target) return '未设截止日'
  if (health === '已达成') return `目标 ${day(m.target)}`
  const left = Math.ceil((m.target - Date.now()) / 86_400_000)
  return `目标 ${day(m.target)} · ${left >= 0 ? `还有 ${left} 天` : `已超过 ${-left} 天`}`
}

/** 需求主题（Topics）三栏工作台：左侧主题树 → 中央「交付画布 / 文档与任务」双视图 → 右侧保上下文节点检视 */
export function TopicsPage() {
  const { projects, milestones } = useScoped()
  const { tasks, releases, environments, runs } = useStore()
  const search = useSearch({ strict: false }) as { id?: string }
  const { matches, history, status, risk } = useFilters()
  const riskTopics = risk && new Set(tasks.filter((t) => t.risk === risk
    && (history || (t.status !== 'cancelled' && t.status !== 'archived'))).map((t) => t.milestone))
  const ordered = milestones.filter((m) => (history || m.status !== 'archived') && (!status || (m.status ?? 'active') === status)
    && matches(m.id, m.name, m.goal, m.nonGoals) && (!riskTopics || riskTopics.has(m.id)))
    .sort((a, b) => (b.updatedAt ?? b.target) - (a.updatedAt ?? a.target))
  const toolbar = <div className="between" style={{ marginBottom: 14 }}><ListFilters topics /></div>
  const navigate = useNavigate()
  const [pinnedId, setPinnedId] = useState<string | undefined>(search.id)
  const [viewMode, setViewMode] = useState<'canvas' | 'doc'>('canvas')
  const [selectedNodeId, setSelectedNodeId] = useState<string>()
  const [wide, setWide] = useState(() => matchMedia('(min-width: 1280px)').matches)

  useEffect(() => {
    const mq = matchMedia('(min-width: 1280px)')
    const on = () => setWide(mq.matches)
    mq.addEventListener('change', on)
    return () => mq.removeEventListener('change', on)
  }, [])

  // URL ?id= 优先；没有时沿用上次选中的主题，别的主题更新排序不会把页面换走
  const active = ordered.find((m) => m.id === search.id) ?? ordered.find((m) => m.id === pinnedId) ?? ordered[0]
  // 渲染期同步：主题一变，同一帧就丢掉节点选中，检视面板不会指向别的主题
  if (active?.id !== pinnedId) {
    setPinnedId(active?.id)
    setSelectedNodeId(undefined)
  }
  const deliveryMode = projects.find((p) => p.id === active?.project)?.deliveryMode
  const graph = useMemo(
    () => (active ? buildTopicPipelineGraph(active, tasks, releases, environments, deliveryMode, runs) : undefined),
    [active, tasks, releases, environments, deliveryMode, runs],
  )
  const selectedNode = selectedNodeId ? graph?.nodes.find((n) => n.id === selectedNodeId) : undefined

  useEffect(() => {
    if (selectedNodeId && graph && !graph.nodes.some((n) => n.id === selectedNodeId)) setSelectedNodeId(undefined)
  }, [active?.id, graph, selectedNodeId])

  if (!ordered.length || !active || !graph) {
    return (
      <>{toolbar}<Card size="small" title="需求主题（Topics）">
        <Empty description="没有符合条件的主题。" />
      </Card></>
    )
  }

  const s = milestoneState(active, tasks)
  const open = s.tasks.filter((t) => !isClosed(t))
  const closed = s.tasks.filter(isClosed)
  const cancelled = tasks.filter((t) => t.milestone === active.id && t.status === 'cancelled')
  const plan = active.plan ?? []
  const planDone = plan.filter((x) => x.done).length
  const proj = projects.find((p) => p.id === active.project)
  const byMerge = graph.stageCount === 3
  const dep = active.deploy

  return (
    <>
    {toolbar}
    <div className={`wb-topics${selectedNode && wide ? ' has-insp' : ''}`}>
      {/* 左：需求主题清单 */}
      <aside className="wb-topic-list" aria-label="需求主题列表">
        <div className="wb-subhead" style={{ padding: '0 6px 6px' }}>需求主题（{ordered.length}）</div>
        <ul className="wb-tlist">
          {ordered.map((m) => {
            const ms = milestoneState(m, tasks)
            const on = m.id === active.id
            const own = projects.find((p) => p.id === m.project)
            const pName = own?.name
            return (
              <li key={m.id}>
                <button type="button" className={on ? 'on' : ''} aria-current={on || undefined} onClick={() => void navigate({ to: '/topics', search: { ...search, id: m.id } })}>
                  <div className="between">
                    <span className="mono">{m.id}</span>
                    <span className="marks ob-wrap">
                      {m.status === 'archived' && <Mark tone="neutral">已归档</Mark>}
                      <Mark tone={HEALTH[ms.health]}>{ms.closed}/{ms.tasks.length}</Mark>
                      {m.integration?.status === '待合入' && <Mark tone="warn">待合入</Mark>}
                      {m.deploy && <Mark tone={DEPLOY[m.deploy.state]}>{deployLabel(m.deploy)}</Mark>}
                    </span>
                  </div>
                  <div className="wb-tlist-name">{m.name}</div>
                  {projects.length > 1 && pName && <div className="muted" style={{ fontSize: 11 }}>{pName}</div>}
                </button>
              </li>
            )
          })}
        </ul>
      </aside>

      {/* 中：主题全景画布 / 文档与任务双视图 */}
      <section className="stack" aria-label={`${active.id} 需求主题详情`}>
        <Card
          size="small" className="ob-card"
          title={(
            <span className="between" style={{ justifyContent: 'flex-start' }}>
              <span className="mono">{active.id}</span>
              <strong>{active.name}</strong>
              {proj && <span className="muted" style={{ fontWeight: 400, fontSize: 12 }}>· {proj.name}</span>}
            </span>
          )}
          extra={(
            <span className="marks ob-wrap">
              <Mark tone={HEALTH[s.health]}>{s.health}</Mark>
              {active.integration?.status === '待合入' && <Mark tone="warn">待合入主线</Mark>}
              {dep && <Mark tone={DEPLOY[dep.state]}>{deployLabel(dep)}</Mark>}
            </span>
          )}
        >
          <div className="stack" style={{ gap: 10 }}>
            <div className="between" style={{ justifyContent: 'start' }}>
              <Mark tone="neutral">{topicStatuses[active.status ?? 'active']}</Mark>
            </div>
            <div style={{ overflowWrap: 'anywhere' }}>{active.goal}</div>
            {active.nonGoals && <div className="muted">不做：{active.nonGoals}</div>}
            <div className="between">
              <Segmented
                size="small"
                value={viewMode}
                onChange={(v) => setViewMode(v as 'canvas' | 'doc')}
                options={[{ label: '交付画布', value: 'canvas' }, { label: '文档与任务', value: 'doc' }]}
              />
              {dep?.latestVersion ? (
                <div className="meta">
                  <span>最新版本：<strong className="mono">{dep.latestVersion}</strong></span>
                  {dep.latestRelease && <Link to="/releases">{dep.latestRelease}</Link>}
                  {dep.deployedAt && <span>{day(dep.deployedAt)} {clock(dep.deployedAt).slice(0, 5)} 上线</span>}
                </div>
              ) : (
                <span className="muted" style={{ fontSize: 12 }}>{graph.riskPolicy}</span>
              )}
            </div>
            <div>
              <Progress percent={s.tasks.length ? Math.round((s.closed / s.tasks.length) * 100) : 0} size="small" format={() => `${s.closed}/${s.tasks.length}`} />
              <div className="meta">
                <span>{dueText(active, s.health)}</span>
                {s.added > 0 && <span>比计划多了 {s.added} 个任务</span>}
                {s.health !== '已达成' && <span>还差 {open.length} 个任务{active.exit.length > 0 ? `、${s.unmet} 条达成条件` : ''}</span>}
              </div>
            </div>
          </div>
        </Card>

        {viewMode === 'canvas' && (
          <Card size="small" title={`${byMerge ? '三' : '五'}阶段交付流水线（点击任意节点在右侧检视）`}>
            <TopicPipelineCanvas
              topic={active}
              graph={graph}
              selectedNodeId={selectedNodeId}
              onSelect={(spec) => setSelectedNodeId((cur) => (cur === spec.id ? undefined : spec.id))}
            />
          </Card>
        )}

        {live && <TopicTiming key={active.id} topic={active.id} />}

        {viewMode === 'doc' && (
          <>
            {(active.designDoc || active.specPath) && (
              <Card size="small" title={`设计文档${active.specPath ? ` · ${active.specPath}` : ''}`}>
                <Collapse
                  size="small"
                  ghost
                  defaultActiveKey={['doc']}
                  items={[{
                    key: 'doc',
                    label: active.specPath ? `关联文档 ${active.specPath}（点击折叠/展开）` : '设计正文（点击折叠/展开）',
                    children: active.designDoc
                      ? <pre className="log" style={{ maxHeight: 360 }}>{active.designDoc}</pre>
                      : <div className="muted">文档位于仓库路径：<span className="mono">{active.specPath}</span></div>,
                  }]}
                />
              </Card>
            )}

            {(plan.length > 0 || active.exit.length > 0) && (
              <div className="wb-two">
                {plan.length > 0 && (
                  <Card size="small" title={`实施计划（${planDone}/${plan.length}）`}>
                    <ul className="plain">
                      {plan.map((st, idx) => (
                        <li key={`${idx}-${st.step}`}>
                          {st.done ? <CheckCircleFilled style={{ color: 'var(--ok)' }} /> : <ClockCircleOutlined className="muted" />} <strong>{st.step}</strong>
                          {st.detail && <span className="muted"> — {st.detail}</span>}
                        </li>
                      ))}
                    </ul>
                  </Card>
                )}
                {active.exit.length > 0 && (
                  <Card size="small" title={`达成条件（${active.exit.length - s.unmet}/${active.exit.length}）`}>
                    <ul className="plain">
                      {active.exit.map((e) => (
                        <li key={e.text}>
                          {e.met ? <CheckCircleFilled style={{ color: 'var(--ok)' }} /> : <ClockCircleOutlined className="muted" />} {e.text}
                          <span className="muted">{e.met ? '（已达成）' : '（未达成）'}</span>
                        </li>
                      ))}
                    </ul>
                  </Card>
                )}
              </div>
            )}

            <Card size="small" title={`关联任务（${s.closed}/${s.tasks.length}，点击直接右侧检视）`}>
              {s.tasks.length ? (
                <ul className="wb-task-rows">
                  {[...open, ...closed].map((t) => {
                    const nid = `task:${t.id}`
                    const picked = selectedNodeId === nid
                    return (
                      <li key={t.id} className={picked ? 'on' : ''}>
                        <button type="button" className="wb-task-btn" onClick={() => setSelectedNodeId(picked ? undefined : nid)}>
                          <span className="mono">{t.id}</span>
                          <span className="wb-task-title">{t.title}</span>
                          <StatusTag value={t.status} />
                        </button>
                        <Link to="/task/$id" params={{ id: t.id }} className="muted" style={{ fontSize: 12, whiteSpace: 'nowrap' }}>详情</Link>
                      </li>
                    )
                  })}
                </ul>
              ) : <div className="empty">该主题还没有拆分子任务</div>}
            </Card>

            {cancelled.length > 0 && (
              <details>
                <summary style={{ cursor: 'pointer' }}>已取消的任务（{cancelled.length}）</summary>
                <ul className="rows">
                  {cancelled.map((t) => <li key={t.id} className="between">
                    <Link to="/task/$id" params={{ id: t.id }}>{t.id} {t.title}</Link>
                  </li>)}
                </ul>
              </details>
            )}

            {dep?.releases?.length ? (
              <Card size="small" title={`发布版本记录（${dep.releases.length}）`}>
                <ul className="rows">
                  {dep.releases.map((r) => (
                    <li key={r.id}>
                      <div className="between">
                        <Link to="/releases"><span className="mono">{r.id}</span> · <span className="mono">{r.version}</span></Link>
                        <span className="marks"><Mark tone="neutral">{r.env}</Mark><ReleaseTag status={r.status} /></span>
                      </div>
                      <div className="muted">{day(r.updatedAt)} {clock(r.updatedAt).slice(0, 5)}</div>
                    </li>
                  ))}
                </ul>
              </Card>
            ) : null}

            {active.checkpoints?.length ? (
              <Card size="small" title={`主题交接检查点（${active.checkpoints.length}）`}>
                <ul className="rows">
                  {active.checkpoints.map((cp) => (
                    <li key={cp.id}>
                      <div className="between">
                        <span><strong className="mono">{cp.id}</strong> · {cp.doing}</span>
                        <span className="muted">{cp.actor} · {day(cp.createdAt)} {clock(cp.createdAt).slice(0, 5)}</span>
                      </div>
                      {cp.nextAction && <div className="muted">下一棒：{cp.nextAction}</div>}
                    </li>
                  ))}
                </ul>
              </Card>
            ) : null}
          </>
        )}
      </section>

      {/* 右：宽屏固定分屏节点/任务检视；窄屏自动退化为抽屉 */}
      {selectedNode && wide && (
        <aside className="wb-insp-pane" aria-label="任务检视面板">
          <PipelineInspectorBody key={`${active.id}/${selectedNode.id}`} topic={active} node={selectedNode} onClose={() => setSelectedNodeId(undefined)} />
        </aside>
      )}
      {!wide && <PipelineInspectorDrawer topic={active} node={selectedNode} onClose={() => setSelectedNodeId(undefined)} />}
    </div>
    </>
  )
}
