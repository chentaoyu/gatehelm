import { Link } from '@tanstack/react-router'
import { Button } from 'antd'
import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { Mark } from '../parts'
import type { View } from '../store'
import { getJson, type ClientInfo, type Clients } from './setup'

const CONNECT = `本机已安装 Gatehelm（闸舵），命令是 ap，找不到时用 ~/.local/bin/ap。请按顺序做：
1. 运行 ap clients 找到你自己的编号，用 ap clients --enable 编号 写入接入规则，再读一遍写入的规则。
2. 用 ap import . 导入当前项目。
3. 核对项目配置并确认信任。
4. 运行 ap next，然后告诉我项目情况和下一步。`
const REQUEST = '用 Gatehelm 推进这个需求：【写下你想做的事】。先复述目标和不做什么，再立项推进，完成后在对话里向我汇报。'
const MODELS = { claude: 'Claude Code', codex: 'Codex', antigravity: 'Antigravity' }
const AGENTS = [...Object.keys(MODELS), 'opencode', 'gemini']

function Step({ n, name, done, extra, children }: { n: number; name: string; done: boolean; extra?: ReactNode; children?: ReactNode }) {
  return (
    <li aria-label={`第 ${n} 步 ${name}，${done ? '已完成' : '未完成'}`}>
      <span aria-hidden="true" className={done ? 'start-number done' : 'start-number'}>{done ? '✓' : n}</span>
      <div>
        <div className="between"><strong>{name}</strong>{extra}</div>
        {children}
      </div>
    </li>
  )
}

function Environment({ connected }: { connected: boolean }) {
  const [clients, setClients] = useState<ClientInfo[] | null>()
  const request = useRef(0)
  const scan = useCallback(async () => {
    const id = ++request.current
    try {
      const data = await getJson<Clients>('/api/clients', (b) => Array.isArray(b.clients) && b.clients.every(
        (c) => typeof c?.id === 'string' && typeof c.name === 'string' && typeof c.installed === 'boolean'
          && (c.installHint == null || typeof c.installHint === 'string')))
      if (request.current === id) setClients(data.clients)
    } catch {
      if (request.current === id) setClients(null)
    }
  }, [])
  useEffect(() => {
    if (connected) void scan()
    else setClients(null)
    window.addEventListener('focus', scan)
    return () => { request.current++; window.removeEventListener('focus', scan) }
  }, [connected, scan])

  const orca = clients?.find((c) => c.id === 'orca')
  const agents = clients?.filter((c) => c.installed && AGENTS.includes(c.id)) ?? []
  const names = agents.map((c) => c.name)
  const models = agents.filter((c) => c.id in MODELS)
  const enough = new Set(models.map((c) => c.id)).size >= 2
  if (orca?.installed && enough) {
    return <Step n={1} name="检查环境" done extra={<span className="muted">{[...names, orca.name].join('、')}</span>} />
  }
  const missing = Object.entries(MODELS).filter(([id]) => !models.some((c) => c.id === id)).map(([, name]) => name)
  return (
    <Step n={1} name="检查环境" done={false} extra={<div className="meta">
      <Button size="small" onClick={scan}>重新检测</Button>
      <Link to="/setup">查看全部环境</Link>
    </div>}>
      {!clients ? <div role="status">{clients === null ? '暂时读不到环境' : '正在检查环境…'}</div> : <>
        <dl className="start-checks">
          <dt>AI 客户端</dt>
          <dd>{names.length ? <><Mark tone="ok">已安装</Mark> {names.join('、')}</> :
            <><Mark tone="warn">未检测到</Mark> 请安装 Claude Code、Codex、Antigravity、OpenCode 或 Gemini CLI。</>}</dd>
          <dt>Orca</dt>
          <dd>{orca?.installed ? <><Mark tone="ok">已安装</Mark> {orca.name}</> :
            <><Mark tone="warn">未检测到</Mark> 没有 Orca 不能自动派工。{orca?.installHint}</>}</dd>
          <dt>第二家模型</dt>
          <dd>{enough ? <><Mark tone="ok">已安装</Mark> {models.map((c) => c.name).join('、')}</> :
            <><Mark tone="warn">未检测到</Mark> 没有第二家模型不能独立审查。{!models.length
              ? `请从 ${missing.join('、')} 中安装两家。` : `请再安装 ${missing.join(' 或 ')}。`}</>}</dd>
        </dl>
        <div className="meta">可以先做下面两步，自动派工和独立审查要等补齐后才能用。安装后请登录各客户端，这里检测不到登录状态。</div>
      </>}
    </Step>
  )
}

async function copyPrompt(element: HTMLElement) {
  try {
    await navigator.clipboard.writeText(element.textContent)
    return '已复制'
  } catch {
    // WKWebView 可能禁用剪贴板。直接选中原文，复制被拒时保留选区供手动复制。
    const selection = window.getSelection()
    selection?.selectAllChildren(element)
    if (selection?.toString() === element.textContent) {
      try {
        if (document.execCommand('copy')) {
          selection.removeAllRanges()
          return '已复制'
        }
      } catch { /* 保留选区 */ }
      return '请按 ⌘C 复制'
    }
    return '请选中提示词并按 ⌘C 复制'
  }
}

function Prompt({ text, primary, status, onCopy }: { text: string; primary: boolean; status?: string; onCopy: (el: HTMLElement) => void }) {
  const ref = useRef<HTMLPreElement>(null)
  return <>
    <div className="start-prompt">
      <pre ref={ref}>{text}</pre>
      <Button size="small" type={primary ? 'primary' : 'default'} aria-label={text === CONNECT ? '复制连接提示词' : '复制需求提示词'}
        onClick={() => ref.current && onCopy(ref.current)}>复制</Button>
    </div>
    <div className="meta" role="status">{status}</div>
  </>
}

export function Start({ projects, connected }: Pick<View, 'projects' | 'connected'>) {
  const imported = projects.length > 0
  const [feedback, setFeedback] = useState<{ text: string; status: string }>()
  const copying = useRef(0)
  const copy = async (el: HTMLElement) => {
    const id = ++copying.current
    setFeedback(undefined)
    const status = await copyPrompt(el)
    if (copying.current === id) setFeedback({ text: el.textContent, status })
  }
  return <>
    <div>
      <h1 className="h1">开始使用 Gatehelm</h1>
      <div className="muted">在 Claude Code、Codex 等 AI 对话里提需求，AI 会通过 Gatehelm 推进。这里只用来看进度。</div>
    </div>
    <ol className="start-steps" role="list">
      <Environment connected={connected} />
      <Step n={2} name="连接 AI 并导入项目" done={imported}
        extra={imported && <span className="muted">已导入：{projects.map((p) => p.name).join('、')}</span>}>
        {!imported && <>
          <div className="muted">在你的项目目录里打开 AI 客户端，把这段话发给它。</div>
          <Prompt text={CONNECT} primary status={feedback?.text === CONNECT ? feedback.status : undefined} onCopy={copy} />
        </>}
      </Step>
      <Step n={3} name="说出第一个需求" done={false}>
        <div className="muted">在同一个对话里发送，把【】里的内容换成你想做的事。</div>
        <Prompt text={REQUEST} primary={imported} status={feedback?.text === REQUEST ? feedback.status : undefined} onCopy={copy} />
        <div className="meta">立项后这里会换成项目进度。想暂停时，对 AI 说“停”。</div>
      </Step>
    </ol>
  </>
}
