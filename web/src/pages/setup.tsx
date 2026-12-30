import { Alert, App, Button, Card } from 'antd'
import { useCallback, useEffect, useState, useSyncExternalStore } from 'react'
import { Mark } from '../parts'
import { live, useStore } from '../store'

export const VERSION = '1.5.10'
export const WEBSITE_URL = 'https://chentaoyu.github.io/gatehelm/'
export const REPO_URL = 'https://github.com/chentaoyu/gatehelm'

export type InstallMode = 'source' | 'installed'
export interface Meta { name: string; version: string; installMode?: InstallMode; repoUrl?: string; websiteUrl?: string; home?: string; cliInstalled: boolean; cliInPath: boolean; cliBinDir?: string }
export interface ClientInfo {
  id: string; name: string; tier: 0 | 1 | 2 | 3; category: 'agent' | 'runtime' | 'tool'; installed: boolean; binaryPath?: string; configPath?: string
  supportsProvision: boolean; provisioned: boolean; installHint?: string; summary: string
}
export interface Summary { agents: number; installed: number; provisioned: number; orcaReady: boolean; missingTools: string[] }
export interface Clients { clients: ClientInfo[]; summary?: Summary }
export interface UpdateInfo { current: string; latest?: string | null; hasUpdate: boolean; installMode?: InstallMode; releaseUrl?: string; websiteUrl?: string; notes?: string; checkedAt?: number; error?: string | null }

