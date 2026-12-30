import {
  ApiOutlined,
  AppstoreOutlined,
  ArrowUpOutlined,
  AuditOutlined,
  BarsOutlined,
  CloudUploadOutlined,
  DashboardOutlined,
  DeploymentUnitOutlined,
  FileTextOutlined,
  MenuFoldOutlined,
  MenuOutlined,
  MenuUnfoldOutlined,
  ReloadOutlined,
  RobotOutlined,
  SearchOutlined,
  ThunderboltOutlined,
} from '@ant-design/icons'
import { Link, Outlet, RouterProvider, createHashHistory, createRootRoute, createRoute, createRouter, useLocation, useNavigate, useSearch } from '@tanstack/react-router'
import { Alert, App as AntApp, Badge, Button, ConfigProvider, Drawer, Modal, Select } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { isClosed } from './model'
import { Flow } from './pages/flow'
import { Logs, Review, Session, Workers } from './pages/more'
import { Overview } from './pages/overview'
import { Releases } from './pages/releases'
import { RunPage, Runs } from './pages/runs'
import { ReleasePage, ServicePage } from './pages/services'
import { Setup, checkUpdate, closeUpdate, loadMeta, openUpdate, useAbout, vtag } from './pages/setup'
import { TaskPage } from './pages/task'
import { TopicsPage } from './pages/topics'
import { InboxList, Mark, Offline, useInboxCount } from './parts'
import { onStreamState, onUpdateEvent } from './live'
import { connect, live, store, useScoped, useStore } from './store'
import { buildTheme } from './theme'
import { whileVisible } from './visibility'
import { CommandPalette } from './workbench'
import './styles.css'

const WORKSPACE_NAV = [
  { to: '/', label: '总览', icon: <DashboardOutlined /> },
  { to: '/topics', label: '需求主题', icon: <DeploymentUnitOutlined /> },
  { to: '/flow', label: '工作流', icon: <AppstoreOutlined /> },
  { to: '/releases', label: '部署', icon: <CloudUploadOutlined /> },
  { to: '/runs', label: '流水线', icon: <ThunderboltOutlined /> },
] as const

const OPS_NAV = [
  { to: '/workers', label: 'Worker 与模型', icon: <RobotOutlined /> },
  { to: '/session', label: '主会话与交接', icon: <BarsOutlined /> },
  { to: '/review', label: '复盘与计分', icon: <AuditOutlined /> },
  { to: '/logs', label: '审计日志', icon: <FileTextOutlined /> },
  { to: '/setup', label: '接入与环境', icon: <ApiOutlined /> },
] as const

const PAGE_TITLES: Record<string, string> = {
  '/': '指挥台总览',
  '/topics': '需求主题（Topics）',
  '/flow': '任务工作流',
  '/releases': '交付与部署',
  '/runs': '验证流水线',
  '/workers': 'Worker、额度池与模型库',
  '/session': '主会话与交接检查点',
  '/review': '效能复盘与归档',
  '/logs': '审计日志',
  '/setup': '接入与环境',
}

