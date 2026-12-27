import { Link } from '@tanstack/react-router'
import { Button, Card, Input, Select, Statistic, Table } from 'antd'
import { useState } from 'react'
import { selfChecks } from '../data'
import { RISK, SOURCE, clock, day, missingForClose, tokens, type Category, type Dispatch, type ModelEntry, type PoolEffectiveModels, type PoolPolicy, type Scorecard, type ScorecardRow, type Source, type Task } from '../model'
import { Feed, Mark, StatusTag } from '../parts'
import { live, useScoped } from '../store'

const mark = { pass: ['通过', 'ok'], warn: ['提醒', 'warn'], block: ['阻塞', 'bad'] } as const
const POOL_NAME: Record<string, string> = {
  claude: 'Claude',
  codex: 'Codex',
  'antigravity:gemini': 'Antigravity · Gemini',
  'antigravity:claude/gpt': 'Antigravity · Claude/GPT',
}

export function Session() {
  const { projects, events, decisions, leases, checkpoints, doctorChecks } = useScoped()
  const checks = live ? (doctorChecks ?? []) : selfChecks
  const leaseByProject = new Map((leases ?? []).map((l) => [l.project, l]))
  return (
    <div className="split">
      <div className="stack">
        <Card size="small" title="最近一次自检">
          {checks.length ? (
            <ul className="rows">{checks.map((c) => (
              <li key={c.name}><div className="between"><span>{c.name}</span><Mark tone={mark[c.state][1]}>{mark[c.state][0]}</Mark></div><div className="muted">{c.detail}</div></li>
            ))}</ul>
          ) : <div className="empty">暂无自检数据</div>}
        </Card>
        <Card size="small" title="主会话检查点（跨会话交接记忆）">
          {checkpoints.length ? (
            <ul className="rows">{checkpoints.slice(0, 8).map((c) => (
              <li key={c.id}>
                <div className="between">
                  <strong><span className="mono">{c.id}</span> · {c.doing}</strong>
                  <span className="muted">{c.actor} · {day(c.createdAt)} {clock(c.createdAt).slice(0, 5)}</span>
                </div>
                {c.goal && <div className="muted">批次目标：{c.goal}</div>}
                {c.agreements.length > 0 && <div className="muted">已达成约束：{c.agreements.join('；')}</div>}
                {c.nextAction && <div>下一棒：{c.nextAction}</div>}
                {c.notes && <div className="muted">备注：{c.notes}</div>}
              </li>
            ))}</ul>
          ) : <div className="empty">还没有主会话检查点</div>}
        </Card>
        <Card size="small" title="管理日志"><Feed events={events.filter((e) => e.category === '管理')} /></Card>
      </div>
      <aside className="stack">
        <Card size="small" title="主控租约">
          <ul className="rows">{projects.map((p) => {
            const l = leaseByProject.get(p.id)
            return (
              <li key={p.id}>
                <div className="between">
                  <strong>{p.name}</strong>
                </div>
                <div className="muted">{p.controller ?? '空闲（无活跃租约）'}</div>
                {l && <div className="muted">到期 {clock(l.expiresAt)} · 最近活跃 {clock(l.lastSeenAt)}</div>}
                {p.doing && <div>正在：{p.doing}</div>}
              </li>
            )
          })}</ul>
        </Card>
        <Card size="small" title="决策记录">{decisions.length ? <ul className="rows">
          {decisions.map((d) => <li key={d.id}>
            {d.task && <Link to="/task/$id" params={{ id: d.task }}>{d.task}</Link>}
            <div>{d.question}</div>
            <div className="muted">{d.why}</div>
            <div>{d.answer ?? '由主会话处理'}</div>
          </li>)}
        </ul> : <div className="empty">还没有记录</div>}</Card>
      </aside>
    </div>
  )
}

