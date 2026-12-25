import { CheckOutlined, CopyOutlined, RobotOutlined } from '@ant-design/icons'
import { Alert, App, Button, Descriptions, Input, Modal, Select, Spin, Tabs } from 'antd'
import { useEffect, useRef, useState } from 'react'
import { errorText } from './live'
import { DELIVERY, DELIVERY_MODES, type DeliveryMode, type ScaffoldInfo, type ValidateResult } from './model'
import { Mark } from './parts'
import { store, useStore } from './store'

const SAVED = '草案已保存，须人工核对后点确认信任'
const modeLabel = (m: DeliveryMode) => DELIVERY[m]?.label ?? m

/** 复制后按钮自己变成「已复制」，失败时提示手动复制 */
function CopyButton({ text, label, primary }: { text: string; label: string; primary?: boolean }) {
  const { message } = App.useApp()
  const [copied, setCopied] = useState(false)
  const timer = useRef<number>(undefined)
  useEffect(() => () => window.clearTimeout(timer.current), [])
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(true)
      window.clearTimeout(timer.current)
      timer.current = window.setTimeout(() => setCopied(false), 2000)
    } catch {
      message.error('复制失败，请手动选中复制')
    }
  }
  return <Button size="small" type={primary ? 'primary' : 'default'} icon={copied ? <CheckOutlined /> : <CopyOutlined />} onClick={() => void copy()}>{copied ? '已复制' : label}</Button>
}

/** 项目配置与 Agent 辅助编排。id 为空时关闭；onTrust 交给调用方打开确认信任 */
export function ProjectScaffold({ id, onClose, onTrust }: { id?: string; onClose: () => void; onTrust: (id: string) => void }) {
  const project = useStore().projects.find((p) => p.id === id)
  return (
    <Modal title={`配置与编排：${project?.name ?? ''}`} open={!!project} onCancel={onClose} footer={null} width={760} destroyOnHidden>
      {project && <Panel key={project.id} id={project.id} onTrust={onTrust} />}
    </Modal>
  )
}

