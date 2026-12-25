import { CopyOutlined } from '@ant-design/icons'
import { Link } from '@tanstack/react-router'
import { Alert, App, Button, Card, Checkbox, Modal } from 'antd'
import { useCallback, useEffect, useState, useSyncExternalStore } from 'react'
import { send } from '../live'
import { Mark } from '../parts'
import { live, useStore } from '../store'

export const VERSION = '1.0.0'
export const WEBSITE_URL = 'https://chentaoyu.github.io/gatehelm/'
export const REPO_URL = 'https://github.com/chentaoyu/gatehelm'
export const INSTALL_CMD = `curl -fsSL ${WEBSITE_URL}install.sh | bash`
const PATH_CMD = 'export PATH="$HOME/.local/bin:$PATH"'
const BLOCK_PREVIEW = '<!-- gatehelm:begin -->\n## Gatehelm（闸舵）接入规则\n接班、主控不越位、异构审查、流程、被拒绝时的处理\n（全文由后台写入，随版本更新）\n<!-- gatehelm:end -->'

export interface Meta { name: string; version: string; repoUrl?: string; websiteUrl?: string; home?: string; cliInstalled: boolean; cliInPath: boolean; cliBinDir?: string }
export interface ClientInfo {
  id: string; name: string; tier: 0 | 1 | 2 | 3; category: 'agent' | 'runtime' | 'tool'; installed: boolean; binaryPath?: string; configPath?: string
  supportsProvision: boolean; provisioned: boolean; installHint?: string; summary: string
}
export interface Summary { agents: number; installed: number; provisioned: number; orcaReady: boolean; missingTools: string[] }
export interface Clients { clients: ClientInfo[]; summary?: Summary }
export interface UpdateInfo { current: string; latest?: string | null; hasUpdate: boolean; releaseUrl?: string; websiteUrl?: string; notes?: string; installCmd?: string; checkedAt?: number; error?: string | null }

export const vtag = (v: string) => `v${v.replace(/^v/i, '')}`
/** 后台给的链接只接受 http(s)，否则用内置地址 */
export const safeUrl = (url: string | undefined, fallback: string) => (url && /^https?:\/\//i.test(url) ? url : fallback)

export const GROUPS = [
  { title: 'Tier 1 · 原生全闭环编排', hint: 'Claude Code / Codex / Antigravity + Orca', has: (c: ClientInfo) => c.category !== 'tool' && c.tier === 1 },
  { title: 'Tier 2 · 经 Orca 动态发现', hint: 'OpenCode / DeepSeek Harness', has: (c: ClientInfo) => c.category !== 'tool' && c.tier === 2 },
  { title: 'Tier 3 · 通用终端主会话', hint: 'Gemini CLI / Cursor / Windsurf / Aider', has: (c: ClientInfo) => c.category !== 'tool' && c.tier === 3 },
  { title: '基础工具', hint: 'Git / uv / Docker / kubectl', has: (c: ClientInfo) => c.category === 'tool' },
]
/** 只有用户亲手勾选、支持写入且尚未接入的客户端才会提交 */
export const chosenClients = (clients: ClientInfo[], picked: string[]) => clients.filter((c) => picked.includes(c.id) && c.supportsProvision && !c.provisioned)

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
  return {
    ...s, repo,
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
    if (manual) setAbout({ failure: e instanceof Unsupported ? '当前后台版本还不支持版本检查，请到下载页查看。' : `检查更新失败：${(e as Error).message}` })
  } finally {
    if (manual) setAbout({ checking: false })
  }
}

export function CopyLine({ label, text }: { label: string; text: string }) {
  const { message } = App.useApp()
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text)
      message.success('已复制')
    } catch {
      message.error('复制失败，请手动选中复制')
    }
  }
  return (
    <div className="gh-cmd">
      <code className="mono">{text}</code>
      <Button size="small" icon={<CopyOutlined />} aria-label={`复制${label}`} onClick={copy}>复制</Button>
    </div>
  )
}

// ---------- 接入与环境页 ----------