function RailContent({ collapsed, path, onNav }: { collapsed: boolean; path: string; onNav?: () => void }) {
  const { milestones, tasks, leases, connected } = useScoped()
  const { version, website } = useAbout()
  const activeKey = path.startsWith('/task') ? '/flow' : path.startsWith('/runs') ? '/runs' : path.startsWith('/release') || path.startsWith('/service') ? '/releases' : path
  const activeTopics = milestones.filter((m) => m.status !== 'archived').slice(0, 6)

  const renderGroup = (title: string, items: readonly { to: string; label: string; icon: React.ReactNode }[]) => (
    <div className="wb-rail-group">
      {!collapsed && <div className="wb-rail-lbl">{title}</div>}
      {items.map((item) => (
        <Link key={item.to} to={item.to} onClick={onNav} className={`wb-rail-link${activeKey === item.to ? ' active' : ''}`} title={item.label}>
          <span className="wb-rail-ic">{item.icon}</span>
          {!collapsed && <span className="wb-rail-txt">{item.label}</span>}
          {!collapsed && item.to === '/topics' && milestones.length > 0 && <span className="wb-rail-cnt">{milestones.length}</span>}
        </Link>
      ))}
    </div>
  )

  return (
    <div className="wb-rail-inner">
      {renderGroup('工作区', WORKSPACE_NAV)}
      {!collapsed && activeTopics.length > 0 && (
        <div className="wb-rail-group">
          <div className="wb-rail-lbl">活跃需求主题</div>
          {activeTopics.map((m) => {
            const own = tasks.filter((t) => t.milestone === m.id && t.status !== 'cancelled')
            const done = own.filter(isClosed).length
            return (
              <Link key={m.id} to="/topics" search={{ id: m.id }} onClick={onNav} className="wb-rail-topic" title={`${m.id} ${m.name}`}>
                <span className="wb-rail-txt"><span className="mono">{m.id}</span> {m.name}</span>
                <span className="wb-rail-cnt">{done}/{own.length}</span>
              </Link>
            )
          })}
        </div>
      )}
      {renderGroup('算力与治理', OPS_NAV)}
      {!collapsed && (
        <div className="wb-rail-foot">
          <Badge status={connected ? 'success' : 'warning'} text={connected ? '服务实时连接' : '离线 · 等待重连'} />
          <div className="muted" style={{ fontSize: 11 }}>
            主控：{leases && leases.length > 0 ? `${leases[0].actor}` : '空闲可接班'}
          </div>
          <div className="gh-version">
            <span className="mono muted">Gatehelm {vtag(version)}</span>
            <a href={website} target="_blank" rel="noreferrer">官网</a>
            <button type="button" onClick={() => { onNav?.(); void checkUpdate(true) }}>检查更新</button>
          </div>
        </div>
      )}
    </div>
  )
}

/** 探测服务端首页：连不上时抛错；引用了当前页面没有的脚本或样式，说明已经发布了新版 */
async function hasNewBundle(signal?: AbortSignal) {
  const r = await fetch('/', { cache: 'no-store', signal }).catch(() => undefined)
  if (!r?.ok) throw new Error('服务暂时连不上，请稍后再试')
  const next = new DOMParser().parseFromString(await r.text(), 'text/html')
  if (!next.getElementById('root') || !next.querySelector('script[type="module"][src]')) throw new Error('看板页面尚未就绪')
  const assets = (doc: Document) => [...doc.querySelectorAll('script[type="module"][src], link[rel="stylesheet"][href]')]
    .map((el) => el.getAttribute('src') ?? el.getAttribute('href'))
  const current = new Set(assets(document))
  return assets(next).some((url) => !current.has(url))
}

/** 直接监听数据源，短暂断线即使没渲染到界面也能识别。 */
function watchBundleOnReconnect() {
  let connected = store.get().connected
  let controller: AbortController | undefined
  let retry: number | undefined
  const cancel = () => {
    controller?.abort()
    clearTimeout(retry)
  }
  const probe = async (signal: AbortSignal, remaining: number) => {
    try {
      if (!await hasNewBundle(AbortSignal.any([signal, AbortSignal.timeout(3000)]))) return
    } catch {
      // 数据接口可能比首页先恢复。只在本次连接内重试，失败时保留当前页面。
      if (!signal.aborted && remaining > 0) retry = window.setTimeout(() => void probe(signal, remaining - 1), 1000)
      return
    }
    if (signal.aborted) return
    unsubscribe()
    window.location.reload()
  }
  window.addEventListener('pagehide', cancel)
  const unsubscribe = store.subscribe(() => {
    const next = store.get().connected
    if (next === connected) return
    connected = next
    if (!connected) { cancel(); return }
    controller = new AbortController()
    void probe(controller.signal, 2)
  })
}