type Row = Dispatch & { task: Task }
export function Workers() {
  const { tasks, poolPolicies, models } = useScoped()
  const [showAllModels, setShowAllModels] = useState(false)
  const rows: Row[] = tasks.flatMap((task) => task.dispatches.map((d) => ({ ...d, task })))
  const order = { lost: 0, running: 1, finished: 2 }
  const srcLabel = { pin: '钉选', catalog: '自动', fallback: '兜底' } as const
  return (
    <div className="stack">
      {poolPolicies && poolPolicies.length > 0 && (
        <Card size="small" title="模型额度池治理（默认四池全开 · 下限 5%）">
          <Table<PoolPolicy> rowKey="pool" size="small" pagination={false} scroll={{ x: 760 }} dataSource={poolPolicies} columns={[
            { title: '额度池', dataIndex: 'pool', width: 200, render: (v: string) => POOL_NAME[v] ?? v },
            { title: '状态', width: 100, render: (_, p) => <Mark tone={p.paused ? 'warn' : p.available ? 'ok' : 'bad'}>{p.paused ? '已暂停' : p.available ? '可用' : '受限'}</Mark> },
            { title: '剩余下限', width: 90, align: 'right', render: (_, p) => `${p.minRemainingPct}%` },
            { title: '当前剩余', width: 90, align: 'right', render: (_, p) => (p.minRemaining != null ? `${p.minRemaining}%` : '—') },
            { title: '窗口策略', width: 100, render: (_, p) => (p.windowPolicy === 'weekly_only' ? '仅看本周' : '全部窗口') },
            { title: '说明', render: (_, p) => <span className="muted">{p.reason ?? '正常可派工'}</span> },
          ]} />
        </Card>
      )}
      {models && (
        <Card
          size="small"
          title={`模型库（${models.count} 个可用${models.updatedAt ? ` · ${day(models.updatedAt)} ${clock(models.updatedAt).slice(0, 5)} 同步` : ''}）`}
          extra={(
            <span className="between">
              <Button size="small" onClick={() => setShowAllModels((v) => !v)}>{showAllModels ? '收起明细' : `查看全部（${models.count}）`}</Button>
            </span>
          )}
        >
          <Table<PoolEffectiveModels> rowKey="pool" size="small" pagination={false} scroll={{ x: 640 }} dataSource={models.effective} columns={[
            { title: '额度池', dataIndex: 'pool', width: 200, render: (v: string) => POOL_NAME[v] ?? v },
            { title: '主力模型（lead）', render: (_, r) => <span><span className="mono">{r.lead.model}</span> <span className="muted">({r.lead.effort} · {srcLabel[r.lead.source]})</span></span> },
            { title: '副力模型（sub）', render: (_, r) => <span><span className="mono">{r.sub.model}</span> <span className="muted">({r.sub.effort} · {srcLabel[r.sub.source]})</span></span> },
          ]} />
          {showAllModels && (
            <div style={{ marginTop: 12 }}>
              <Table<ModelEntry> rowKey={(r) => `${r.agent}:${r.model}`} size="small" pagination={false} scroll={{ x: 760 }} dataSource={models.items} columns={[
                { title: 'Agent', dataIndex: 'agent', width: 100 },
                { title: '额度池', dataIndex: 'pool', width: 160, render: (v: string) => POOL_NAME[v] ?? v },
                { title: '模型 ID', dataIndex: 'model', render: (v: string) => <span className="mono">{v}</span> },
                { title: '名称', dataIndex: 'label', width: 160 },
                { title: '属性', width: 110, render: (_, m) => <span className="marks">{m.disabled && <Mark tone="bad">已禁用</Mark>}{m.small && <Mark tone="neutral">轻量</Mark>}{!m.disabled && !m.small && <Mark tone="ok">可用</Mark>}</span> },
              ]} />
            </div>
          )}
          {models.error && <div className="muted" style={{ marginTop: 8 }}>最近一次同步失败：{models.error}</div>}
        </Card>
      )}
      <Card size="small" title="Worker">
        <Table<Row> rowKey="id" size="small" pagination={false} scroll={{ x: 1180 }} dataSource={rows.sort((a, b) => order[a.state] - order[b.state] || b.startedAt - a.startedAt)} locale={{ emptyText: '还没有派工' }} columns={[
          { title: '派工', dataIndex: 'id', width: 80, render: (v: string) => <span className="mono">{v}</span> },
          { title: '状态', width: 90, render: (_, d) => <Mark tone={({ lost: 'bad', running: 'accent', finished: 'neutral' } as const)[d.state]}>{{ lost: '需要核实', running: '执行中', finished: '已结束' }[d.state]}</Mark> },
          { title: '任务', render: (_, d) => <Link to="/task/$id" params={{ id: d.task.id }}>{d.task.id} {d.task.title}</Link> },
          { title: '工具 / 模型', width: 190, render: (_, d) => `${d.tool} · ${d.kind}${d.model && d.model !== '默认' && d.model !== '未提供' ? ` (${d.model})` : ''}` },
          { title: '当前动作', dataIndex: 'action' },
          { title: '最后动静', width: 100, render: (_, d) => <span className="mono">{clock(d.lastBeat)}</span> },
          { title: '耗时', width: 90, align: 'right', render: (_, d) => `${d.minutes} 分钟` },
          { title: '新输入', width: 90, align: 'right', render: (_, d) => (d.usage ? tokens(d.usage.input) : '—') },
          { title: '缓存', width: 90, align: 'right', render: (_, d) => (d.usage ? tokens(d.usage.cached) : '—') },
          { title: '输出', width: 90, align: 'right', render: (_, d) => (d.usage ? tokens(d.usage.output) : '—') },
          { title: '总用量', width: 110, align: 'right', render: (_, d) => (d.tokens === undefined ? <span className="muted" title={d.tokensMissing}>未知</span> : `${tokens(d.tokens)}${d.usage ? '' : '（自述）'}`) },
        ]} />
      </Card>
    </div>
  )
}