function Panel({ id, onTrust }: { id: string; onTrust: (id: string) => void }) {
  const { projects, connected } = useStore()
  const project = projects.find((p) => p.id === id)!
  const [tab, setTab] = useState('agent')
  const [info, setInfo] = useState<ScaffoldInfo>()
  const [infoError, setInfoError] = useState<string>()
  const [attempt, setAttempt] = useState(0)

  const [agent, setAgent] = useState<string>()
  const [target, setTarget] = useState<DeliveryMode>()
  const [notes, setNotes] = useState('')
  const [running, setRunning] = useState(false)
  const [runError, setRunError] = useState<string>()

  /** 只在改过时有值；base 是开始编辑时的后台内容，用来发现别处的改动 */
  const [edit, setEdit] = useState<{ base?: string; text: string }>()
  const [notice, setNotice] = useState<string[]>()
  const [checked, setChecked] = useState<{ text?: string; result?: ValidateResult; error?: string }>()
  const [saveError, setSaveError] = useState<string>()
  const [busy, setBusy] = useState<'check' | 'save'>()

  useEffect(() => {
    let stale = false
    setInfoError(undefined)
    void (async () => {
      try {
        const result = await store.projectScaffold(id)
        if (!stale) setInfo(result)
      } catch (e) {
        if (!stale) setInfoError(errorText(e))
      }
    })()
    return () => { stale = true }
  }, [id, attempt, project.deliveryMode])

  const saved = project.configYaml
  const text = edit?.text ?? saved
  const dirty = edit !== undefined && edit.text !== saved
  const conflict = dirty && edit.base !== saved
  const change = (next: string) => {
    setNotice(undefined); setSaveError(undefined)
    setEdit(next === saved ? undefined : { base: edit ? edit.base : saved, text: next })
  }

  const installed = info?.availableAgents.filter((a) => a.installed) ?? []
  const chosen = installed.find((a) => a.id === agent)?.id ?? installed[0]?.id

  const run = async () => {
    setRunning(true); setRunError(undefined)
    try {
      const result = await store.runScaffold(id, chosen!, target, notes.trim() || undefined)
      setEdit(undefined); setChecked(undefined); setSaveError(undefined)
      setNotice(result.warnings ?? [])
      setTab('yaml')
    } catch (e) {
      setRunError(errorText(e))
    } finally {
      setRunning(false)
    }
  }
  const validate = async () => {
    setBusy('check'); setChecked(undefined)
    try {
      setChecked({ text, result: await store.validateProject(id) })
    } catch (e) {
      setChecked({ text, error: errorText(e) })
    } finally {
      setBusy(undefined)
    }
  }
  const save = async () => {
    setBusy('save'); setSaveError(undefined)
    try {
      await store.saveProjectConfig(id, text!)
      setEdit(undefined); setChecked(undefined); setNotice([])
    } catch (e) {
      setSaveError(errorText(e))
    } finally {
      setBusy(undefined)
    }
  }

  const agentTab = infoError ? (
    <Alert type="error" showIcon title="读取编排信息失败" description={infoError} action={<Button size="small" onClick={() => setAttempt(attempt + 1)}>重试</Button>} />
  ) : !info ? <div className="empty"><Spin size="small" /> 正在读取项目信息…</div> : (
    <div className="stack">
      <Descriptions column={1} size="small" items={[
        { key: 's', label: '技术栈指纹', children: info.stacks.length ? <span className="marks ob-wrap">{info.stacks.map((s) => <Mark key={s} tone="accent">{s}</Mark>)}</span> : '没有识别出技术栈' },
        { key: 'm', label: '当前交付形态', children: modeLabel(info.deliveryMode) },
        { key: 'r', label: '推荐形态', children: <div>{modeLabel(info.recommendedMode)}<div className="muted">{info.modeReason}</div></div> },
      ]} />

      <section className="ob-panel" aria-label="引导提示词">
        <div className="wb-subhead">交给你常用的 Agent</div>
        <div className="muted">复制提示词，粘贴给 Claude Code、Codex、Antigravity、Cursor 或 OpenCode。</div>
        <div><CopyButton primary label="复制引导提示词" text={info.prompt} /></div>
        <details>
          <summary>查看提示词全文</summary>
          <pre className="log" tabIndex={0} aria-label="提示词全文">{info.prompt}</pre>
        </details>
        {[['复制编排命令', info.cliCommand], ['复制校验命令', info.validateCommand]].map(([label, command]) => (
          <div className="gh-cmd ob-cmd" key={label}>
            <code className="mono">{command}</code>
            <CopyButton label={label} text={command} />
          </div>
        ))}
      </section>

      <section className="ob-panel" aria-label="调用本机 Agent">
        <div className="wb-subhead">或直接调用本机 Agent 起草（可选）</div>
        <div className="marks ob-wrap">{info.availableAgents.map((a) => <Mark key={a.id} tone={a.installed ? 'ok' : 'neutral'}>{a.name} · {a.installed ? '已安装' : '未安装'}</Mark>)}</div>
        {!installed.length ? <div className="muted">本机没有检测到可调用的 Agent CLI，请用上面的提示词。</div> : <>
          <div className="ob-row">
            <Select aria-label="选择 Agent" value={chosen} onChange={setAgent} disabled={running} options={installed.map((a) => ({ value: a.id, label: a.name }))} />
            <Select aria-label="目标交付形态" value={target ?? ''} onChange={(v) => setTarget((v || undefined) as DeliveryMode | undefined)} disabled={running}
              options={[{ value: '', label: '交付形态：沿用当前' }, ...DELIVERY_MODES.map((m) => ({ value: m as string, label: DELIVERY[m].label }))]} />
          </div>
          <Input.TextArea aria-label="补充要求" rows={2} maxLength={1000} value={notes} disabled={running} placeholder="补充要求（可选），例如：只部署 api 服务" onChange={(e) => setNotes(e.target.value)} />
          <div className="muted">起草结果会直接保存为配置草案并覆盖现有内容，之后需要重新确认信任。可能需要几分钟。</div>
          {dirty && <div className="muted">YAML 有未保存的修改，请先保存或放弃。</div>}
          {runError && <Alert type="error" showIcon title="起草失败" description={runError} />}
          <div><Button icon={<RobotOutlined />} loading={running} disabled={!connected || dirty} onClick={() => void run()}>调用 Agent 起草配置</Button></div>
        </>}
      </section>
    </div>
  )

  const shown = checked && checked.text === text ? checked : undefined
  const yamlTab = (
    <div className="stack">
      {notice && !dirty && <Alert type="success" showIcon title={SAVED} description={notice.length ? <ul className="missing">{notice.map((w) => <li key={w}>{w}</li>)}</ul> : undefined} />}
      {project.configError && !dirty && <Alert type="error" showIcon title="当前配置有误" description={project.configError} />}
      {conflict && <Alert type="warning" showIcon title="配置已在别处改动，保存会覆盖那些改动" action={<Button size="small" onClick={() => setEdit(undefined)}>放弃我的修改</Button>} />}
      <div className="meta"><span className="mono">{info?.configPath ?? `projects/${id}/project.yaml`}</span>{dirty && <Mark tone="warn">未保存</Mark>}{project.trusted && !dirty && <Mark tone="ok">已确认信任</Mark>}</div>
      {text === undefined
        ? <div className="empty">后台没有返回配置原文，请在本机编辑上面的文件。</div>
        : <Input.TextArea aria-label="project.yaml 内容" className="mono ob-yaml" rows={16} spellCheck={false} disabled={running} value={text} onChange={(e) => change(e.target.value)} />}
      <div className="between" style={{ justifyContent: 'flex-start' }}>
        <Button loading={busy === 'check'} disabled={!connected || dirty || !!busy || text === undefined} onClick={() => void validate()}>校验配置</Button>
        <Button loading={busy === 'save'} disabled={!connected || !dirty || !!busy} onClick={() => void save()}>保存草案</Button>
        <Button type="primary" disabled={!connected || dirty || !!busy || project.trusted || !!project.configError} onClick={() => onTrust(id)}>去确认信任</Button>
      </div>
      {running && <div className="muted">Agent 正在起草，完成前不能编辑。</div>}
      {dirty && <div className="muted">校验的是已保存的配置，请先保存草案。</div>}
      {saveError && <Alert type="error" showIcon title="保存失败" description={saveError} />}
      {shown?.error && <Alert type="error" showIcon title="校验未通过" description={shown.error} />}
      {shown?.result && (
        <section className="ob-panel" aria-label="校验结果">
          <Alert type="success" showIcon title={`校验通过 · ${modeLabel(shown.result.deliveryMode)}`} />
          <div><div className="wb-subhead">验证步骤（{shown.result.verifySteps.length}）</div><ul className="plain">{shown.result.verifySteps.map((s) => <li key={s}>{s}</li>)}</ul></div>
          <div><div className="wb-subhead">部署环境</div>{shown.result.environments.length ? shown.result.environments.join('、') : <span className="muted">没有配置部署环境</span>}</div>
          {shown.result.warnings.length > 0 && <Alert type="warning" showIcon title="需要留意" description={<ul className="missing">{shown.result.warnings.map((w) => <li key={w}>{w}</li>)}</ul>} />}
        </section>
      )}
    </div>
  )

  return <Tabs activeKey={tab} onChange={setTab} items={[{ key: 'agent', label: 'Agent 辅助编排', children: agentTab }, { key: 'yaml', label: 'YAML 配置与校验', children: yamlTab }]} />
}