function RefreshButton({ connected }: { connected: boolean }) {
  const { message } = AntApp.useApp()
  const [refreshing, setRefreshing] = useState(false)
  const busy = useRef(false) // 重渲染之前的连点靠它挡住
  const onClick = async (e: React.MouseEvent) => {
    if (busy.current) return
    if (live && e.shiftKey) { window.location.reload(); return }
    busy.current = true
    setRefreshing(true)
    try {
      // 断线时也要先探测成功才重载，否则桌面端会停在打不开的错误页上
      if (live && (await hasNewBundle() || !connected)) { window.location.reload(); return }
      await store.refresh()
      message.success(live ? '已刷新最新状态' : '已刷新')
    } catch (err) {
      message.error(`刷新失败：${(err as Error).message}`)
    } finally {
      busy.current = false
      setRefreshing(false)
    }
  }
  return (
    <Button size="small" icon={<ReloadOutlined />} loading={refreshing} aria-label="刷新页面与数据" title="刷新最新状态（检测到新版本前端或按住 Shift 点击时整页重载）" onClick={onClick}>
      <span>刷新</span>
    </Button>
  )
}

interface UpdateProgress {
  status: 'running' | 'success' | 'failed' | 'manual' | 'waiting'
  message: string
  database?: string
  target?: string
  updatedAt: number
}

async function readUpdateStatus(signal: AbortSignal): Promise<UpdateProgress | null> {
  const r = await fetch('/api/update-status', { cache: 'no-store', signal })
  if (r.status === 404) return null
  if (!r.ok) throw new Error(`请求失败（HTTP ${r.status}）`)
  const body = await r.json().catch(() => undefined) as Partial<UpdateProgress> | undefined
  if (!body || typeof body.message !== 'string') return null
  return body as UpdateProgress
}

function UpdateProgressView({ open }: { open: boolean }) {
  const [progress, setProgress] = useState<UpdateProgress>()
  const [restarting, setRestarting] = useState(false)
  const last = useRef(0)
  useEffect(() => {
    if (!open || !live) return
    return whileVisible(() => {
      let stopped = false
      let controller: AbortController | undefined
      const refresh = async () => {
        controller?.abort()
        const ac = controller = new AbortController()
        try {
          const result = await readUpdateStatus(ac.signal)
          if (stopped || ac.signal.aborted) return
          if (!result) {
            setProgress(undefined)
            setRestarting(false)
            return
          }
          setProgress(result)
          setRestarting(false)
          if (result.status !== 'running' && last.current !== result.updatedAt) {
            void loadMeta()
            void checkUpdate()
            last.current = result.updatedAt
          }
        } catch {
          if (!stopped && !ac.signal.aborted) setRestarting(true)
        }
      }
      const unsubUpdate = onUpdateEvent(() => { if (!stopped) void refresh() })
      const unsubStream = onStreamState((connected) => {
        if (stopped) return
        if (!connected) setRestarting(true)
        else void refresh()
      })
      void refresh()
      return () => {
        stopped = true
        controller?.abort()
        unsubUpdate()
        unsubStream()
      }
    })
  }, [open])
  if (!progress) return null
  const { status, target, message, database } = progress
  const running = status === 'running'
  return <Alert showIcon type={running ? 'info' : status === 'success' ? 'success' : 'warning'}
    title={running ? (target ? `正在更新到 ${vtag(target)}` : '正在更新') : '上次更新结果'}
    description={<>{restarting && running ? '服务暂时断开，正在等待重启…' : message}{database && <div>{database}</div>}</>} />
}

function UpdateModal() {
  const { update, open, checking, failure, version, website, release, isSource } = useAbout()
  const problem = failure ?? (update?.error && `检查更新失败：${update.error}`)
  return (
    <Modal title="版本与更新" open={open} destroyOnHidden onCancel={closeUpdate} footer={
      <div className="between">
        <Button href={website} target="_blank" rel="noreferrer">访问官网</Button>
        {isSource
          ? <Button type="primary" onClick={closeUpdate}>知道了</Button>
          : <Button type="primary" href={release} target="_blank" rel="noreferrer">前往下载页</Button>}
      </div>
    }>
      <div className="stack">
        {!isSource && <UpdateProgressView open={open} />}
        {checking ? <div className="muted">正在检查更新…</div>
          : problem ? <Alert type="warning" showIcon title={problem} />
          : update?.hasUpdate ? <Alert type="info" showIcon title={`发现新版 ${update.latest ? vtag(update.latest) : ''}`} description={`当前版本 ${vtag(version)}${isSource ? '' : '。App 空闲时自动更新并重启。'}`} />
          : <Alert type="success" showIcon title={`当前已是最新版本 ${vtag(version)}`} />}
        {!checking && update?.notes && <pre className="log" tabIndex={0} aria-label="更新日志">{update.notes}</pre>}
      </div>
    </Modal>
  )
}