export function Logs() {
  const { events } = useScoped()
  const [q, setQ] = useState('')
  const [source, setSource] = useState<Source | 'all'>('all')
  const [category, setCategory] = useState<Category | 'all'>('all')
  const word = q.trim().toLowerCase()
  const shown = events.filter((e) => (source === 'all' || e.source === source) && (category === 'all' || e.category === category)
    && (!word || `${e.text} ${e.task ?? ''} ${e.actor}`.toLowerCase().includes(word)))
  return (
    <Card size="small" title={`日志（${shown.length}）`}>
      <div className="between" style={{ justifyContent: 'flex-start', marginBottom: 12 }}>
        <Input.Search aria-label="搜索日志" allowClear placeholder="搜索内容或任务编号" value={q} onChange={(e) => setQ(e.target.value)} style={{ width: 240 }} />
        <Select aria-label="按来源筛选" value={source} onChange={setSource} style={{ width: 120 }} options={[{ value: 'all', label: '全部来源' }, ...Object.entries(SOURCE).map(([value, s]) => ({ value: value as Source, label: s.label }))]} />
        <Select aria-label="按类型筛选" value={category} onChange={setCategory} style={{ width: 120 }} options={[{ value: 'all', label: '全部类型' }, ...(['管理', '任务', 'Worker', '系统'] as const).map((value) => ({ value, label: value }))]} />
      </div>
      <Feed events={shown} />
    </Card>
  )
}

function CoordinatorUsage({ scorecard }: { scorecard: Scorecard }) {
  const c = scorecard.coordinator
  const known = c?.calls != null
  const format = (value: number | null) => value == null ? '未知' : value.toLocaleString('zh-CN')
  const share = c?.netShare == null ? '未知' : c.netShare.toLocaleString('zh-CN', { style: 'percent', maximumFractionDigits: 2 })
  return (
    <Card size="small" title="主会话用量" style={{ overflowWrap: 'anywhere' }}>
      <section className="stack" aria-label="主会话用量" style={{ gap: 10 }}>
        <div className="meta">
          <span>{scorecard.project ?? '全部项目'} · {scorecard.sinceDays ? `近 ${scorecard.sinceDays} 天` : '全部时间'}</span>
          <span>净用量为新输入和输出之和，占比按主会话与 Worker 的已知净用量计算。</span>
        </div>
        {known && (
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 155px), 1fr))', gap: 12 }}>
            <Statistic title="净用量（Token）" value={format(c.netTokens)} />
            <Statistic title="占已知净用量" value={share} />
            <Statistic title="缓存读取（Token）" value={format(c.cachedTokens)} />
            <Statistic title="调用次数" value={format(c.calls)} />
            <Statistic title="平均每次上下文（Token）" value={format(c.avgContext)} />
          </div>
        )}
        {known && c.netShare == null && <span>已知净用量合计为零，占比未知。</span>}
        {(!known || c.unknownSessions > 0 || c.reason) && (
          <div>
            <Mark tone="warn">{c?.unknownSessions ? `${c.unknownSessions} 个会话用量未知` : '用量未知'}</Mark>{' '}
            {c?.reason || '后台未提供主会话用量记录'}
          </div>
        )}
      </section>
    </Card>
  )
}

