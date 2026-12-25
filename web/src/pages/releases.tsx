import { CheckCircleFilled, ClockCircleOutlined, CloseCircleFilled } from '@ant-design/icons'
import { Link, useNavigate, useSearch } from '@tanstack/react-router'
import { Alert, App, Button, Card, Descriptions, Empty, Input, Modal, Segmented } from 'antd'
import { useEffect, useMemo, useRef, useState } from 'react'
import { buildDeployFactoryGraph } from '../deploy-graph'
import { DeployFactoryConsole } from '../deploy-inspector'
import { RELEASE, canApprove, clock, day, isClosed, liveIn, missingForRelease, type Environment, type Project, type Release } from '../model'
import { send } from '../live'
import { Mark, useAct } from '../parts'
import { DeployFactoryCanvas } from './deploy-factory'
import { ReleaseTimeline } from './runs'
import { DeployDialog, Records, ServiceTable } from './services'
import { live, store, useScoped, useStore } from '../store'

const healthTone = { 正常: 'ok', 检查中: 'accent', 异常: 'bad', 未检查: 'neutral' } as const
const icon = {
  pass: <CheckCircleFilled style={{ color: 'var(--ok)' }} />, fail: <CloseCircleFilled style={{ color: 'var(--bad)' }} />,
  pending: <ClockCircleOutlined className="muted" />,
}

function ReleaseCard({ r, onDeploy, onRollback }: { r: Release; onDeploy: () => void; onRollback: () => void }) {
  const { tasks, milestones, releases, environments, runs, connected } = useStore()
  const own = runs.filter((x) => x.release === r.id)
  const act = useAct()
  const env = environments.find((e) => e.id === r.env)!
  const missing = r.status === '准备中' && !r.missing ? missingForRelease(r, tasks, releases) : []
  const running = env?.version === r.version && (r.status === '已上线' || r.status === '观察中')
  const stuck = r.status === '部署失败' || r.status === '退回失败'
  return (
    <Card size="small" title={<><span className="mono">{r.id}</span> {r.version} → {env?.name ?? r.env}</>} extra={<Mark tone={RELEASE[r.status]}>{r.status}</Mark>}>
      <div className="stack" style={{ gap: 12 }}>
        <div className="meta"><span className="mono">{r.commit}</span><span>{day(r.updatedAt)} {clock(r.updatedAt)}</span><span>{r.rollbackTo ? `可退回：${r.rollbackTo.version}` : r.missing ? '正在检查现网' : '没有可退回的版本'}</span>{own.map((x) => <Link key={x.id} to="/runs/$id" params={{ id: x.id }}>{x.id} {x.kind.split(' · ')[1]}</Link>)}</div>
        {!!r.topics?.length && (
          <div className="between" style={{ justifyContent: 'flex-start', gap: 6 }}>
            <span className="muted">需求主题：</span>
            {r.topics.map((tid) => {
              const tp = milestones.find((m) => m.id === tid)
              return <Mark key={tid} tone="accent">{tid}{tp ? ` ${tp.name}` : ''}</Mark>
            })}
          </div>
        )}
        {r.note && <div>{r.note}</div>}
        {!!r.services?.length && <div><span className="muted">服务：</span>{r.services.join('、')}</div>}
        {!!r.migrations?.length && <Alert type="warning" showIcon title={`包含 ${r.migrations.length} 个数据库迁移，由你批准`} description={<>{r.migrations.map((m) => <div key={m} className="mono">{m}</div>)}<div>先备份再迁移。退回只恢复服务版本，数据库改动会保留。</div></>} />}
        <div>包含：{!r.tasks.length && <span className="muted">没有平台任务，只按提交部署</span>}{r.tasks.map((id, i) => { const t = tasks.find((x) => x.id === id); return <span key={id}>{i > 0 && '、'}<Link to="/task/$id" params={{ id }}>{id} {t?.title}</Link></span> })}</div>
        <ul className="plain">{r.checks.map((c) => <li key={c.name}>{icon[c.state]} {c.name}<span className="muted">{c.evidence ? `（${c.evidence}）` : '（未完成）'}</span></li>)}</ul>
        {missing.length > 0 && <Alert type="warning" showIcon title={`还缺 ${missing.length} 项，不能部署`} description={<ul className="missing">{missing.map((m) => <li key={m}>{m}</li>)}</ul>} />}
        {r.status === '待批准' && r.approver === 'agent' && <div className="muted">由主会话批准，你也可以直接操作</div>}
        {canApprove(r, tasks, releases) && <div className="between" style={{ justifyContent: 'flex-start' }}><Button type="primary" disabled={!connected} onClick={onDeploy}>批准部署</Button>{live && <Button disabled={!connected} onClick={() => act(() => send('release_cancel', { release: r.id }), '已取消')}>取消</Button>}</div>}
        {live && <details open={!['已取代', '已取消'].includes(r.status)}><summary>时间线</summary><ReleaseTimeline id={r.id} /></details>}
        {(running || stuck) && r.rollbackTo && <div><Button disabled={!connected} onClick={onRollback}>退回 {r.rollbackTo.version}</Button></div>}
      </div>
    </Card>
  )
}

