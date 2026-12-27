import { Link, useParams } from '@tanstack/react-router'
import { Alert, Button, Card, Result, Skeleton, Table } from 'antd'
import { errorText, readReleasePreview } from '../live'
import { useEffect, useState } from 'react'
import { SERVICE, clock, day, type Environment, type Release, type Service } from '../model'
import type { Run, StepState } from '../pipeline'
import { Mark, MigrationNotice, SourceTag, ReleaseTag } from '../parts'
import { PodLogsPanel } from '../pod-logs'
import { useStore } from '../store'
import { LiveLog, TextFile, icon, took, word } from './runs'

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
const Last = ({ r }: { r?: Release }) => (r ? <span className="meta"><Link to="/release/$id" params={{ id: r.id }}>{r.id}</Link><ReleaseTag status={r.status} /><span>{day(r.updatedAt)} {clock(r.updatedAt).slice(0, 5)}</span></span> : <span className="muted">平台还没有部署过</span>)

interface Preview {
  short: string; added: string[]; migrations: string[]; windows: string[]; missing: string[]; tests_reused?: string; tests_seconds?: number; auto_rollback: boolean
  services: { name: string; from: string; commits: string[]; total: number; files: number; settings: string[] }[]
}

export function ReleasePreview({ env, services }: { env: Environment; services: string[] }) {
  const [open, setOpen] = useState(false)
  const query = JSON.stringify({ project: env.project, env: env.id.slice(env.project.length + 1), service: services })
  return <details onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary>查看发布差异</summary>
    {open && <PreviewDetails key={query} query={query} />}
  </details>
}

function PreviewDetails({ query }: { query: string }) {
  const [got, setGot] = useState<Preview>()
  const [error, setError] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    readReleasePreview(query, signal).then((body) => {
      const preview = body as Preview
      if (!Array.isArray(preview?.services) || !Array.isArray(preview.missing) || !Array.isArray(preview.migrations)) {
        throw new Error('发布差异数据不完整')
      }
      if (!signal.aborted) setGot(preview)
    }).catch((e: Error) => { if (!signal.aborted) setError(errorText(e)) })
    return () => controller.abort()
  }, [query])
  if (error) return <Alert type="error" showIcon title={error} />
  if (!got) return <Skeleton active />
  return (
    <div className="stack">
      {got.missing.length > 0 && <Alert type="warning" showIcon title="现在不能部署" description={<ul className="missing">{got.missing.map((m) => <li key={m}>{m}</li>)}</ul>} />}
      <MigrationNotice migrations={got.migrations} added={got.added} />
      {got.services.map((s) => <div key={s.name}>
        <div className="between"><strong>{s.name}</strong><span className="mono">{s.from || '未知'} → {got.short}</span></div>
        {s.settings.map((x) => <div key={x} className="mono">{x}</div>)}
        {s.commits.length ? <details open={got.services.length === 1}><summary>{s.total} 个提交，{s.files} 个文件</summary><ul className="commits">{s.commits.map((c) => <li key={c}>{c}</li>)}{s.total > s.commits.length && <li className="muted">还有 {s.total - s.commits.length} 个更早的提交</li>}</ul></details>
          : <div className="muted">{s.settings.length ? '代码没有变化，只更新开关' : '代码没有变化，会重新构建并重启'}</div>}
      </div>)}
      <ul className="plain">
        <li>测试：{got.tests_reused ? `已在 ${got.tests_reused} 通过，不重复运行` : `需要运行全部测试${got.tests_seconds ? `，上次用了 ${took(got.tests_seconds)}` : ''}`}</li>
        <li>出问题时：{got.auto_rollback ? '自动退回现在的版本' : '暂停，由主会话处理'}</li>
        {got.windows.length > 0 && <li>避开时间：{got.windows.join('、')}</li>}
      </ul>
    </div>
  )
}