export const vtag = (v: string) => `v${v.replace(/^v/i, '')}`
export const isSourceMode = (meta?: Pick<Meta, 'installMode'>, update?: Pick<UpdateInfo, 'installMode'>) => (meta?.installMode ?? update?.installMode) === 'source'
/** 后台给的链接只接受 http(s)，否则用内置地址 */
export const safeUrl = (url: string | undefined, fallback: string) => (url && /^https?:\/\//i.test(url) ? url : fallback)

export const GROUPS = [
  { title: 'Tier 1 · 原生全闭环编排', hint: 'Claude Code / Codex / Antigravity + Orca', has: (c: ClientInfo) => c.category !== 'tool' && c.tier === 1 },
  { title: 'Tier 2 · 经 Orca 动态发现', hint: 'OpenCode / DeepSeek Harness', has: (c: ClientInfo) => c.category !== 'tool' && c.tier === 2 },
  { title: 'Tier 3 · 通用终端主会话', hint: 'Gemini CLI / Cursor / Windsurf / Aider', has: (c: ClientInfo) => c.category !== 'tool' && c.tier === 3 },
  { title: '基础工具', hint: 'Git / uv / Docker / kubectl', has: (c: ClientInfo) => c.category === 'tool' },
]
/** 接口不存在（旧后台 404）或返回的不是约定结构 */
export class Unsupported extends Error {}
export async function getJson<T>(url: string, valid: (body: Partial<T>) => boolean): Promise<T> {
  const r = await fetch(url, { cache: 'no-store' })
  if (r.status === 404) throw new Unsupported('接口不存在')
  if (!r.ok) throw new Error(`请求失败（HTTP ${r.status}）`)
  const body = await r.json().catch(() => undefined) as T | undefined
  if (!body || !valid(body)) throw new Unsupported('返回内容不符合约定')
  return body
}
const getMeta = () => getJson<Meta>('/api/meta', (b) => typeof b.version === 'string')
const getClients = () => getJson<Clients>('/api/clients', (b) => Array.isArray(b.clients))
const getUpdate = (force: boolean) => getJson<UpdateInfo>(`/api/update-check${force ? '?force=1' : ''}`, (b) => typeof b.hasUpdate === 'boolean')

// ---------- 版本信息：顶栏、侧栏、命令面板和本页共用 ----------

interface About { meta?: Meta; update?: UpdateInfo; open: boolean; checking: boolean; failure?: string }
let about: About = { open: false, checking: false }
const listeners = new Set<() => void>()
const setAbout = (change: Partial<About>) => { about = { ...about, ...change }; listeners.forEach((f) => f()) }
const subscribe = (f: () => void) => { listeners.add(f); return () => { listeners.delete(f) } }

export function useAbout() {
  const s = useSyncExternalStore(subscribe, () => about)
  const repo = safeUrl(s.meta?.repoUrl, REPO_URL)
  const isSource = isSourceMode(s.meta, s.update)
  return {
    ...s, repo, isSource,
    installMode: (isSource ? 'source' : 'installed') as InstallMode,
    version: s.meta?.version ?? s.update?.current ?? VERSION,
    website: safeUrl(s.meta?.websiteUrl ?? s.update?.websiteUrl, WEBSITE_URL),
    release: safeUrl(s.update?.releaseUrl, `${repo}/releases`),
  }
}
export const loadMeta = () => getMeta().then((meta) => setAbout({ meta })).catch(() => {})
export const openUpdate = () => setAbout({ open: true })
export const closeUpdate = () => setAbout({ open: false })
export const openSite = () => { window.open(safeUrl(about.meta?.websiteUrl, WEBSITE_URL), '_blank', 'noopener,noreferrer') }

/** manual 为用户主动检查：打开弹窗、跳过缓存、展示失败原因；后台静默检查失败时不打扰 */
export async function checkUpdate(manual = false) {
  if (!live) {
    if (manual) setAbout({ open: true, failure: undefined, update: { current: VERSION, latest: VERSION, hasUpdate: false, notes: '原型模式：示例数据，不会联网检查。' } })
    return
  }
  if (manual) setAbout({ open: true, checking: true, failure: undefined })
  try {
    setAbout({ update: await getUpdate(manual), failure: undefined })
  } catch (e) {
    if (manual) setAbout({ failure: e instanceof Unsupported ? '当前后台版本还不支持版本检查。' : `检查更新失败：${(e as Error).message}` })
  } finally {
    if (manual) setAbout({ checking: false })
  }
}

// ---------- 接入与环境页 ----------

const client = (id: string, name: string, tier: ClientInfo['tier'], category: ClientInfo['category'], summary: string, patch: Partial<ClientInfo> = {}): ClientInfo => ({
  id, name, tier, category, summary, installed: true, supportsProvision: !!patch.configPath, provisioned: false, ...patch,
})
const sample = (): Env => ({
  meta: { name: 'Gatehelm', version: VERSION, installMode: 'installed', cliInstalled: false, cliInPath: false, cliBinDir: '~/.local/bin' },
  data: {
    clients: [
      client('claude', 'Claude Code', 1, 'agent', '主会话与 Worker 全闭环', { configPath: '~/.claude/CLAUDE.md', provisioned: true }),
      client('codex', 'Codex', 1, 'agent', '主会话与 Worker 全闭环', { configPath: '~/.codex/AGENTS.md' }),
      client('antigravity', 'Antigravity', 1, 'agent', '主会话与 Worker 全闭环', { configPath: '~/.gemini/AGENTS.md' }),
      client('orca', 'Orca', 1, 'runtime', '派工与独立工作树的编排底座'),
      client('opencode', 'OpenCode', 2, 'agent', '经 Orca 发现后可派工', { configPath: '~/.config/opencode/AGENTS.md' }),
      client('dsh', 'DeepSeek Harness', 2, 'agent', '经 Orca 发现后可派工', { installed: false, installHint: '按其官方文档安装后重新打开本页' }),
      client('gemini', 'Gemini CLI', 3, 'agent', '作为终端主会话使用', { configPath: '~/.gemini/GEMINI.md' }),
      client('cursor', 'Cursor', 3, 'agent', '作为终端主会话使用', { installed: false, installHint: '从 cursor.com 安装' }),
      client('windsurf', 'Windsurf', 3, 'agent', '作为终端主会话使用', { installed: false }),
      client('aider', 'Aider', 3, 'agent', '作为终端主会话使用', { installed: false, installHint: 'uv tool install aider-chat' }),
      client('git', 'Git', 0, 'tool', '版本控制与独立工作树'),
      client('uv', 'uv', 0, 'tool', 'Python 环境与全局命令'),
      client('docker', 'Docker', 0, 'tool', '容器构建与本机部署'),
      client('kubectl', 'kubectl', 0, 'tool', 'Kubernetes 部署', { installed: false, installHint: '仅部署到 Kubernetes 时需要' }),
    ],
  },
})

interface Env { meta: Meta; data: Clients; problem?: string }

function useEnv(connected: boolean) {
  const [env, setEnv] = useState<Env | undefined>(() => (live ? undefined : sample()))
  /** 返回 undefined 表示没有读到真实状态。已读到过就保留旧值，否则退回示例数据 */
  const load = useCallback(async (): Promise<Env | undefined> => {
    try {
      const [meta, data] = await Promise.all([getMeta(), getClients()])
      setAbout({ meta })
      setEnv({ meta, data })
      return { meta, data }
    } catch (e) {
      const gone = e instanceof Unsupported
      const problem = gone ? '当前后台版本还没有接入接口。' : `读取接入状态失败：${(e as Error).message}`
      setEnv((v) => (!gone && v && !v.problem ? v : { ...sample(), problem }))
    }
  }, [])
  useEffect(() => { if (live) void load() }, [load, connected]) // 断线和恢复时都重读一次
  return { env, load }
}

function ClientCard({ c }: { c: ClientInfo }) {
  return (
    <li className="gh-client" aria-label={c.name}>
      <div className="between">
        <strong>{c.name}</strong>
        <span className="marks">
          <Mark tone={c.installed ? 'ok' : 'neutral'}>{c.installed ? '已安装' : '未检测到'}</Mark>
          {c.provisioned && <Mark tone="accent">已接入</Mark>}
          {c.category === 'agent' && !c.supportsProvision && <Mark tone="neutral">仅探测</Mark>}
        </span>
      </div>
      <div className="muted">{c.summary}</div>
      {c.binaryPath && <div className="mono muted">{c.binaryPath}</div>}
      {c.configPath && <div className="muted">规则文件 <span className="mono">{c.configPath}</span></div>}
      {!c.installed && c.installHint && <div className="muted">安装提示：{c.installHint}</div>}
    </li>
  )
}

export function Setup() {
  const { connected } = useStore()
  const { version, website, repo, checking, isSource: aboutSource } = useAbout()
  const { message } = App.useApp()
  const { env, load } = useEnv(connected)
  const clients = env?.data.clients ?? []
  const isSource = env ? env.meta.installMode === 'source' : aboutSource
  const agents = clients.filter((c) => c.category === 'agent')
  const summary: Summary = env?.data.summary ?? {
    agents: agents.length,
    installed: agents.filter((c) => c.installed).length,
    provisioned: agents.filter((c) => c.provisioned).length,
    orcaReady: clients.some((c) => c.id === 'orca' && c.installed),
    missingTools: clients.filter((c) => c.category === 'tool' && !c.installed).map((c) => c.id),
  }

  const rescan = async () => { if (!await load()) message.warning('重新检测失败，当前显示的不是最新状态') }

  return (
    <div className="stack">
      <div>
        <h1 className="h1">接入与环境</h1>
        <div className="muted">本机命令、运行环境与客户端接入状态由平台检测，配置由主会话管理。</div>
      </div>
      {env?.problem && <Alert type="warning" showIcon title={env.problem} description="下面显示的是示例数据。" action={<Button size="small" disabled={!connected} onClick={() => void load()}>重试</Button>} />}

      <Card size="small" title="全局 CLI 与运行环境" loading={!env}>
        {env && (
          <div className="stack">
            <div className="between">
              <span className="marks">
                <Mark tone={env.meta.cliInstalled ? 'ok' : 'warn'}>{env.meta.cliInstalled ? 'ap 已就绪' : 'ap 未安装'}</Mark>
                <Mark tone={env.meta.cliInPath ? 'ok' : 'warn'}>{env.meta.cliInPath ? '已在 PATH' : '不在 PATH'}</Mark>
              </span>
            </div>
            {env.meta.cliBinDir && <div className="muted">命令目录 <span className="mono">{env.meta.cliBinDir}</span></div>}
          </div>
        )}
      </Card>

      <Card size="small" title="Agent 客户端与接入规则" loading={!env}
        extra={live && <Button size="small" type="link" disabled={!connected} onClick={() => void rescan()}>重新检测</Button>}>
        <div className="stack">
          <div className="meta">
            <span>已检测到 {summary.installed}/{summary.agents} 个 Agent</span>
            <span>已接入 {summary.provisioned} 个</span>
            <span>Orca {summary.orcaReady ? '就绪' : '未就绪'}</span>
            {!!summary.missingTools?.length && <span>缺少工具：{summary.missingTools.join('、')}</span>}
          </div>
          {GROUPS.map((g) => {
            const own = clients.filter(g.has)
            return own.length > 0 && (
              <section key={g.title} aria-label={g.title}>
                <div className="wb-subhead">{g.title}<span className="gh-hint">（{g.hint}）</span></div>
                <ul className="gh-clients">
                  {own.map((c) => <ClientCard key={c.id} c={c} />)}
                </ul>
              </section>
            )
          })}
        </div>
      </Card>

      <Card size="small" title="版本与官网">
        <div className="stack">
          <div className="between">
            <span className="meta">
              <span className="mono">Gatehelm {vtag(version)}</span>
              {isSource && <Mark tone="neutral">源码运行</Mark>}
              <a href={website} target="_blank" rel="noreferrer">官网</a>
              <a href={repo} target="_blank" rel="noreferrer">GitHub 仓库</a>
            </span>
            <Button size="small" loading={checking} onClick={() => void checkUpdate(true)}>立即检查更新</Button>
          </div>
        </div>
      </Card>
    </div>
  )
}
