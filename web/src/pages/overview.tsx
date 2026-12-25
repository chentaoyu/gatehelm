import { PlusOutlined } from '@ant-design/icons'
import { Link, useNavigate } from '@tanstack/react-router'
import { Button, Card, Form, Input, Modal, Progress, Radio } from 'antd'
import { useState } from 'react'
import { HEALTH, QUOTA_LIMIT, clock, day, isClosed, liveIn, milestoneState, tokens, type Project } from '../model'
import { InboxList, Mark, Activity, TrustModal, useAct, useInboxCount } from '../parts'
import { store, useScoped } from '../store'

/** 在桌面 App 里才有，用来打开系统的选择文件夹窗口 */
const desktop = (window as { __TAURI__?: { core: { invoke: (cmd: string, args: unknown) => Promise<unknown> } } }).__TAURI__
const pickFolder = () => desktop!.core.invoke('plugin:dialog|open', { options: { directory: true, multiple: false } }) as Promise<string | null>

const POOL: Record<string, string> = { claude: 'Claude', codex: 'Codex', 'antigravity:gemini': 'Antigravity · Gemini', 'antigravity:claude/gpt': 'Antigravity · Claude 和 GPT' }

function ProjectCard({ p, onTrust }: { p: Project; onTrust: () => void }) {
  const { tasks: all, milestones, environments, releases, connected } = useScoped()
  const go = useNavigate()
  const act = useAct()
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
  return (
    <Card size="small" title={p.name} extra={<span className="marks"><Mark tone="neutral">{p.mode}</Mark>{p.paused && <Mark tone="warn">已暂停派工</Mark>}{!p.trusted && <Mark tone="warn">未确认信任</Mark>}</span>}>
      <div className="stack" style={{ gap: 12 }}>
        <div className="meta"><span className="mono">{p.path}</span><span>分支 {p.branch}</span></div>
        {!p.trusted ? (
          <div className="between"><span className="muted">已完成只读扫描。确认信任和测试命令后才能派工。</span><Button size="small" disabled={!connected} onClick={onTrust}>确认信任</Button></div>
        ) : <>
          {current ? (
            <div>
              <div className="between">
                <strong>当前里程碑：{current.m.name}</strong>
                <span className="marks">
                  <Mark tone={HEALTH[current.s.health]}>{current.s.health}</Mark>
                  {current.m.deploy && <Mark tone={current.m.deploy.state === '已上线' ? 'ok' : current.m.deploy.state === '部分上线' ? 'accent' : 'neutral'}>{current.m.deploy.state}</Mark>}
                </span>
              </div>
              <Progress size="small" percent={Math.round((current.s.closed / Math.max(1, current.s.tasks.length)) * 100)} format={() => `${current.s.closed}/${current.s.tasks.length}`} />
              <div className="meta"><span>里程碑 {reached}/{road.length} 已达成</span>{current.s.blocked.map((t) => <span key={t.id}>阻塞：<Link to="/task/$id" params={{ id: t.id }}>{t.id} {t.title}</Link></span>)}</div>
            </div>
          ) : <span className="muted">{road.length ? '所有里程碑都已达成' : '还没有里程碑'}</span>}
          <div>{p.controller ? <><span className="muted">{p.controller} 正在：</span>{p.doing ?? '没有上报'}</> : <span className="muted">没有主会话</span>}</div>
          <div><span className="muted">线上：</span>{prod ? <>{prod.version || '平台还没有部署过'} · {prod.health}{waiting > 0 && <> · <Link to="/releases">{waiting} 个已完成任务还没上线</Link></>}</> : '还没有配置部署环境'}</div>
          <div className="between">
            <span className="muted">执行中 {n('running')} · 待审查 {n('review')} · 待验收 {n('accept')} · 今天完成 {doneToday} · 用量 {tokens(known.reduce((a, d) => a + d.tokens!, 0))}{known.length < used.length && `（${used.length - known.length} 次派工未统计）`}</span>
            <span className="between">
              <Button size="small" disabled={!connected} onClick={() => act(() => store.togglePause(p.id))}>{p.paused ? '恢复派工' : '暂停派工'}</Button>
              <Button size="small" onClick={() => { store.selectProject(p.id); void go({ to: '/flow' }) }}>查看工作流</Button>
            </span>
          </div>
        </>}
      </div>
    </Card>
  )
}

export function Overview() {
  const { projects, connected, quota, poolPolicies } = useScoped()
  const policyByPool = new Map((poolPolicies ?? []).map((p) => [p.pool, p]))
  const count = useInboxCount()
  const act = useAct()
  const [trusting, setTrusting] = useState<string>()
  const [importing, setImporting] = useState(false)
  const [form] = Form.useForm<{ kind: string; name: string; path: string }>()
  return (
    <div className="split">
      <div className="stack">
        <div className="between"><h1 className="h1">项目（{projects.length}）</h1><Button icon={<PlusOutlined />} disabled={!connected} onClick={() => setImporting(true)}>导入项目</Button></div>
        {projects.map((p) => <ProjectCard key={p.id} p={p} onTrust={() => setTrusting(p.id)} />)}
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
        <Card size="small" title={`等你处理（${count}）`}><InboxList /></Card>
        <Activity />
      </aside>
      <TrustModal id={trusting} onClose={() => setTrusting(undefined)} />
      <Modal title="导入项目" open={importing} okText="导入" cancelText="取消" onCancel={() => setImporting(false)} onOk={() => form.submit()} destroyOnHidden>
        <Form form={form} layout="vertical" preserve={false} initialValues={{ kind: 'local' }} onFinish={(v) => act(async () => { await store.importProject(v.name, v.path); setImporting(false) }, '已导入，请确认信任')}>
          <Form.Item name="kind" label="来源"><Radio.Group options={[{ value: 'local', label: '本地目录' }, { value: 'git', label: 'Git 地址' }]} /></Form.Item>
          <Form.Item name="name" label="名称" rules={[{ required: true, whitespace: true, message: '请填写名称' }]}><Input maxLength={40} /></Form.Item>
          <Form.Item noStyle shouldUpdate={(a, b) => a.kind !== b.kind}>{({ getFieldValue }) => (
            <Form.Item name="path" label={getFieldValue('kind') === 'git' ? 'Git 地址' : '目录'} rules={[{ required: true, whitespace: true, message: '请填写位置' }]} extra="导入时只读取，不运行项目里的任何脚本。">
              <Input placeholder={getFieldValue('kind') === 'git' ? 'https://github.com/owner/repo.git' : '/Users/you/project/name'}
                suffix={desktop && getFieldValue('kind') === 'local' ? <Button type="link" size="small" onClick={() => act(async () => { const path = await pickFolder(); if (path) form.setFieldsValue({ path, name: form.getFieldValue('name') || path.split('/').pop() }) })}>选择文件夹</Button> : undefined} />
            </Form.Item>)}
          </Form.Item>
        </Form>
      </Modal>
    </div>
  )
}