/** 环境内服务现状和历史 */
export function ServiceTable({ env }: { env: Environment }) {
  const { releases, projects } = useStore()
  const trusted = projects.find((p) => p.id === env.project)?.trusted
  const list = env.services ?? []
  const behind = list.filter((s) => s.managed && s.need && !s.whole)
  const health = { 正常: 'ok', 检查中: 'accent', 异常: 'bad', 未检查: 'neutral' } as const
  return (
    <Card size="small" title={env.name} extra={<Mark tone={health[env.health]}>{env.health === '未检查' ? '没有定时检查' : env.health}</Mark>}>
      <div className="stack" style={{ gap: 12 }}>
        <div className="between">
          <div className="meta"><span>{env.target}</span>{env.url && <span className="mono">{env.url}</span>}{env.head && <span>主线最新 <span className="mono">{env.head}</span></span>}{!!env.servicesAt && <span>{clock(env.servicesAt)} 读取</span>}</div>
          {behind.length > 1 && <ReleasePreview env={env} services={behind.map((s) => s.name)} />}
        </div>
        {env.servicesError && <Alert type="warning" showIcon title="没有读到最新状态，下面可能是旧数据" description={env.servicesError} />}
        {!trusted && <Alert type="warning" showIcon title="项目配置未确认，由主会话处理" />}
        {!env.services ? trusted && <Skeleton active paragraph={{ rows: 3 }} /> : <Table<Service> rowKey="name" size="small" pagination={false} dataSource={list} className="services" columns={[
          { title: '服务', render: (_, s) => <><div style={{ fontWeight: 500 }}>{s.managed ? <Link to="/service/$project/$env/$name" params={link(env, s)}>{s.name}</Link> : s.name}</div>
            <div className="narrow"><div className="mono muted">{s.version || '—'}</div><Behind s={s} /></div></> },
          { title: '现网版本', responsive: ['md'], render: (_, s) => <span className="mono" title={s.image}>{s.version || '—'}</span> },
          { title: '状态', width: 116, render: (_, s) => <State s={s} env={env} /> },
          { title: '和主线相比', responsive: ['md'], render: (_, s) => <Behind s={s} /> },
          { title: '最近部署', responsive: ['lg'], render: (_, s) => s.managed && <Last r={history(releases, env.id, s).find((r) => r.status !== '已取消')} /> },
          { title: '日志', width: 92, render: (_, s) => s.managed && <Link to="/service/$project/$env/$name" params={link(env, s)} aria-label={`${s.name} 的部署日志`}>部署日志</Link> },
        ]} />}
      </div>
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
  const { releases, environments } = useStore()
  const r = releases.find((x) => x.id === id)
  const env = environments.find((e) => e.id === r?.env)
  if (!r) return <Result status="404" title="没有这次部署，或记录太早已不显示" extra={<Link to="/releases">返回部署</Link>} />
  return (
    <div className="stack">
      <div>
        <Link to="/releases">← 部署</Link>
        <div className="between" style={{ marginTop: 8 }}>
          <div className="between" style={{ justifyContent: 'flex-start' }}><h1 className="h1">{r.id} · {r.services?.join('、') || env?.name}</h1><ReleaseTag status={r.status} /></div>
          {r.status === '待批准' && <span className="muted">发布尚未完成，由主会话处理</span>}
        </div>
        <div className="meta" style={{ marginTop: 8 }}><span>{env?.name}</span><span className="mono">{r.rollbackTo?.version ?? '…'} → {r.commit}</span><span>{r.by} 启动</span><span>{day(r.updatedAt)} {clock(r.updatedAt)}</span>
          {(r.services ?? []).map((s) => <Link key={s} to="/service/$project/$env/$name" params={{ project: r.project, env: r.env.slice(r.project.length + 1), name: s }}>{s} 的历史</Link>)}</div>
        {r.note && <div style={{ marginTop: 8 }}>{r.note}</div>}
      </div>
      <MigrationNotice migrations={r.migrations} before={r.before} />
      <ReleaseLog id={r.id} />
    </div>
  )
}

export function ServicePage() {
  const p = useParams({ from: '/service/$project/$env/$name' })
  const { environments, releases } = useStore()
  const [open, setOpen] = useState<string>()
  const env = environments.find((e) => e.id === `${p.project}/${p.env}`)
  const s = env?.services?.find((x) => (p.name === '_' ? x.whole : x.name === p.name))
  if (env && !env.services) return <Skeleton active />
  if (!env || !s) return <Result status="404" title="没有这个服务" extra={<Link to="/releases">返回部署</Link>} />
  const own = history(releases, env.id, s)
  const shown = own.find((r) => r.id === open) ?? own[0]
  return (
    <div className="stack">
      <div>
        <Link to="/releases">← 部署</Link>
        <div className="between" style={{ marginTop: 8 }}>
          <div className="between" style={{ justifyContent: 'flex-start' }}><h1 className="h1">{s.name}</h1><State s={s} env={env} /><Behind s={s} /></div>
          {s.managed && <ReleasePreview env={env} services={s.whole ? [] : [s.name]} />}
        </div>
        <div className="meta" style={{ marginTop: 8 }}><span>{env.name}</span><span>{env.target}</span><span className="mono">{s.image || s.version}</span>{!!s.avoid?.length && <span>避开 {s.avoid.join('、')}</span>}</div>
      </div>
      <Card size="small" title="Pod 与容器运行日志">
        <PodLogsPanel project={p.project} envKey={p.env} service={s.name} />
      </Card>
      {!own.length ? <Card size="small"><div className="empty">平台还没有部署过这个服务。</div></Card> : <>
        <Card size="small" title={`部署历史（${own.length}）`}>
          <div className="picks">{own.map((r) => <button type="button" key={r.id} aria-pressed={r.id === shown.id} onClick={() => setOpen(r.id)}>
            <span className="mono">{r.id}</span><ReleaseTag status={r.status} /><span className="mono muted">{r.commit}</span><span className="muted">{day(r.updatedAt)} {clock(r.updatedAt).slice(0, 5)}</span></button>)}</div>
        </Card>
        <ReleaseLog key={shown.id} id={shown.id} />
      </>}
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
        { title: '状态', width: 90, render: (_, r) => <ReleaseTag status={r.status} /> },
        { title: '由谁启动', responsive: ['md'], width: 130, render: (_, r) => r.by },
        { title: '时间', responsive: ['md'], width: 130, render: (_, r) => <span className="mono">{day(r.updatedAt)} {clock(r.updatedAt)}</span> },
      ]} />
    </Card>
  )
}