function Shell({ dark, toggle }: { dark: boolean; toggle: () => void }) {
  const { project, projects, connected, tasks, poolPolicies } = useStore()
  const path = useLocation().pathname
  const search = useSearch({ strict: false }) as { project?: string }
  const navigate = useNavigate()
  const listing = path === '/topics' || path === '/flow'
  const pickProject = (id: string) => {
    if (listing) void navigate({ to: path, replace: true, search: { ...search, project: id, topic: undefined, id: undefined } })
    else store.selectProject(id)
  }
  useLayoutEffect(() => {
    if (!listing) return
    // 从总览进入时沿用全局项目；带筛选地址的刷新、前进后退则以 URL 为准。
    if (search.project != null) {
      if (project !== String(search.project)) store.selectProject(String(search.project))
    } else if (project !== 'all') {
      void navigate({ to: path, replace: true, search: { ...search, project } })
    }
  }, [listing, search, project, path, navigate])
  const href = useLocation({ select: (l) => l.href })
  const count = useInboxCount()
  const { update } = useAbout()
  const newVersion = update?.hasUpdate ? `新版 ${update.latest ? vtag(update.latest) : ''}`.trim() : undefined
  const [inboxOpen, setInboxOpen] = useState(false)
  const [navOpen, setNavOpen] = useState(false)
  const [cmdOpen, setCmdOpen] = useState(false)
  const [collapsed, setCollapsed] = useState(false)

  useEffect(() => { setInboxOpen(false); setNavOpen(false) }, [href])
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault()
        setCmdOpen((v) => !v)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])

  const runningWorkers = tasks.flatMap((t) => t.dispatches).filter((d) => d.state === 'running').length
  const usablePools = poolPolicies ? poolPolicies.filter((p) => p.available).length : undefined
  const totalPools = poolPolicies?.length ?? 0
  const pageTitle = PAGE_TITLES[path] ?? (path.startsWith('/task/') ? `任务 ${path.slice(6)}` : path.startsWith('/runs/') ? `流水线 ${path.slice(6)}` : 'Gatehelm')

  return (
    <div className={`wb-shell${collapsed ? ' collapsed' : ''}`}>
      <header className="wb-top">
        <div className="wb-top-left">
          <Button className="wb-drawer-toggle" size="small" type="text" icon={<MenuOutlined />} aria-label="打开导航菜单" onClick={() => setNavOpen(true)} />
          <Button className="wb-desktop-only" size="small" type="text" icon={collapsed ? <MenuUnfoldOutlined /> : <MenuFoldOutlined />} aria-label={collapsed ? '展开侧栏' : '折叠侧栏'} onClick={() => setCollapsed((v) => !v)} />
          <Link to="/" className="brand">Gatehelm</Link>
          {!live && <Mark tone="neutral">原型 · 示例数据</Mark>}
          <Select aria-label="选择项目" size="small" value={project} onChange={pickProject} style={{ width: 168 }}
            options={[{ value: 'all', label: '全部项目' }, ...projects.map((p) => ({ value: p.id, label: p.name }))]} />
          <span className="wb-crumb muted">{pageTitle}</span>
        </div>
        <div className="wb-top-right">
          <Button className="wb-cmd-btn" size="small" icon={<SearchOutlined />} aria-label="打开命令面板" onClick={() => setCmdOpen(true)}>
            <span>搜索 / 跳转</span><span className="mono muted">⌘K</span>
          </Button>
          <span className="wb-tele">
            <Link to="/workers" className="wb-tele-pill">
              <Mark tone={runningWorkers > 0 ? 'accent' : 'neutral'}>Worker {runningWorkers}</Mark>
            </Link>
            {usablePools !== undefined && totalPools > 0 && (
              <Link to="/workers" className="wb-tele-pill">
                <Mark tone={usablePools === totalPools ? 'ok' : usablePools > 0 ? 'warn' : 'bad'}>额度 {usablePools}/{totalPools} 池</Mark>
              </Link>
            )}
          </span>
          <Button size="small" type={count ? 'primary' : 'default'} onClick={() => setInboxOpen(true)}>最近进展与需要关注 {count}</Button>
          {newVersion && (
            <Button size="small" className="gh-update" icon={<ArrowUpOutlined />} aria-label={newVersion} title={newVersion} onClick={openUpdate}>
              <span>{newVersion}</span>
            </Button>
          )}
          <RefreshButton connected={connected} />
          <Button size="small" onClick={toggle}>{dark ? '浅色' : '深色'}</Button>
        </div>
      </header>

      <div className="wb-frame">
        <aside className="wb-rail" aria-label="工作台主导航">
          <RailContent collapsed={collapsed} path={path} />
        </aside>
        <div className="wb-content">
          <Offline />
          <main className="page"><Outlet /></main>
        </div>
      </div>

      <Drawer title="工作台导航" placement="left" open={navOpen} onClose={() => setNavOpen(false)} size={260}>
        <RailContent collapsed={false} path={path} onNav={() => setNavOpen(false)} />
      </Drawer>
      <Drawer title={`最近进展与需要关注（${count}）`} open={inboxOpen} onClose={() => setInboxOpen(false)} size={400}><InboxList onNavigate={() => setInboxOpen(false)} /></Drawer>
      <CommandPalette open={cmdOpen} onClose={() => setCmdOpen(false)} onToggleDark={toggle} onOpenInbox={() => setInboxOpen(true)} />
      <UpdateModal />
    </div>
  )
}