export function Review() {
  const { tasks, scorecard } = useScoped()
  const closed = tasks.filter((t) => t.status === 'done' || t.status === 'archived')
  const trusted = closed.filter((t) => !missingForClose(t).length).length
  const builds = tasks.flatMap((t) => t.dispatches.filter((d) => d.kind === '实现' && d.outcome))
  const first = builds.filter((d) => d.outcome === '通过').length
  const rate = (a: number, b: number) => (b ? `${Math.round((a / b) * 100)}%` : '—')
  const pct = (v: number | null | undefined) => (v == null ? '—' : `${(v * 100).toFixed(1)}%`)
  const ns = scorecard?.northStar
  return (
    <div className="stack">
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))', gap: 16 }}>
        <Card size="small">
          <Statistic title="可信完成率" value={ns ? pct(ns.trustedCompletionRate) : rate(trusted, closed.length)} />
          <span className="muted">{ns ? `${ns.trustedClosedTasks}/${ns.closedTasks}` : `${trusted}/${closed.length}`} 个已关闭任务证据齐全</span>
        </Card>
        <Card size="small">
          <Statistic title="首次通过率" value={rate(first, builds.length)} />
          <span className="muted">{first}/{builds.length} 次已评实现</span>
        </Card>
        {ns && (
          <Card size="small">
            <Statistic title="派工结果登记率" value={pct(ns.dispatchOutcomeRate)} />
            <span className="muted">{ns.outcomeRecorded}/{ns.finishedDispatches} 次已结束派工</span>
          </Card>
        )}
        {ns && (
          <Card size="small">
            <Statistic title="用量覆盖率" value={pct(ns.usageCoverageRate)} />
            <span className="muted">{ns.usageCovered}/{ns.finishedDispatches} 次实测/已登记</span>
          </Card>
        )}
      </div>
      {scorecard && <CoordinatorUsage scorecard={scorecard} />}
      {scorecard && (
        <Card size="small" title="模型绩效与净 Token 成本矩阵（ap scorecard）">
          <Table<ScorecardRow> rowKey={(r) => `${r.model}-${r.pool}-${r.kind}-${r.risk}`} size="small" pagination={false} scroll={{ x: 960 }} dataSource={scorecard.rows} locale={{ emptyText: '还没有派工绩效数据' }} columns={[
            { title: '模型', dataIndex: 'model', width: 150, render: (v: string) => <span className="mono">{v}</span> },
            { title: '额度池', dataIndex: 'pool', width: 150, render: (v: string) => POOL_NAME[v] ?? v },
            { title: '类型', dataIndex: 'kind', width: 70 },
            { title: '风险', dataIndex: 'risk', width: 80, render: (v: ScorecardRow['risk']) => <Mark tone={RISK[v].tone}>{RISK[v].label}</Mark> },
            { title: '派工数', dataIndex: 'attempts', width: 70, align: 'right' },
            { title: '首交通过', width: 110, align: 'right', render: (_, r) => (r.firstEvaluated ? `${r.firstPass}/${r.firstEvaluated} (${pct(r.firstPassRate)})` : '—') },
            { title: '返修/未交', width: 90, align: 'right', render: (_, r) => `${r.reworkCount}/${r.incompleteCount}` },
            { title: 'P50 / P95', width: 110, align: 'right', render: (_, r) => (r.durationP50s != null ? `${r.durationP50s}s / ${r.durationP95s}s` : '—') },
            { title: '净 Token/交付', width: 120, align: 'right', render: (_, r) => (r.netTokensPerDelivery != null ? tokens(r.netTokensPerDelivery) : '—') },
            { title: '总 Token/交付', width: 120, align: 'right', render: (_, r) => (r.totalTokensPerDelivery != null ? tokens(r.totalTokensPerDelivery) : '—') },
          ]} />
        </Card>
      )}
      <Card size="small" title="已完成与归档">
        <Table<Task> rowKey="id" size="small" pagination={false} scroll={{ x: 520 }} dataSource={closed} locale={{ emptyText: '还没有完成的任务' }} columns={[
          { title: '任务', render: (_, t) => <Link to="/task/$id" params={{ id: t.id }}>{t.id} {t.title}</Link> },
          { title: '状态', width: 100, render: (_, t) => <StatusTag value={t.status} /> },
          { title: '剩余风险', dataIndex: 'remainingRisk' },
        ]} />
      </Card>
    </div>
  )
}