/** 单个项目的部署工厂区：顶栏环境切换器 + Railway 式 2D 产线画布 + 右侧固定 2D 实时控制台 */
function ProjectFactory({
  project, envs, releases, focus, onClearFocus, onDeploy, onRollback,
}: {
  project: Project; envs: Environment[]; releases: Release[]
  /** URL ?release= 指向的本项目发布单；任何手动选择都会先清掉它 */
  focus?: Release; onClearFocus: () => void
  onDeploy: (r: Release) => void; onRollback: (r: Release) => void
}) {
  const { runs, connected } = useStore()
  const [envId, setEnvId] = useState(() => (envs.find((e) => e.production) ?? envs[0])?.id)
  const [mode, setMode] = useState<'factory' | 'list'>('factory')
  const [selectedNodeId, setSelectedNodeId] = useState<string>()
  const [batchSvc, setBatchSvc] = useState<string[]>()

  const consoleRef = useRef<HTMLElement>(null)

  // 渲染期同步：目标发布单一变，同一帧切到它的环境；清掉参数后停在用户当前的选择上
  const [focused, setFocused] = useState<string>()
  if (focus?.id !== focused) {
    setFocused(focus?.id)
    if (focus) { setEnvId(focus.env); setSelectedNodeId(undefined); setMode('factory') }
  }
  // 窄屏时控制台在画布下方，定位后滚到可见
  useEffect(() => { if (focused) consoleRef.current?.scrollIntoView({ block: 'nearest' }) }, [focused])
  const pick = () => { if (focus) onClearFocus() }

  const activeEnv = envs.find((e) => e.id === envId) ?? envs[0]
  const graph = useMemo(
    () => (activeEnv ? buildDeployFactoryGraph(activeEnv, releases, runs) : undefined),
    [activeEnv, releases, runs],
  )
  const selectedNode = selectedNodeId ? graph?.nodes.find((n) => n.id === selectedNodeId) : undefined
  const behind = (activeEnv?.services ?? []).filter((s) => s.managed && s.need && !s.whole)

  if (!activeEnv || !graph) return null

  return (
    <div className="stack" style={{ gap: 14 }}>
      <div className="between">
        <div className="between" style={{ justifyContent: 'flex-start' }}>
          <h2 className="h2" style={{ margin: 0 }}>{project.name}</h2>
          {envs.length > 1 && (
            <div className="df-env-tabs" role="tablist" aria-label={`${project.name} 环境切换`}>
              {envs.map((e) => {
                const cnt = e.services?.filter((s) => s.managed).length
                return (
                  <button key={e.id} type="button" role="tab" aria-selected={e.id === activeEnv.id}
                    className={e.id === activeEnv.id ? 'on' : ''}
                    onClick={() => { pick(); setEnvId(e.id); setSelectedNodeId(undefined) }}>
                    <span>{e.name}</span>
                    <Mark tone={healthTone[e.health]}>{cnt ? `${cnt} 服务` : e.health}</Mark>
                  </button>
                )
              })}
            </div>
          )}
        </div>
        <div className="between" style={{ justifyContent: 'flex-start' }}>
          {live && behind.length > 1 && (
            <Button size="small" type="primary" disabled={!connected} onClick={() => setBatchSvc(behind.map((s) => s.name))}>
              一键更新 {behind.length} 个落后服务
            </Button>
          )}
          <Segmented
            size="small"
            value={mode}
            onChange={(v) => { pick(); setMode(v as 'factory' | 'list') }}
            options={[{ label: '产线画布', value: 'factory' }, { label: '精准清单', value: 'list' }]}
          />
        </div>
      </div>

      {mode === 'factory' && (
        <div className="df-layout">
          <Card
            size="small"
            title={(
              <span className="between" style={{ justifyContent: 'flex-start' }}>
                <span>{activeEnv.name} · 自动化部署产线</span>
                {activeEnv.head && <span className="mono muted" style={{ fontWeight: 400 }}>HEAD {activeEnv.head}</span>}
              </span>
            )}
            extra={<Mark tone={healthTone[activeEnv.health]}>{activeEnv.health === '未检查' ? '待检查' : activeEnv.health}</Mark>}
          >
            {activeEnv.servicesError && <Alert type="warning" showIcon title="环境状态拉取异常，展示最近快照" description={activeEnv.servicesError} style={{ marginBottom: 10 }} />}
            <DeployFactoryCanvas
              env={activeEnv}
              releases={releases}
              runs={runs}
              selectedNodeId={selectedNode?.id}
              onSelect={(spec) => { pick(); setSelectedNodeId(spec.id) }}
            />
          </Card>

          <aside ref={consoleRef} className="df-console" aria-label={`${activeEnv.name} 实时运维控制台`}>
            <DeployFactoryConsole
              env={activeEnv}
              node={selectedNode}
              focus={focus?.env === activeEnv.id ? focus : undefined}
              onApproveModal={onDeploy}
              onRollbackModal={onRollback}
            />
          </aside>
        </div>
      )}

      {batchSvc && <DeployDialog env={activeEnv} services={batchSvc} onClose={() => setBatchSvc(undefined)} />}
    </div>
  )
}

