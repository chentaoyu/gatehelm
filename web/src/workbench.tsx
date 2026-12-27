import { CheckCircleFilled, ClockCircleOutlined, CloseCircleFilled, CloseOutlined, ExpandOutlined, SearchOutlined } from '@ant-design/icons'
import { Link, useNavigate, useSearch } from '@tanstack/react-router'
import { Alert, Button, Checkbox, Descriptions, Drawer, Input, Modal, Select, Tabs } from 'antd'
import { useEffect, useMemo, useRef, useState } from 'react'
import { RISK, STATUS, deployLabel, isClosed, liveIn, missingForClose, missingForDispatch, tokens, topicStatuses, releaseLabel, usageText } from './model'
import { checkUpdate, openSite } from './pages/setup'
import { Feed, Mark, RiskTag, StatusTag, TaskOwner } from './parts'
import { useScoped, useStore } from './store'

const icon = {
  pass: <CheckCircleFilled style={{ color: 'var(--ok)' }} />,
  fail: <CloseCircleFilled style={{ color: 'var(--bad)' }} />,
  pending: <ClockCircleOutlined className="muted" />,
}
const word = { pass: '通过', fail: '未通过', pending: '待验证' }

/** 保上下文任务检视面板正文：可嵌入 /topics 右侧分屏，也可挂在 /flow 抽屉里 */
export function TaskInspectorBody({ taskId, onClose }: { taskId: string; onClose?: () => void }) {
  const { tasks, events, projects, milestones, releases, environments } = useStore()
  const task = tasks.find((t) => t.id === taskId)
  if (!task) return <div className="empty">未找到任务 {taskId}</div>

  const missing = missingForClose(task)
  const milestone = milestones.find((m) => m.id === task.milestone)
  const deployed = liveIn(task, releases, environments)
  const project = projects.find((p) => p.id === task.project)
  const blockers = task.status === 'ready' ? missingForDispatch(task, tasks, project) : []
  const taskEvents = events.filter((e) => e.task === task.id)

  return (
    <div className="wb-insp-inner">
      <div className="between" style={{ alignItems: 'flex-start', flexWrap: 'nowrap' }}>
        <div className="stack" style={{ gap: 4 }}>
          <div className="meta">
            <span className="mono">{task.id}</span>
            <StatusTag value={task.status} />
            <RiskTag value={task.risk} />
            {milestone && <Mark tone="accent">{milestone.id}</Mark>}
          </div>
          <div className="wb-insp-title">{task.title}</div>
        </div>
        <span className="marks">
          <Link to="/task/$id" params={{ id: task.id }} className="wb-icon-link" aria-label="全屏打开任务" title="全屏打开">
            <ExpandOutlined />
          </Link>
          {onClose && <Button size="small" type="text" icon={<CloseOutlined />} aria-label="关闭检视面板" onClick={onClose} />}
        </span>
      </div>

      <div className="between" style={{ justifyContent: 'flex-start' }}>
        <TaskOwner task={task} />
        <Link to="/task/$id" params={{ id: task.id }} className="muted" style={{ fontSize: 12 }}>查看完整详情 →</Link>
      </div>

      {task.blockedReason && <Alert type="error" showIcon title="任务阻塞" description={task.blockedReason} />}
      {blockers.length > 0 && <Alert type="info" showIcon title="还不能派工" description={<ul className="missing">{blockers.map((m) => <li key={m}>{m}</li>)}</ul>} />}
      {task.status === 'accept' && (missing.length
        ? <Alert type="warning" showIcon title={`还缺 ${missing.length} 项，暂时不能关闭`} description={<ul className="missing">{missing.map((m) => <li key={m}>{m}</li>)}</ul>} />
        : <Alert type="success" showIcon title="验收证据齐全" />)}

      <Tabs
        size="small"
        items={[
          {
            key: 'gate',
            label: `证据与门禁 (${task.criteria.filter((c) => c.state === 'pass').length}/${task.criteria.length})`,
            children: (
              <div className="stack" style={{ gap: 12 }}>
                <Descriptions column={1} size="small" items={[
                  { key: 'g', label: '目标', children: task.goal || '—' },
                  { key: 'n', label: '不做', children: task.nonGoals || '—' },
                  { key: 's', label: '范围', children: task.scope.length ? <span className="mono">{task.scope.join('、')}</span> : '未确定' },
                  ...(task.dependsOn?.length ? [{ key: 'p', label: '依赖', children: <span className="mono">{task.dependsOn.map((id) => task.cancelledDependencies?.includes(id) ? id + '（依赖已取消）' : id).join('、')}</span> }] : []),
                  { key: 'd', label: '交付', children: task.delivery ? <span><span className="mono">{task.delivery.commit}</span> · {task.delivery.files} 文件 · {task.delivery.merged ? '已合入' : '未合入'}</span> : '尚未交付' },
                  { key: 'l', label: '上线', children: deployed ? <Link to="/releases"><span className="mono">{deployed.version}</span>（{deployed.id}）</Link> : '未上线' },
                  { key: 'r', label: '剩余风险', children: task.remainingRisk ?? '未填写' },
                ]} />
                <div>
                  <div className="wb-subhead">验收标准</div>
                  {task.criteria.length ? (
                    <ul className="rows">{task.criteria.map((c) => (
                      <li key={c.text}>
                        <div className="between">
                          <span>{icon[c.state]} {c.text}</span>
                          <span className="muted">{word[c.state]}{c.evidence ? ` · ${c.evidence}` : ''}</span>
                        </div>
                      </li>
                    ))}</ul>
                  ) : <div className="empty">暂无验收标准</div>}
                </div>
                {task.findings.length > 0 && (
                  <div className="stack" style={{ gap: 8 }}>
                    <div className="wb-subhead">审查问题</div>
                    {task.findings.map((f) => <Alert key={f.text} type={f.blocking && !f.resolution ? 'error' : 'info'} title={f.text} description={f.resolution ?? '未处理'} />)}
                  </div>
                )}
              </div>
            ),
          },
          {
            key: 'dispatches',
            label: `派工 (${task.dispatches.length})`,
            children: task.dispatches.length ? (
              <ul className="rows">{task.dispatches.map((d) => (
                <li key={d.id}>
                  <div className="between">
                    <span><span className="mono">{d.id}</span> {d.kind} · {d.tool} · {d.model}</span>
                    {d.outcome
                      ? <Mark tone={d.outcome === '需返修' ? 'warn' : 'neutral'}>{d.outcome}</Mark>
                      : <Mark tone={d.state === 'lost' ? 'bad' : 'accent'}>{d.state === 'lost' ? '需核实' : d.state === 'running' ? '执行中' : '未登记'}</Mark>}
                  </div>
                  <div className="meta">
                    <span>{d.action}</span>
                    <span>{d.minutes} 分钟</span>
                    <span>{usageText(d)}</span>
                  </div>
                </li>
              ))}</ul>
            ) : <div className="empty">还没有派工</div>,
          },
          {
            key: 'events',
            label: `动态 (${taskEvents.length})`,
            children: <Feed events={taskEvents} limit={25} />,
          },
        ]}
      />
      {task.dispatches.some((d) => d.tokens !== undefined) && (
        <div className="muted" style={{ fontSize: 12 }}>
          任务累计用量：{tokens(task.dispatches.reduce((a, d) => a + (d.tokens ?? 0), 0))}
        </div>
      )}
    </div>
  )
}

