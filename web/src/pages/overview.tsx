import { Link, useNavigate } from '@tanstack/react-router'
import { Button, Card, Progress } from 'antd'
import { DELIVERY, DEPLOY, HEALTH, QUOTA_LIMIT, clock, day, deployLabel, isClosed, liveIn, milestoneState, tokens, type Project } from '../model'
import { InboxList, Mark, Activity, useInboxCount } from '../parts'
import { live, store, useScoped, useStore } from '../store'
import { Start } from './start'

const POOL: Record<string, string> = { claude: 'Claude', codex: 'Codex', 'antigravity:gemini': 'Antigravity · Gemini', 'antigravity:claude/gpt': 'Antigravity · Claude 和 GPT' }

function ProjectCard({ p }: { p: Project }) {
  const { tasks: all, milestones, environments, releases } = useScoped()
  const go = useNavigate()
  const own = all.filter((t) => t.project === p.id && t.status !== 'cancelled')
  const n = (s: string) => own.filter((t) => t.status === s).length
  const today = new Date().setHours(0, 0, 0, 0)
  const doneToday = own.filter((t) => isClosed(t) && t.updatedAt >= today).length
  const used = own.flatMap((t) => t.dispatches)
  const known = used.filter((d) => d.tokens !== undefined)
  const road = milestones.filter((m) => m.project === p.id).sort((a, b) => a.target - b.target).map((m) => ({ m, s: milestoneState(m, all) }))
  const current = road.find((r) => r.s.health !== '已达成')
  const prod = environments.find((e) => e.project === p.id && e.production)
  const waiting = own.filter((t) => isClosed(t) && !liveIn(t, releases, environments)).length
  const reached = road.filter((r) => r.s.health === '已达成').length
  const mergeOnly = p.deliveryMode === 'merge_only'
  return (
    <Card size="small" className="ob-card" title={p.name} extra={<span className="marks ob-wrap"><Mark tone="neutral">{p.mode}</Mark>{p.paused && <Mark tone="warn">已暂停派工</Mark>}{!p.trusted && <Mark tone="warn">未确认信任</Mark>}{p.deliveryMode && <Mark tone="accent">{DELIVERY[p.deliveryMode] ?? p.deliveryMode}</Mark>}</span>}>
      <div className="stack" style={{ gap: 12 }}>
        <div className="meta"><span className="mono">{p.path}</span><span>分支 {p.branch}</span></div>
        {(p.configError || p.configDiff || p.configYaml || p.testCommand) && <details>
          <summary>项目配置与验证命令</summary>
          {p.configError && <div className="reason">{p.configError}</div>}
          {p.testCommand && <div className="mono">{p.testCommand}</div>}
          {p.configDiff && <pre className="log">{p.configDiff}</pre>}
          {p.configYaml && <pre className="log">{p.configYaml}</pre>}
        </details>}
        {!p.trusted ? (
          <div className="muted">配置未确认，派工受阻，由主会话处理。</div>
        ) : <>
          {current ? (
            <div>
              <div className="between">
                <strong>当前里程碑：{current.m.name}</strong>
                <span className="marks">
                  <Mark tone={HEALTH[current.s.health]}>{current.s.health}</Mark>
                  {current.m.deploy && <Mark tone={DEPLOY[current.m.deploy.state]}>{deployLabel(current.m.deploy)}</Mark>}
                </span>
              </div>
              <Progress size="small" percent={Math.round((current.s.closed / Math.max(1, current.s.tasks.length)) * 100)} format={() => `${current.s.closed}/${current.s.tasks.length}`} />
              <div className="meta"><span>里程碑 {reached}/{road.length} 已达成</span>{current.s.blocked.map((t) => <span key={t.id}>阻塞：<Link to="/task/$id" params={{ id: t.id }}>{t.id} {t.title}</Link></span>)}</div>
            </div>
          ) : <span className="muted">{road.length ? '所有里程碑都已达成' : '还没有里程碑'}</span>}
          <div>{p.controller ? <><span className="muted">{p.controller} 正在：</span>{p.doing ?? '没有上报'}</> : <span className="muted">没有主会话</span>}</div>
          {!prod && mergeOnly
            ? <div><span className="muted">交付方式：</span>测试通过合入主线即完成</div>
            : <div><span className="muted">线上：</span>{prod ? <>{prod.version || '平台还没有部署过'} · {prod.health}{waiting > 0 && <> · <Link to="/releases">{waiting} 个已完成任务还没上线</Link></>}</> : '还没有配置部署环境'}</div>}
          <div className="between">
            <span className="muted">执行中 {n('running')} · 待审查 {n('review')} · 待验收 {n('accept')} · 今天完成 {doneToday} · 用量 {tokens(known.reduce((a, d) => a + d.tokens!, 0))}{known.length < used.length && `（${used.length - known.length} 次派工未统计）`}</span>
            <Button size="small" onClick={() => { store.selectProject(p.id); void go({ to: '/flow' }) }}>查看工作流</Button>
          </div>
        </>}
      </div>
    </Card>
  )
}

export function Overview() {
  const { projects, quota, poolPolicies } = useScoped()
  const all = useStore()
  const starting = live && !all.milestones.length && !all.tasks.length
  const policyByPool = new Map((poolPolicies ?? []).map((p) => [p.pool, p]))
  const count = useInboxCount()
  return (
    <div className="split">
      <div className="stack">
        {starting ? <Start projects={all.projects} connected={all.connected} /> : <h1 className="h1">项目（{projects.length}）</h1>}
        {projects.map((p) => <ProjectCard key={p.id} p={p} />)}
        <Card size="small" title="模型额度（所有项目共用）">
          {quota.pools.length ? <ul className="rows">{quota.pools.map((q) => {
            const pol = policyByPool.get(q.name)
            const limit = pol ? 100 - pol.minRemainingPct : QUOTA_LIMIT
            const blocked = pol ? (!pol.available && !pol.paused) : q.windows.some((w) => w.used > limit)
            return (
              <li key={q.name}>
                <div className="between">
                  <strong>{POOL[q.name] ?? q.name}</strong>
                  <span className="marks">
                    {pol?.paused && <Mark tone="warn">已暂停</Mark>}
                    {blocked && <Mark tone="bad">不能派工</Mark>}
                  </span>
                </div>
                {q.windows.map((w) => {
                  const ignored = pol?.windowPolicy === 'weekly_only' && w.name !== '本周'
                  const over = !ignored && w.used > limit
                  return (
                    <div key={w.name}>
                      <div className="between muted"><span>{w.name}{ignored ? '（不拦截）' : ''}</span>{w.resetsAt && <span>{day(w.resetsAt)} {clock(w.resetsAt).slice(0, 5)} 重置</span>}</div>
                      <Progress aria-label={`${POOL[q.name] ?? q.name} ${w.name}已用`} percent={w.used} size="small" format={(x) => `${x}%`} status={over ? 'exception' : 'normal'} />
                    </div>
                  )
                })}
              </li>
            )
          })}</ul> : <div className="empty">{quota.error ?? '正在查询额度'}</div>}
          {quota.at > 0 && <div className="muted">{day(quota.at)} {clock(quota.at).slice(0, 5)} 查询{quota.error && `，最近一次刷新失败：${quota.error}`}</div>}
        </Card>
      </div>
      <aside className="stack side">
        <Card size="small" title={`最近进展与需要关注（${count}）`}><InboxList /></Card>
        <Activity />
      </aside>
    </div>
  )
}
