import { Link, useNavigate, useParams } from '@tanstack/react-router'
import { Alert, Button, Card, Input, Modal, Result, Skeleton, Table } from 'antd'
import { useEffect, useState } from 'react'
import { RELEASE, SERVICE, clock, day, type Environment, type Release, type Service } from '../model'
import { send } from '../live'
import type { Run, StepState } from '../pipeline'
import { Mark, SourceTag, useAct } from '../parts'
import { PodLogsPanel } from '../pod-logs'
import { store, useStore } from '../store'
import { LiveLog, TextFile, icon, took, word } from './runs'

const BUSY = ['准备中', '待批准', '部署中', '退回中']
const num = (r: Release) => Number(r.id.slice(4))
/** 包含这个服务的部署，新的在前 */
const history = (releases: Release[], env: string, s: Service) =>
  releases.filter((r) => r.env === env && (s.whole || r.services?.includes(s.name))).sort((a, b) => num(b) - num(a))
const link = (env: Environment, s: Service) => ({ project: env.project, env: env.id.slice(env.project.length + 1), name: s.whole ? '_' : s.name })

function Behind({ s }: { s: Service }) {
  if (!s.managed) return <span className="muted">第三方组件，只看状态</span>
  if (s.need === undefined) return <span className="muted">—</span>
  if (!s.need) return <span className="muted">最新</span>
  return <span className="marks">
    {!!s.behind && <Mark tone="warn">落后 {s.behind} 个提交</Mark>}
    {s.behind === null && <Mark tone="neutral">看不出版本</Mark>}
    {!!s.drift?.length && <Mark tone="warn">{s.drift.length} 个开关不一致</Mark>}
    {s.behind === 0 && !s.drift?.length && <span className="muted">每次都可以部署</span>}
  </span>
}
const State = ({ s, env }: { s: Service; env: Environment }) => {
  const known = s.whole ? ({ 正常: '正常', 异常: '异常', 检查中: '更新中', 未检查: '未知' } as const)[env.health] : s.state
  return <span className="marks"><Mark tone={SERVICE[known]}>{known}</Mark>{s.ready && <span className="mono muted">{s.ready}</span>}</span>
}
const Last = ({ r }: { r?: Release }) => (r ? <span className="meta"><Link to="/release/$id" params={{ id: r.id }}>{r.id}</Link><Mark tone={RELEASE[r.status]}>{r.status}</Mark><span>{day(r.updatedAt)} {clock(r.updatedAt).slice(0, 5)}</span></span> : <span className="muted">平台还没有部署过</span>)

interface Preview {
  commit: string; short: string; added: string[]; migrations: string[]; windows: string[]; missing: string[]; tests_reused?: string; tests_seconds?: number; auto_rollback: boolean
  services: { name: string; from: string; commits: string[]; total: number; files: number; settings: string[] }[]
}