const client = (id: string, name: string, tier: ClientInfo['tier'], category: ClientInfo['category'], summary: string, patch: Partial<ClientInfo> = {}): ClientInfo => ({
  id, name, tier, category, summary, installed: true, supportsProvision: !!patch.configPath, provisioned: false, ...patch,
})
const sample = (): Env => ({
  meta: { name: 'Gatehelm', version: VERSION, cliInstalled: false, cliInPath: false, cliBinDir: '~/.local/bin' },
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
  /** 返回 undefined 表示没有读到真实状态。已读到过就保留旧值，否则退回示例数据并停用写操作 */
  const load = useCallback(async (): Promise<Env | undefined> => {
    try {
      const [meta, data] = await Promise.all([getMeta(), getClients()])
      setAbout({ meta })
      setEnv({ meta, data })
      return { meta, data }
    } catch (e) {
      const gone = e instanceof Unsupported
      const problem = gone ? '当前后台版本还没有接入接口，请先升级 Gatehelm。' : `读取接入状态失败：${(e as Error).message}`
      setEnv((v) => (!gone && v && !v.problem ? v : { ...sample(), problem }))
    }
  }, [])
  useEffect(() => { if (live) void load() }, [load, connected]) // 断线和恢复时都重读一次
  return { env, setEnv, load }
}

function ClientCard({ c, checked, locked, busy, onCheck, onRemove }: {
  c: ClientInfo; checked: boolean; locked: boolean; busy: boolean; onCheck: (on: boolean) => void; onRemove: () => void
}) {
  return (
    <li className={`gh-client${checked ? ' on' : ''}`} aria-label={c.name}>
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
      {c.supportsProvision && (
        <div className="gh-client-foot">
          {c.provisioned
            ? <Button size="small" danger disabled={locked} loading={busy} aria-label={`移除规则：${c.name}`} onClick={onRemove}>移除规则</Button>
            : <Checkbox checked={checked} disabled={locked} aria-label={`写入规则：${c.name}`} onChange={(e) => onCheck(e.target.checked)}>写入接入规则</Checkbox>}
        </div>
      )}
    </li>
  )
}

export function Setup() {
  const { connected } = useStore()
  const { version, website, repo, checking } = useAbout()
  const { message } = App.useApp()
  const { env, setEnv, load } = useEnv(connected)
  const [picked, setPicked] = useState<string[]>([])
  const [confirming, setConfirming] = useState(false)
  const [busy, setBusy] = useState<string>()

  const clients = env?.data.clients ?? []
  const chosen = chosenClients(clients, picked)
  const locked = !connected || !env || !!env.problem
  const agents = clients.filter((c) => c.category === 'agent')
  const summary: Summary = env?.data.summary ?? {
    agents: agents.length,
    installed: agents.filter((c) => c.installed).length,
    provisioned: agents.filter((c) => c.provisioned).length,
    orcaReady: clients.some((c) => c.id === 'orca' && c.installed),
    missingTools: clients.filter((c) => c.category === 'tool' && !c.installed).map((c) => c.id),
  }

  const write = async (key: string, f: () => Promise<void>) => {
    setBusy(key)
    try { await f() } catch (e) {
      // 门禁拒绝时一并列出缺少项（如冲突的同名命令路径）
      const { message: text, missing } = e as Error & { missing?: string[] }
      message.error(missing?.length ? `${text}：${missing.join('、')}` : text)
    } finally { setBusy(undefined) }
  }

  const rescan = async () => { if (!await load()) message.warning('重新检测失败，当前显示的不是最新状态') }

  const installCli = () => write('cli', async () => {
    if (!live) {
      setEnv((v) => v && { ...v, meta: { ...v.meta, cliInstalled: true, cliInPath: true } })
      message.success('原型模式：仅在示例数据中标记为已安装')
      return
    }
    await send('install_cli', {})
    const next = await load()
    if (next?.meta.cliInstalled) message.success(next.meta.cliInPath ? '全局命令 ap 已安装' : '已安装，请按下方提示配置 PATH')
    else message.warning('安装请求已提交，但还没有检测到 ap，请稍后重新打开本页')
  })

  const provision = (ids: string[], enable: boolean) => write(enable ? 'write' : ids[0], async () => {
    const done = enable ? '接入规则已写入' : '接入规则已移除'
    if (!live) {
      setEnv((v) => v && { ...v, data: { clients: v.data.clients.map((c) => (ids.includes(c.id) ? { ...c, provisioned: enable } : c)) } })
      message.success(`原型模式（示例数据）：${done}`)
    } else {
      await send('clients_provision', { client_ids: ids, enable })
      const next = await load()
      if (!next) { message.warning('请求已提交，但读取最新状态失败'); return }
      // 以重新读到的状态为准，不只看请求是否返回成功
      const missed = next.data.clients.filter((c) => ids.includes(c.id) && c.provisioned !== enable)
      if (missed.length) { message.warning(`以下客户端没有生效：${missed.map((c) => c.name).join('、')}`); return }
      message.success(done)
    }
    setPicked((v) => v.filter((id) => !ids.includes(id)))
  })

  return (
    <div className="stack">
      <div>
        <h1 className="h1">接入与环境</h1>
        <div className="muted">安装全局命令，检测本机的 Agent 客户端，只为你勾选的客户端写入接入规则。</div>
      </div>
      {env?.problem && <Alert type="warning" showIcon title={env.problem} description="下面显示的是示例数据，安装与写入操作已停用。" action={<Button size="small" disabled={!connected} onClick={() => void load()}>重试</Button>} />}

      <Card size="small" title="全局 CLI 与运行环境" loading={!env}>
        {env && (
          <div className="stack">
            <div className="between">
              <span className="marks">
                <Mark tone={env.meta.cliInstalled ? 'ok' : 'warn'}>{env.meta.cliInstalled ? 'ap 已就绪' : 'ap 未安装'}</Mark>
                <Mark tone={env.meta.cliInPath ? 'ok' : 'warn'}>{env.meta.cliInPath ? '已在 PATH' : '不在 PATH'}</Mark>
              </span>
              <Button type="primary" size="small" disabled={locked || env.meta.cliInstalled} loading={busy === 'cli'} onClick={installCli}>一键安装全局命令 ap</Button>
            </div>
            {env.meta.cliBinDir && <div className="muted">命令目录 <span className="mono">{env.meta.cliBinDir}</span></div>}
            {!env.meta.cliInPath && <div className="muted">终端里找不到 ap 时，把下面这行加入 shell 配置（如 ~/.zshrc）后重开终端：</div>}
            <CopyLine label="PATH 配置命令" text={PATH_CMD} />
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
                  {own.map((c) => (
                    <ClientCard key={c.id} c={c} locked={locked || !!busy} busy={busy === c.id} checked={chosen.includes(c)}
                      onCheck={(on) => setPicked((v) => (on ? [...v, c.id] : v.filter((id) => id !== c.id)))}
                      onRemove={() => provision([c.id], false)} />
                  ))}
                </ul>
              </section>
            )
          })}
          <div className="between">
            <span className="muted">默认不写入任何规则；规则只写在受管标记块内。</span>
            <Button type="primary" disabled={locked || !!busy || chosen.length === 0} onClick={() => setConfirming(true)}>写入选中客户端规则{chosen.length > 0 && `（${chosen.length}）`}</Button>
          </div>
        </div>
      </Card>

      <Card size="small" title="导入项目">
        <ol className="gh-steps">
          <li>在<Link to="/">总览</Link>点「导入项目」，或在终端运行：<CopyLine label="导入命令" text="ap import /path/to/your/repo" /></li>
          <li>核对平台识别出的测试命令，确认信任后才能派工。</li>
          <li>在项目目录里打开已接入的 Agent，直接用自然语言提需求。</li>
        </ol>
      </Card>

      <Card size="small" title="版本与官网">
        <div className="between">
          <span className="meta">
            <span className="mono">Gatehelm {vtag(version)}</span>
            <a href={website} target="_blank" rel="noreferrer">官网</a>
            <a href={repo} target="_blank" rel="noreferrer">GitHub 仓库</a>
          </span>
          <Button size="small" loading={checking} onClick={() => void checkUpdate(true)}>立即检查更新</Button>
        </div>
      </Card>

      <Modal title="确认写入接入规则" open={confirming} okText="确认写入" cancelText="取消" confirmLoading={busy === 'write'}
        okButtonProps={{ disabled: locked || chosen.length === 0 }} onCancel={() => setConfirming(false)}
        onOk={async () => { await provision(chosen.map((c) => c.id), true); setConfirming(false) }}>
        <p>将写入以下 {chosen.length} 个客户端：</p>
        <ul className="missing">{chosen.map((c) => (
          <li key={c.id}>{c.name}：<span className="mono">{c.configPath ?? '由后台决定默认路径'}</span>{!c.installed && '（本机未检测到该客户端）'}</li>
        ))}</ul>
        <p>只写入下面两行标记之间的受管块，绝不覆盖你原有的内容；以后移除时也只删除这一块。</p>
        <pre className="log" tabIndex={0} aria-label="受管块预览">{BLOCK_PREVIEW}</pre>
      </Modal>
    </div>
  )
}
