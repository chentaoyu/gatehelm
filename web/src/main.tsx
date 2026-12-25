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
import { Link, Outlet, RouterProvider, createHashHistory, createRootRoute, createRoute, createRouter, useLocation } from '@tanstack/react-router'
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
import { CopyLine, INSTALL_CMD, Setup, checkUpdate, closeUpdate, loadMeta, openUpdate, useAbout, vtag } from './pages/setup'
import { TaskPage } from './pages/task'
import { TopicsPage } from './pages/topics'
import { InboxList, Mark, Offline, useInboxCount } from './parts'
import { connect, live, store, useScoped, useStore } from './store'
import { buildTheme } from './theme'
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
async function hasNewBundle() {
  const r = await fetch('/', { cache: 'no-store' }).catch(() => undefined)
  if (!r?.ok) throw new Error('服务暂时连不上，请稍后再试')
  const assets = (doc: Document) => [...doc.querySelectorAll('script[type="module"][src], link[rel="stylesheet"][href]')]
    .map((el) => el.getAttribute('src') ?? el.getAttribute('href'))
  const current = new Set(assets(document))
  return assets(new DOMParser().parseFromString(await r.text(), 'text/html')).some((url) => !current.has(url))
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
      <span className="wb-refresh-txt">刷新</span>
    </Button>
  )
}

function UpdateModal() {
  const { update, open, checking, failure, version, website, release } = useAbout()
  const problem = failure ?? (update?.error && `检查更新失败：${update.error}`)
  return (
    <Modal title="版本与更新" open={open} onCancel={closeUpdate} footer={
      <div className="between">
        <Button href={website} target="_blank" rel="noreferrer">访问官网</Button>
        <Button type="primary" href={release} target="_blank" rel="noreferrer">前往下载页</Button>
      </div>
    }>
      <div className="stack">
        {checking ? <div className="muted">正在检查更新…</div>
          : problem ? <Alert type="warning" showIcon title={problem} />
          : update?.hasUpdate ? <Alert type="info" showIcon title={`发现新版 ${update.latest ? vtag(update.latest) : ''}`} description={`当前版本 ${vtag(version)}`} />
          : <Alert type="success" showIcon title={`当前已是最新版本 ${vtag(version)}`} />}
        {!checking && update?.notes && <pre className="log" tabIndex={0} aria-label="更新日志">{update.notes}</pre>}
        <div>
          <div className="wb-subhead">升级命令（在终端执行）</div>
          <CopyLine label="升级命令" text={update?.installCmd || INSTALL_CMD} />
        </div>
      </div>
    </Modal>
  )
}

function Shell({ dark, toggle }: { dark: boolean; toggle: () => void }) {
  const { project, projects, connected, tasks, poolPolicies } = useStore()
  const path = useLocation().pathname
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
          <Button className="wb-mobile-only" size="small" type="text" icon={<MenuOutlined />} aria-label="打开导航菜单" onClick={() => setNavOpen(true)} />
          <Button className="wb-desktop-only" size="small" type="text" icon={collapsed ? <MenuUnfoldOutlined /> : <MenuFoldOutlined />} aria-label={collapsed ? '展开侧栏' : '折叠侧栏'} onClick={() => setCollapsed((v) => !v)} />
          <Link to="/" className="brand">Gatehelm</Link>
          {!live && <Mark tone="neutral">原型 · 示例数据</Mark>}
          <Select aria-label="选择项目" size="small" value={project} onChange={(v) => store.selectProject(v)} style={{ width: 168 }}
            options={[{ value: 'all', label: '全部项目' }, ...projects.map((p) => ({ value: p.id, label: p.name }))]} />
          <span className="wb-crumb muted">{pageTitle}</span>
        </div>
        <div className="wb-top-right">
          <Button className="wb-cmd-btn" size="small" icon={<SearchOutlined />} aria-label="打开命令面板" onClick={() => setCmdOpen(true)}>
            <span className="wb-cmd-txt">搜索 / 跳转</span><span className="wb-cmd-txt mono muted">⌘K</span>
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
          <Button size="small" type={count ? 'primary' : 'default'} onClick={() => setInboxOpen(true)}>等你处理 {count}</Button>
          {newVersion && (
            <Button size="small" className="gh-update" icon={<ArrowUpOutlined />} aria-label={newVersion} title={newVersion} onClick={openUpdate}>
              <span className="wb-update-txt">{newVersion}</span>
            </Button>
          )}
          <RefreshButton connected={connected} />
          {!live && <Button size="small" onClick={() => store.setConnected(!connected)}>{connected ? '模拟断线' : '恢复连接'}</Button>}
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
      <Drawer title={`等你处理（${count}）`} open={inboxOpen} onClose={() => setInboxOpen(false)} size={400}><InboxList onNavigate={() => setInboxOpen(false)} /></Drawer>
      <CommandPalette open={cmdOpen} onClose={() => setCmdOpen(false)} onToggleDark={toggle} onOpenInbox={() => setInboxOpen(true)} />
      <UpdateModal />
    </div>
  )
}

function Root() {
  const [dark, setDark] = useState(() => matchMedia('(prefers-color-scheme: dark)').matches)
  useEffect(() => {
    if (live) return
    let n = 0
    const timer = setInterval(() => store.tick(n++), 4000)
    return () => clearInterval(timer)
  }, [])
  // 版本检查只在真实后台下进行，失败静默；长时间不关的窗口每 6 小时再查一次
  useEffect(() => {
    if (!live) return
    void loadMeta()
    void checkUpdate()
    const timer = setInterval(() => void checkUpdate(), 6 * 3600_000)
    return () => clearInterval(timer)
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
createRoot(document.getElementById('root')!).render(<RouterProvider router={router} />)