/** 部署前先看清楚要更新什么，确认就是批准，之后测试、构建、部署一次完成 */
export function DeployDialog({ env, services, onClose }: { env: Environment; services: string[]; onClose: () => void }) {
  const [got, setGot] = useState<Preview>()
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const go = useNavigate()
  const { connected } = useStore()
  const act = useAct()
  const args = { project: env.project, env: env.id.slice(env.project.length + 1), service: services }
  const key = JSON.stringify(args)
  useEffect(() => {
    let gone = false
    send('release_preview', JSON.parse(key) as Record<string, unknown>).then((x) => { if (!gone) setGot(x as Preview) }).catch((e: Error) => { if (!gone) setError(e.message) })
    return () => { gone = true }
  }, [key])
  const names = got?.services.map((s) => s.name) ?? services
  return (
    <Modal open title={`部署${names.length === 1 ? ` ${names[0]}` : names.length ? ` ${names.length} 个服务` : `${env.name}`}`} okText="确认部署" cancelText="取消" onCancel={onClose} confirmLoading={busy}
      okButtonProps={{ disabled: !got || got.missing.length > 0 || !connected }}
      onOk={() => act(async () => {
        setBusy(true)
        try {
          const r = await send('release', { ...args, service: names, commit: got!.commit, auto: true }) as { release: string }
          onClose()
          void go({ to: '/release/$id', params: { id: r.release } })
        } finally { setBusy(false) }
      })}>
      {error ? <Alert type="error" showIcon title={error} /> : !got ? <Skeleton active /> : <div className="stack">
        {got.missing.length > 0 && <Alert type="warning" showIcon title="现在不能部署" description={<ul className="missing">{got.missing.map((m) => <li key={m}>{m}</li>)}</ul>} />}
        {got.migrations.length > 0 && <Alert type="warning" showIcon title={`包含 ${got.migrations.length} 个数据库迁移`} description={<>{got.migrations.map((m) => <div key={m} className="mono">{m}</div>)}<div>会先备份再迁移。退回只恢复服务，数据库改动会保留。{got.added.length > 0 && `迁移需要一起部署 ${got.added.join('、')}。`}</div></>} />}
        {got.services.map((s) => <div key={s.name}>
          <div className="between"><strong>{s.name}</strong><span className="mono">{s.from || '未知'} → {got.short}</span></div>
          {s.settings.map((x) => <div key={x} className="mono">{x}</div>)}
          {s.commits.length ? <details open={got.services.length === 1}><summary>{s.total} 个提交，{s.files} 个文件</summary><ul className="commits">{s.commits.map((c) => <li key={c}>{c}</li>)}{s.total > s.commits.length && <li className="muted">还有 {s.total - s.commits.length} 个更早的提交</li>}</ul></details>
            : <div className="muted">{s.settings.length ? '代码没有变化，只更新开关' : '代码没有变化，会重新构建并重启'}</div>}
        </div>)}
        <ul className="plain">
          <li>测试：{got.tests_reused ? `已在 ${got.tests_reused} 通过，不重复运行` : `需要运行全部测试${got.tests_seconds ? `，上次用了 ${took(got.tests_seconds)}` : ''}`}</li>
          <li>出问题时：{got.auto_rollback ? '自动退回现在的版本' : '停下等你处理'}</li>
          {got.windows.length > 0 && <li>避开时间：{got.windows.join('、')}</li>}
        </ul>
      </div>}
    </Modal>
  )
}

export function RollbackDialog({ r, onClose }: { r: Release; onClose: () => void }) {
  const [reason, setReason] = useState('')
  const act = useAct()
  return (
    <Modal open title={`退回到 ${r.rollbackTo?.version ?? ''}`} okText="确认退回" cancelText="取消" okButtonProps={{ danger: true, disabled: !reason.trim() }} onCancel={onClose}
      onOk={() => act(async () => { await store.rollback(r.id, reason); onClose() }, '已开始退回')}>
      {!!r.services?.length && <p>会退回 {r.id} 更新的服务：{r.services.join('、')}。之后又单独更新过的服务不受影响。</p>}
      {!!r.migrations?.length && <p>数据库改动会保留。</p>}
      <label htmlFor="rollback-reason">退回原因会写入日志</label>
      <Input.TextArea id="rollback-reason" rows={3} maxLength={300} value={reason} onChange={(e) => setReason(e.target.value)} style={{ marginTop: 8 }} />
    </Modal>
  )
}

function Actions({ env, s, releases }: { env: Environment; s: Service; releases: Release[] }) {
  const [open, setOpen] = useState(false)
  const { connected } = useStore()
  if (!s.managed) return null
  const busy = releases.find((r) => BUSY.includes(r.status))
  return (
    <span className="actions">
      <Button size="small" type={s.need ? 'primary' : 'default'} disabled={!connected || !!busy} onClick={() => setOpen(true)} aria-label={`部署 ${s.name}`}>{busy ? busy.status : '部署'}</Button>
      <Link to="/service/$project/$env/$name" params={link(env, s)} aria-label={`${s.name} 的部署日志`}>部署日志</Link>
      {open && <DeployDialog env={env} services={s.whole ? [] : [s.name]} onClose={() => setOpen(false)} />}
    </span>
  )
}