export function TaskInspectorDrawer({ taskId, onClose }: { taskId?: string; onClose: () => void }) {
  return (
    <Drawer title="任务检视" open={Boolean(taskId)} onClose={onClose} size={460} destroyOnHidden>
      {taskId && <TaskInspectorBody taskId={taskId} />}
    </Drawer>
  )
}

interface CmdItem { id: string; group: string; title: string; subtitle?: string; run: () => void }
const MAX_HITS = 30

/** 全局命令面板（Cmd+K / Ctrl+K）：快速搜索 Topic、任务、发布、页面与常用动作 */
export function CommandPalette({ open, onClose, onToggleDark, onOpenInbox }: {
  open: boolean; onClose: () => void; onToggleDark: () => void; onOpenInbox: () => void
}) {
  const { milestones, tasks, releases } = useScoped()
  const go = useNavigate()
  const [query, setQuery] = useState('')
  const [idx, setIdx] = useState(0)
  const inputRef = useRef<{ focus: () => void }>(null)
  const listRef = useRef<HTMLUListElement>(null)

  useEffect(() => {
    if (open) {
      setQuery('')
      setIdx(0)
      setTimeout(() => inputRef.current?.focus(), 30)
    }
  }, [open])

  const items = useMemo<CmdItem[]>(() => {
    const navs: CmdItem[] = [
      { id: 'nav-home', group: '工作区', title: '指挥台（总览）', subtitle: '/', run: () => void go({ to: '/' }) },
      { id: 'nav-topics', group: '工作区', title: '需求主题（Topics）', subtitle: '/topics', run: () => void go({ to: '/topics' }) },
      { id: 'nav-flow', group: '工作区', title: '任务看板（工作流）', subtitle: '/flow', run: () => void go({ to: '/flow' }) },
      { id: 'nav-releases', group: '工作区', title: '部署与发布版本', subtitle: '/releases', run: () => void go({ to: '/releases' }) },
      { id: 'nav-runs', group: '工作区', title: '验证流水线', subtitle: '/runs', run: () => void go({ to: '/runs' }) },
      { id: 'nav-workers', group: '治理', title: 'Worker、额度池与模型库', subtitle: '/workers', run: () => void go({ to: '/workers' }) },
      { id: 'nav-session', group: '治理', title: '主会话自检与交接检查点', subtitle: '/session', run: () => void go({ to: '/session' }) },
      { id: 'nav-review', group: '治理', title: '效能计分板与归档', subtitle: '/review', run: () => void go({ to: '/review' }) },
      { id: 'nav-logs', group: '治理', title: '全局审计日志', subtitle: '/logs', run: () => void go({ to: '/logs' }) },
      { id: 'nav-setup', group: '治理', title: '接入与环境', subtitle: '/setup', run: () => void go({ to: '/setup' }) },
      { id: 'act-inbox', group: '快捷动作', title: '最近进展与需要关注', run: () => onOpenInbox() },
      { id: 'act-theme', group: '快捷动作', title: '切换浅色 / 深色主题', run: () => onToggleDark() },
      { id: 'act-site', group: '快捷动作', title: '访问官网', subtitle: 'Gatehelm', run: openSite },
      { id: 'act-update', group: '快捷动作', title: '检查更新', subtitle: '版本与更新', run: () => void checkUpdate(true) },
    ]
    const topicItems: CmdItem[] = milestones.map((m) => ({
      id: `tp-${m.id}`, group: '需求主题', title: `${m.id} ${m.name}`,
      subtitle: `${m.deploy ? deployLabel(m.deploy) : '里程碑'} · ${m.goal.slice(0, 40)}`,
      run: () => void go({ to: '/topics', search: { id: m.id, history: m.status === 'archived' || undefined } }),
    }))
    const taskItems: CmdItem[] = tasks.map((t) => ({
      id: `tk-${t.id}`, group: '任务', title: `${t.id} ${t.title}`,
      subtitle: `${STATUS[t.status].label}${t.milestone ? ` · ${t.milestone}` : ''}${isClosed(t) ? ' · 已关闭' : ''}`,
      run: () => void go({ to: '/task/$id', params: { id: t.id } }),
    }))
    const relItems: CmdItem[] = releases.slice(0, 20).map((r) => ({
      id: `rel-${r.id}`, group: '发布版本', title: `${r.id} ${r.version}`,
      subtitle: `${releaseLabel(r.status)} · ${r.env}`,
      run: () => void go({ to: '/release/$id', params: { id: r.id } }),
    }))
    const all = [...topicItems, ...taskItems, ...relItems, ...navs]
    const q = query.trim().toLowerCase()
    if (!q) return [...topicItems.slice(0, 4), ...taskItems.slice(0, 5), ...navs.slice(0, 6)]
    return all.filter((x) => `${x.title} ${x.subtitle ?? ''} ${x.group}`.toLowerCase().includes(q)).slice(0, MAX_HITS)
  }, [milestones, tasks, releases, query, go, onOpenInbox, onToggleDark])

  const pick = (item: CmdItem) => {
    onClose()
    item.run()
  }
  const move = (to: number) => {
    const next = Math.max(0, Math.min(items.length - 1, to))
    setIdx(next)
    listRef.current?.children[next]?.scrollIntoView({ block: 'nearest' })
  }

  return (
    <Modal open={open} onCancel={onClose} footer={null} closable={false} width={560} styles={{ body: { padding: 12 } }} destroyOnHidden>
      <div className="stack" style={{ gap: 10 }}>
        <Input
          ref={inputRef as never}
          prefix={<SearchOutlined />}
          placeholder="搜索需求主题（XY-T1）、任务（XY-1）、发布版本或快捷动作…"
          aria-label="全局命令搜索"
          value={query}
          onChange={(e) => { setQuery(e.target.value); setIdx(0) }}
          onKeyDown={(e) => {
            // 输入法组词中的回车和方向键归输入法（Safari 在 compositionend 之后仍给 229）
            if (e.nativeEvent.isComposing || e.keyCode === 229) return
            if (e.key === 'ArrowDown') { e.preventDefault(); move(idx + 1) }
            else if (e.key === 'ArrowUp') { e.preventDefault(); move(idx - 1) }
            else if (e.key === 'Enter' && items[idx]) { e.preventDefault(); pick(items[idx]) }
          }}
        />
        {items.length ? (
          <ul className="wb-cmd-list" ref={listRef}>
            {items.map((item, i) => (
              <li key={item.id}>
                <button type="button" className={i === idx ? 'on' : ''} onMouseEnter={() => setIdx(i)} onClick={() => pick(item)}>
                  <span><strong>{item.title}</strong>{item.subtitle && <span className="muted"> · {item.subtitle}</span>}</span>
                  <Mark tone="neutral">{item.group}</Mark>
                </button>
              </li>
            ))}
          </ul>
        ) : <div className="empty">没有匹配的主题、任务或命令</div>}
      </div>
    </Modal>
  )
}