export function Releases() {
  const { projects, environments, releases, tasks } = useScoped()
  const act = useAct()
  const { message } = App.useApp()
  const [deploying, setDeploying] = useState<Release>()
  const [returning, setReturning] = useState<Release>()
  const [reason, setReason] = useState('')
  const { release: wanted } = useSearch({ strict: false }) as { release?: string }
  const navigate = useNavigate()
  const { releases: allReleases, project } = useStore()
  const target = allReleases.find((r) => r.id === wanted)
  // 目标被项目筛选挡住时切过去；只在目标变化时做，之后手动换项目不受影响
  useEffect(() => {
    if (target && project !== 'all' && project !== target.project) store.selectProject(target.project)
  }, [target?.id])
  const clearFocus = () => void navigate({ to: '/releases', search: {}, replace: true, resetScroll: false })
  const factory = (p: Project, envs: Environment[], mine: Release[]) => (
    <ProjectFactory project={p} envs={envs} releases={mine} focus={mine.find((r) => r.id === wanted)} onClearFocus={clearFocus}
      onDeploy={setDeploying} onRollback={setReturning} />
  )
  const envOf = (r?: Release) => environments.find((e) => e.id === r?.env)
  const shown = projects.filter((p) => environments.some((e) => e.project === p.id))
  const mergeOnly = projects.filter((p) => p.deliveryMode === 'merge_only')
  return (
    <div className="stack" style={{ gap: 28 }}>
      {!shown.length && (mergeOnly.length ? (
        <Card size="small" title="当前不需要部署">
          <p style={{ marginTop: 0 }}>下面的项目采用「纯代码合并交付」，测试通过合入主线即完成：</p>
          <ul className="plain">{mergeOnly.map((p) => <li key={p.id}><strong>{p.name}</strong></li>)}</ul>
          <div className="muted">如需增加部署环境，可前往<Link to="/">项目总览</Link>点击「配置与编排」。</div>
        </Card>
      ) : <Empty description="还没有配置部署环境。可以让主会话在项目配置里写明部署到本机 Docker、K8s，或使用自己的命令。" />)}
      {shown.map((p) => {
        const mine = releases.filter((r) => r.project === p.id)
        const pEnvs = environments.filter((e) => e.project === p.id)
        const urgent = mine.filter((r) => r.status === '待批准' || r.status === '部署失败' || r.status === '退回失败')
        if (live) return (
          <section key={p.id} className="stack" aria-label={`${p.name} 的部署`}>
            {factory(p, pEnvs, mine)}
            {urgent.length > 0 && <div className="roads" style={{ gap: 16 }}>{urgent.map((r) => <ReleaseCard key={r.id} r={r} onDeploy={() => setDeploying(r)} onRollback={() => setReturning(r)} />)}</div>}
            {pEnvs.map((e) => <ServiceTable key={e.id} env={e} />)}
            {mine.length > 0 && <Records list={mine} />}
          </section>
        )
        const waiting = tasks.filter((t) => t.project === p.id && isClosed(t) && !liveIn(t, releases, environments))
        return (
          <section key={p.id} className="stack" aria-label={`${p.name} 的部署`}>
            {factory(p, pEnvs, mine)}
            <div className="envs">
              {pEnvs.map((e) => (
                <Card key={e.id} size="small" title={`${e.name}环境`} extra={<Mark tone={healthTone[e.health]}>{e.health}</Mark>}>
                  <div className="version">{e.version || '还没有部署过'}</div>
                  <div className="meta">{e.version && <><span className="mono">{e.commit}</span><span>{day(e.deployedAt)} {clock(e.deployedAt)} 部署</span></>}{e.target && <span>{e.target}</span>}{e.url && <span className="mono">{e.url}</span>}</div>
                </Card>
              ))}
              <Card size="small" title={`已完成，还没上线（${waiting.length}）`}>
                {waiting.length ? <ul className="plain">{waiting.map((t) => <li key={t.id}><Link to="/task/$id" params={{ id: t.id }}>{t.id} {t.title}</Link></li>)}</ul> : <span className="muted">完成的任务都已上线</span>}
              </Card>
            </div>
            <div className="roads" style={{ gap: 16 }}>
              {mine.map((r) => <ReleaseCard key={r.id} r={r} onDeploy={() => setDeploying(r)} onRollback={() => setReturning(r)} />)}
            </div>
          </section>
        )
      })}
      <Modal title={`批准部署：${deploying?.version ?? ''}`} open={!!deploying} okText="确认部署" cancelText="取消" onCancel={() => setDeploying(undefined)}
        onOk={() => act(async () => {
          const missing = await store.deploy(deploying!.id)
          setDeploying(undefined)
          if (missing.length) message.warning(`还缺 ${missing.length} 项，不能部署`)
          else message.success('已开始部署')
        })}>
        {deploying && <Descriptions column={1} size="small" items={[
          { key: 'e', label: '环境', children: `${envOf(deploying)?.name}（${envOf(deploying)?.url || envOf(deploying)?.target}）` },
          { key: 'v', label: '版本', children: `${envOf(deploying)?.version || deploying.rollbackTo?.version} → ${deploying.version}` },
          ...(Object.keys(deploying.images ?? {}).length ? [{ key: 'i', label: '更新镜像', children: <div>{Object.entries(deploying.images!).map(([k, v]) => <div key={k}>{k}：<span className="mono">{v}</span></div>)}</div> }] : []),
          { key: 't', label: '包含', children: deploying.tasks.join('、') || '没有平台任务' },
          ...(deploying.migrations?.length ? [{ key: 'm', label: '数据库迁移', children: <div>{deploying.migrations.map((m) => <div key={m} className="mono">{m}</div>)}</div> }] : []),
          ...(deploying.before?.length ? [{ key: 'b', label: '部署前先做', children: deploying.before.join('、') }] : []),
          ...(deploying.avoid?.length ? [{ key: 'a', label: '避开时间', children: deploying.avoid.join('、') }] : []),
          { key: 'r', label: '出问题时', children: `${deploying.autoRollback === false ? '停下等你处理，可退回' : live ? '自动退回' : '退回'} ${deploying.rollbackTo?.version}` },
        ]} />}
      </Modal>
      <Modal title={`退回到 ${returning?.rollbackTo?.version ?? ''}`} open={!!returning} okText="确认退回" cancelText="取消" okButtonProps={{ danger: true, disabled: !reason.trim() }} onCancel={() => setReturning(undefined)}
        onOk={() => act(async () => { await store.rollback(returning!.id, reason); setReturning(undefined); setReason('') }, live ? '已开始退回' : '已退回')}>
        <label htmlFor="rollback-reason">退回原因会写入日志</label>
        <Input.TextArea id="rollback-reason" rows={3} maxLength={300} value={reason} onChange={(e) => setReason(e.target.value)} style={{ marginTop: 8 }} />
      </Modal>
    </div>
  )
}