/** 一个环境的全部服务，每个都能单独部署 */
export function ServiceTable({ env }: { env: Environment }) {
  const { releases, projects, connected } = useStore()
  const trusted = projects.find((p) => p.id === env.project)?.trusted
  const [all, setAll] = useState<string[]>()
  const list = env.services ?? []
  const behind = list.filter((s) => s.managed && s.need && !s.whole)
  const health = { 正常: 'ok', 检查中: 'accent', 异常: 'bad', 未检查: 'neutral' } as const
  return (
    <Card size="small" title={env.name} extra={<Mark tone={health[env.health]}>{env.health === '未检查' ? '没有定时检查' : env.health}</Mark>}>
      <div className="stack" style={{ gap: 12 }}>
        <div className="between">
          <div className="meta"><span>{env.target}</span>{env.url && <span className="mono">{env.url}</span>}{env.head && <span>主线最新 <span className="mono">{env.head}</span></span>}{!!env.servicesAt && <span>{clock(env.servicesAt)} 读取</span>}</div>
          {behind.length > 1 && <Button size="small" disabled={!connected} onClick={() => setAll(behind.map((s) => s.name))}>部署全部 {behind.length} 个有更新的服务</Button>}
        </div>
        {env.servicesError && <Alert type="warning" showIcon title="没有读到最新状态，下面可能是旧数据" description={env.servicesError} />}
        {!trusted && <Alert type="warning" showIcon title="项目配置等待你确认，确认后才能读取服务和部署" description={<Link to="/">去总览确认</Link>} />}
        {!env.services ? trusted && <Skeleton active paragraph={{ rows: 3 }} /> : <Table<Service> rowKey="name" size="small" pagination={false} dataSource={list} className="services" columns={[
          { title: '服务', render: (_, s) => <><div style={{ fontWeight: 500 }}>{s.managed ? <Link to="/service/$project/$env/$name" params={link(env, s)}>{s.name}</Link> : s.name}</div>
            <div className="narrow"><div className="mono muted">{s.version || '—'}</div><Behind s={s} /></div></> },
          { title: '现网版本', responsive: ['md'], render: (_, s) => <span className="mono" title={s.image}>{s.version || '—'}</span> },
          { title: '状态', width: 116, render: (_, s) => <State s={s} env={env} /> },
          { title: '和主线相比', responsive: ['md'], render: (_, s) => <Behind s={s} /> },
          { title: '最近部署', responsive: ['lg'], render: (_, s) => s.managed && <Last r={history(releases, env.id, s).find((r) => r.status !== '已取消')} /> },
          { title: '操作', width: 150, render: (_, s) => <Actions env={env} s={s} releases={history(releases, env.id, s)} /> },
        ]} />}
      </div>
      {all && <DeployDialog env={env} services={all} onClose={() => setAll(undefined)} />}
    </Card>
  )
}

/** 一次部署的每一步和它的日志。运行中自动跟到正在执行的一步，也可以回看前面的 */
export function ReleaseLog({ id }: { id: string }) {
  const { runs, events } = useStore()
  const [picked, setPicked] = useState<string>()
  const own = runs.filter((r) => r.release === id).sort((a, b) => Number(a.id.slice(4)) - Number(b.id.slice(4)))
  const steps = own.flatMap((run) => run.steps.map((step, i) => ({ key: `${run.id}-${i}`, run, step, i })))
  const did = steps.filter((x) => x.step.startedAt)
  const auto = did.find((x) => x.step.state === 'running') ?? did.findLast((x) => x.step.state === 'fail') ?? did.findLast((x) => x.step.name !== '保存结果')
  const now = steps.find((x) => x.key === picked) ?? auto
  const file = now?.run.artifacts.find((a) => a.step === now.i && a.type === '日志')
  const last = own.at(-1)
  const told = events.filter((e) => new RegExp(`${id}(?!\\d)`).test(e.text))
  return (
    <div className="logs">
      <Card size="small" title="步骤">
        {own.map((run) => <Phase key={run.id} run={run} now={now?.key} pick={setPicked} />)}
        {!own.length && <div className="empty">还没有开始</div>}
        {picked && last?.status === '运行中' && <Button size="small" onClick={() => setPicked(undefined)}>跟随最新一步</Button>}
      </Card>
      <div className="stack">
        {last?.status === '运行中' && !last.steps.some((s) => s.startedAt) && <Alert type="info" showIcon title="正在排队，前面的部署结束后自动开始" />}
        {now?.run.failures?.map((f) => <Alert key={f.name} type="error" showIcon title={`失败：${f.name}`} description={f.message} />)}
        {now && (now.run.status === '运行中' ? <LiveLog key={now.key} id={now.run.id} step={now.i} />
          : <Card size="small" title={now.step.name} extra={file?.url && <a href={file.url} target="_blank" rel="noreferrer">打开原文件</a>}>
            {file ? <TextFile key={file.id} a={file} /> : <div className="empty">这一步没有输出，或日志已到期清理</div>}
          </Card>)}
        <Card size="small" title="谁做了什么"><ul className="feed" aria-label={`${id} 的记录`}>{told.map((e) => <li key={e.seq}><span className="mono muted">{clock(e.time)}</span><SourceTag value={e.source} /><span className="feed-text">{e.text}<span className="meta">{e.actor}</span></span></li>)}</ul></Card>
      </div>
    </div>
  )
}