type Filters = { keyword?: string; topic?: string; risk?: string; status?: string; history?: boolean; id?: string; project?: string }
export function useFilters() {
  const search = useSearch({ strict: false }) as Filters
  const history = search.history === true || search.status === 'cancelled' || search.status === 'archived'
  const keyword = String(search.keyword ?? '').trim().toLowerCase()
  return { ...search, history, matches: (...fields: (string | undefined)[]) =>
    !keyword || fields.some((field) => field?.toLowerCase().includes(keyword)) }
}

export function ListFilters({ topics = false }: { topics?: boolean }) {
  const navigate = useNavigate()
  const search = useSearch({ strict: false }) as Filters
  const { history } = useFilters()
  const { milestones } = useScoped()
  const options = milestones.filter((m) => history || m.status !== 'archived')
  const set = (patch: Filters) => void navigate({
    to: topics ? '/topics' : '/flow', replace: true, resetScroll: false, search: { ...search, ...patch },
  })
  const statuses = topics ? topicStatuses : Object.fromEntries(Object.entries(STATUS).map(([k, v]) => [k, v.label]))
  return <div className="between" style={{ justifyContent: 'start', flex: '1 1 420px' }}>
    <Input aria-label="关键字" allowClear placeholder={topics ? '编号、主题名称或目标' : '编号、标题或目标'}
      style={{ flex: '1 1 170px', maxWidth: 300 }} value={String(search.keyword ?? '')}
      onChange={(e) => set({ keyword: e.target.value || undefined })} />
    {!topics && <Select aria-label="按里程碑筛选" value={search.topic ?? ''} onChange={(topic) => set({ topic: topic || undefined })}
      style={{ flex: '1 1 170px', maxWidth: 260 }} showSearch={{ optionFilterProp: 'label' }}
      options={[{ value: '', label: '全部主题 / 里程碑' }, ...options.map((m) => ({ value: m.id, label: `${m.id} ${m.name}` }))]} />}
    <Select aria-label="按状态筛选" value={search.status ?? ''} onChange={(status) => set({ status: status || undefined })}
      style={{ width: 112 }} options={[{ value: '', label: '全部状态' }, ...Object.entries(statuses).map(([value, label]) => ({ value, label }))]} />
    <Select aria-label="按风险筛选" value={search.risk ?? ''} onChange={(risk) => set({ risk: risk || undefined })}
      style={{ width: 112 }} options={[{ value: '', label: '全部风险' }, ...Object.entries(RISK).map(([value, r]) => ({ value, label: r.label }))]} />
    <Checkbox checked={history} onChange={(e) => set(e.target.checked ? { history: true } : {
      history: undefined, status: ['cancelled', 'archived'].includes(search.status ?? '') ? undefined : search.status,
      topic: milestones.find((m) => m.id === search.topic)?.status === 'archived' ? undefined : search.topic,
    })}>{topics ? '显示已归档' : '显示已取消和已归档'}</Checkbox>
    {(history || search.keyword || search.topic || search.status || search.risk) &&
      <Button type="link" onClick={() => set({ keyword: undefined, topic: undefined, history: undefined, status: undefined, risk: undefined })}>清除筛选</Button>}
  </div>
}