function Root() {
  const [dark, setDark] = useState(() => matchMedia('(prefers-color-scheme: dark)').matches)
  // 版本检查只在真实后台启动时及发布/更新事件时静默执行，不再周期轮询。
  useEffect(() => {
    if (!live) return
    void loadMeta()
    void checkUpdate()
    let pending = false
    const syncUpdate = () => {
      pending = false
      void loadMeta()
      void checkUpdate()
    }
    const unsub = onUpdateEvent(() => {
      if (document.hidden) { pending = true; return }
      syncUpdate()
    })
    const onVisible = () => { if (!document.hidden && pending) syncUpdate() }
    document.addEventListener('visibilitychange', onVisible)
    return () => { unsub(); document.removeEventListener('visibilitychange', onVisible) }
  }, [])
  const { config, vars } = buildTheme(dark)
  useLayoutEffect(() => {
    for (const [k, v] of Object.entries(vars)) document.documentElement.style.setProperty(k, v)
    document.documentElement.style.colorScheme = dark ? 'dark' : 'light'
  }, [dark])
  return (
    <ConfigProvider locale={zhCN} button={{ autoInsertSpace: false }} theme={config}>
      <AntApp><Shell dark={dark} toggle={() => setDark(!dark)} /></AntApp>
    </ConfigProvider>
  )
}

const root = createRootRoute({ component: Root })
const at = <P extends string>(path: P, component: () => React.ReactNode) => createRoute({ getParentRoute: () => root, path, component })
const router = createRouter({
  history: createHashHistory(),
  routeTree: root.addChildren([
    at('/', Overview),
    at('/topics', TopicsPage),
    at('/flow', Flow),
    at('/task/$id', TaskPage),
    at('/session', Session),
    at('/workers', Workers),
    at('/runs', Runs),
    at('/runs/$id', RunPage),
    at('/releases', Releases),
    at('/release/$id', ReleasePage),
    at('/service/$project/$env/$name', ServicePage),
    at('/logs', Logs),
    at('/review', Review),
    at('/setup', Setup),
  ]),
})
declare module '@tanstack/react-router' { interface Register { router: typeof router } }

await connect()
if (live) watchBundleOnReconnect()
createRoot(document.getElementById('root')!).render(<RouterProvider router={router} />)