const quiet: StepState[] = ['pending', 'skipped']
function Phase({ run, now, pick }: { run: Run; now?: string; pick: (key: string) => void }) {
  return (
    <section className="phase" aria-label={run.kind.split(' · ')[1]}>
      <div className="between"><strong>{run.kind.split(' · ')[1]}</strong><Link to="/runs/$id" params={{ id: run.id }} className="mono">{run.id}</Link></div>
      <ul>{run.steps.map((s, i) => {
        const key = `${run.id}-${i}`
        return <li key={key}><button type="button" aria-current={key === now} disabled={quiet.includes(s.state)} onClick={() => pick(key)}>
          {icon[s.state]}<span className="grow">{s.name}</span><span className="muted">{s.seconds !== undefined && !quiet.includes(s.state) && s.state !== 'running' ? took(s.seconds) : word[s.state]}</span>
        </button></li>
      })}</ul>
    </section>
  )
}

export function ReleasePage() {
  const { id } = useParams({ from: '/release/$id' })
  const { releases, environments, connected } = useStore()
  const [back, setBack] = useState(false)
  const act = useAct()
  const r = releases.find((x) => x.id === id)
  const env = environments.find((e) => e.id === r?.env)
  if (!r) return <Result status="404" title="没有这次部署，或记录太早已不显示" extra={<Link to="/releases">返回部署</Link>} />
  const can = (r.status === '已上线' || r.status === '部署失败' || r.status === '退回失败') && r.rollbackTo
  return (
    <div className="stack">
      <div>
        <Link to="/releases">← 部署</Link>
        <div className="between" style={{ marginTop: 8 }}>
          <div className="between" style={{ justifyContent: 'flex-start' }}><h1 className="h1">{r.id} · {r.services?.join('、') || env?.name}</h1><Mark tone={RELEASE[r.status]}>{r.status}</Mark></div>
          <span className="actions">
            {r.status === '待批准' && <><Button type="primary" disabled={!connected} onClick={() => act(async () => { const m = await store.deploy(r.id); if (m.length) throw new Error(m.join('；')) }, '已开始部署')}>批准部署</Button>
              <Button disabled={!connected} onClick={() => act(() => send('release_cancel', { release: r.id }), '已取消')}>取消</Button></>}
            {can && <Button disabled={!connected} onClick={() => setBack(true)}>退回 {r.rollbackTo!.version}</Button>}
          </span>
        </div>
        <div className="meta" style={{ marginTop: 8 }}><span>{env?.name}</span><span className="mono">{r.rollbackTo?.version ?? '…'} → {r.commit}</span><span>{r.by} 启动</span><span>{day(r.updatedAt)} {clock(r.updatedAt)}</span>
          {(r.services ?? []).map((s) => <Link key={s} to="/service/$project/$env/$name" params={{ project: r.project, env: r.env.slice(r.project.length + 1), name: s }}>{s} 的历史</Link>)}</div>
        {r.note && <div style={{ marginTop: 8 }}>{r.note}</div>}
      </div>
      {!!r.migrations?.length && <Alert type="warning" showIcon title={`包含 ${r.migrations.length} 个数据库迁移`} description={r.migrations.map((m) => <div key={m} className="mono">{m}</div>)} />}
      <ReleaseLog id={r.id} />
      {back && <RollbackDialog r={r} onClose={() => setBack(false)} />}
    </div>
  )
}

export function ServicePage() {
  const p = useParams({ from: '/service/$project/$env/$name' })
  const { environments, releases } = useStore()
  const [open, setOpen] = useState<string>()
  const [back, setBack] = useState<Release>()
  const env = environments.find((e) => e.id === `${p.project}/${p.env}`)
  const s = env?.services?.find((x) => (p.name === '_' ? x.whole : x.name === p.name))
  if (env && !env.services) return <Skeleton active />
  if (!env || !s) return <Result status="404" title="没有这个服务" extra={<Link to="/releases">返回部署</Link>} />
  const own = history(releases, env.id, s)
  const shown = own.find((r) => r.id === open) ?? own[0]
  const holding = own.find((r) => r.status === '已上线')
  return (
    <div className="stack">
      <div>
        <Link to="/releases">← 部署</Link>
        <div className="between" style={{ marginTop: 8 }}>
          <div className="between" style={{ justifyContent: 'flex-start' }}><h1 className="h1">{s.name}</h1><State s={s} env={env} /><Behind s={s} /></div>
          <span className="actions">{holding?.rollbackTo && !own.some((r) => BUSY.includes(r.status)) && <Button size="small" onClick={() => setBack(holding)}>退回 {holding.rollbackTo.version}</Button>}<Actions env={env} s={s} releases={own} /></span>
        </div>
        <div className="meta" style={{ marginTop: 8 }}><span>{env.name}</span><span>{env.target}</span><span className="mono">{s.image || s.version}</span>{!!s.avoid?.length && <span>避开 {s.avoid.join('、')}</span>}</div>
      </div>
      <Card size="small" title="Pod 与容器运行日志">
        <PodLogsPanel project={p.project} envKey={p.env} service={s.name} />
      </Card>
      {!own.length ? <Card size="small"><div className="empty">平台还没有部署过这个服务。点“部署”后，每一步的日志会显示在这里。</div></Card> : <>
        <Card size="small" title={`部署历史（${own.length}）`}>
          <div className="picks">{own.map((r) => <button type="button" key={r.id} aria-pressed={r.id === shown.id} onClick={() => setOpen(r.id)}>
            <span className="mono">{r.id}</span><Mark tone={RELEASE[r.status]}>{r.status}</Mark><span className="mono muted">{r.commit}</span><span className="muted">{day(r.updatedAt)} {clock(r.updatedAt).slice(0, 5)}</span></button>)}</div>
        </Card>
        <ReleaseLog key={shown.id} id={shown.id} />
      </>}
      {back && <RollbackDialog r={back} onClose={() => setBack(undefined)} />}
    </div>
  )
}

/** 全部部署记录 */
export function Records({ list }: { list: Release[] }) {
  const { environments } = useStore()
  return (
    <Card size="small" title={`部署记录（${list.length}）`}>
      <Table<Release> rowKey="id" size="small" pagination={{ pageSize: 10, hideOnSinglePage: true }} dataSource={list} columns={[
        { title: '编号', width: 80, render: (_, r) => <Link to="/release/$id" params={{ id: r.id }}>{r.id}</Link> },
        { title: '服务', render: (_, r) => <>{r.services?.join('、') || environments.find((e) => e.id === r.env)?.name}{r.note && <div className="muted">{r.note}</div>}</> },
        { title: '版本', responsive: ['md'], width: 90, render: (_, r) => <span className="mono">{r.commit}</span> },
        { title: '状态', width: 90, render: (_, r) => <Mark tone={RELEASE[r.status]}>{r.status}</Mark> },
        { title: '由谁启动', responsive: ['md'], width: 130, render: (_, r) => r.by },
        { title: '时间', responsive: ['md'], width: 130, render: (_, r) => <span className="mono">{day(r.updatedAt)} {clock(r.updatedAt)}</span> },
      ]} />
    </Card>
  )
}
