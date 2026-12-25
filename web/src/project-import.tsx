import { FolderOpenOutlined, SearchOutlined } from '@ant-design/icons'
import { Alert, App, Button, Descriptions, Input, Modal, Result } from 'antd'
import { useRef, useState } from 'react'
import { errorText } from './live'
import { DELIVERY, DELIVERY_MODES, type DeliveryMode, type ImportOptions, type ImportResult, type ProbeResult, type VerifyStep } from './model'
import { Mark, useAct } from './parts'
import { store } from './store'

/** 在桌面 App 里才有，用来打开系统的选择文件夹窗口 */
const tauri = () => (window as { __TAURI__?: { core: { invoke: (cmd: string, args: unknown) => Promise<unknown> } } }).__TAURI__
const pickFolder = () => tauri()!.core.invoke('plugin:dialog|open', { options: { directory: true, multiple: false } }) as Promise<string | null>

type Field = 'env_url' | 'service_cmd' | 'release_cmd'
/** 每种交付形态能填的可选参数 */
const FIELDS: Record<DeliveryMode, { key: Field; label: string; placeholder: string }[]> = {
  merge_only: [],
  local_service: [
    { key: 'env_url', label: '健康检查 URL', placeholder: 'http://127.0.0.1:8000/health' },
    { key: 'service_cmd', label: '启动命令', placeholder: 'pnpm start' },
  ],
  docker_compose: [{ key: 'env_url', label: '访问地址或健康检查 URL', placeholder: 'http://127.0.0.1:8080' }],
  kubernetes: [{ key: 'env_url', label: '访问地址或健康检查 URL', placeholder: 'http://127.0.0.1:30080' }],
  package_release: [{ key: 'release_cmd', label: '发布命令', placeholder: 'pnpm publish' }],
  custom_command: [
    { key: 'release_cmd', label: '部署命令', placeholder: './scripts/release.sh' },
    { key: 'env_url', label: '访问地址或健康检查 URL', placeholder: 'http://127.0.0.1:8080' },
  ],
}
const STEPS = ['扫描仓库', '交付形态', '确认导入']

export const verifyText = (v: VerifyStep) => (v.cmd?.length ? v.cmd.join(' ') : v.use ? `内置检查 ${v.use}` : '未填写命令')

/** 智能导入向导：扫描仓库 → 选交付形态 → 确认导入。每次打开用新的 key 挂载，状态从头开始 */
export function ProjectImport({ open, onClose, onConfigure, onTrust }: {
  open: boolean; onClose: () => void; onConfigure: (id: string) => void; onTrust: (id: string) => void
}) {
  const act = useAct()
  const { message } = App.useApp()
  const [step, setStep] = useState(0)
  const [name, setName] = useState('')
  const [path, setPath] = useState('')
  const [tried, setTried] = useState(false)
  /** 首次扫描的结果：技术栈、推荐形态 */
  const [scan, setScan] = useState<ProbeResult>()
  const [mode, setMode] = useState<DeliveryMode>()
  /** 当前预览对应的形态，与所选不一致时不能继续 */
  const [preview, setPreview] = useState<{ mode: DeliveryMode; result: ProbeResult }>()
  const [params, setParams] = useState<Partial<Record<Field, string>>>({})
  const [scanning, setScanning] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string>()
  const [done, setDone] = useState<ImportResult>()
  const asked = useRef(0)
  const autoName = useRef('')

  const fillName = (next: string) => {
    if (name.trim() && name !== autoName.current) return
    autoName.current = next
    setName(next)
  }
  const changePath = (next: string) => {
    asked.current++ // 丢弃在途的扫描结果
    setPath(next)
    setScan(undefined); setPreview(undefined); setMode(undefined); setError(undefined); setScanning(false)
  }

  const probe = async (wanted?: DeliveryMode) => {
    if (!path.trim()) { setTried(true); return }
    const mine = ++asked.current
    setScanning(true); setError(undefined)
    try {
      const result = await store.probeProject(path.trim(), wanted)
      if (mine !== asked.current) return
      if (!result.ok) throw new Error(result.warnings?.join('；') || '无法扫描这个目录')
      const next = wanted ?? result.recommendedMode
      if (!wanted) { setScan(result); setMode(next); fillName(result.name) }
      setPreview({ mode: next, result })
    } catch (e) {
      if (mine === asked.current) setError(errorText(e))
    } finally {
      if (mine === asked.current) setScanning(false)
    }
  }
  const choose = (next: DeliveryMode) => { setMode(next); void probe(next) }

  const options = (): ImportOptions => {
    if (!mode) return {}
    const filled = FIELDS[mode].flatMap(({ key }) => (params[key]?.trim() ? [[key, params[key]!.trim()]] : []))
    return { delivery_mode: mode, ...Object.fromEntries(filled) }
  }

  /** quick：第一步直接导入，不经过后面两步 */
  const submit = async (quick: boolean) => {
    if (!name.trim() || !path.trim()) { setTried(true); return }
    setBusy(true); setError(undefined)
    try {
      const result = await store.importProject(name.trim(), path.trim(), quick ? (scan ? { delivery_mode: scan.recommendedMode } : {}) : options())
      if (quick) {
        message.success(result?.existing ? '这个位置已经导入过' : '已导入，请确认信任')
        onClose()
      } else setDone(result)
    } catch (e) {
      setError(errorText(e))
    } finally {
      setBusy(false)
    }
  }

  const ready = !!mode && !scanning && preview?.mode === mode
  const footer = done ? [
    <Button key="close" onClick={onClose}>完成</Button>,
    <Button key="trust" onClick={() => { onClose(); onTrust(done.project) }}>确认信任</Button>,
    <Button key="config" type="primary" onClick={() => { onClose(); onConfigure(done.project) }}>打开配置与编排</Button>,
  ] : step === 0 ? [
    <Button key="cancel" onClick={onClose}>取消</Button>,
    <Button key="quick" loading={busy} onClick={() => void submit(true)}>导入</Button>,
    <Button key="next" type="primary" disabled={!scan || scanning || busy} onClick={() => { if (name.trim()) setStep(1); else setTried(true) }}>下一步</Button>,
  ] : [
    <Button key="back" disabled={busy} onClick={() => { setError(undefined); setStep(step - 1) }}>上一步</Button>,
    step === 1
      ? <Button key="next" type="primary" disabled={!ready} onClick={() => setStep(2)}>下一步</Button>
      : <Button key="import" type="primary" loading={busy} disabled={!ready} onClick={() => void submit(false)}>确认导入</Button>,
  ]

  return (
    <Modal title="导入项目" open={open} onCancel={onClose} footer={footer} width={720} destroyOnHidden>
      <div className="stack">
        {!done && (
          <ol className="ob-steps" aria-label="导入步骤">
            {STEPS.map((label, i) => <li key={label} className={i === step ? 'on' : i < step ? 'past' : ''} aria-current={i === step ? 'step' : undefined}><span>{i + 1}</span>{label}</li>)}
          </ol>
        )}
        {error && <Alert type="error" showIcon title={error} />}

        {!done && step === 0 && <>
          <div>
            <label htmlFor="ob-name" className="wb-subhead">名称</label>
            <Input id="ob-name" maxLength={40} value={name} status={tried && !name.trim() ? 'error' : undefined} onChange={(e) => setName(e.target.value)} placeholder="扫描后自动填写" />
            {tried && !name.trim() && <div className="ob-error" role="alert">请填写名称</div>}
          </div>
          <div>
            <label htmlFor="ob-path" className="wb-subhead">目录</label>
            <Input id="ob-path" className="mono" value={path} status={tried && !path.trim() ? 'error' : undefined} onChange={(e) => changePath(e.target.value)}
              onPressEnter={() => void probe()} placeholder="/Users/you/project/name" />
            {tried && !path.trim() && <div className="ob-error" role="alert">请填写位置</div>}
          </div>
          <div className="between" style={{ justifyContent: 'flex-start' }}>
            <Button icon={<SearchOutlined />} loading={scanning} onClick={() => void probe()}>扫描技术栈</Button>
            {tauri() && <Button icon={<FolderOpenOutlined />} onClick={() => act(async () => {
              const picked = await pickFolder()
              if (picked) { changePath(picked); fillName(picked.split('/').pop() ?? '') }
            })}>选择文件夹</Button>}
          </div>
          <div className="muted">扫描和导入只读取文件，不运行项目里的任何脚本。「下一步」选择交付形态；「导入」跳过选择，用平台推荐的形态直接导入。</div>
          {scan && (
            <section className="ob-panel" aria-label="扫描结果">
              <div className="marks ob-wrap">{scan.stacks.length ? scan.stacks.map((s) => <Mark key={s} tone="accent">{s}</Mark>) : <span className="muted">没有识别出技术栈</span>}</div>
              <div className="meta">
                <span>测试文件 {scan.testFilesFound} 个</span>
                <span>分支 {scan.branch}</span>
                {scan.dirtyFiles > 0 && <span>{scan.dirtyFiles} 个未提交改动不会带入</span>}
                <span>任务前缀 {scan.prefix}</span>
              </div>
              <div>推荐交付形态：<strong>{DELIVERY[scan.recommendedMode]?.label ?? scan.recommendedMode}</strong><div className="muted">{scan.modeReason}</div></div>
              {scan.warnings.length > 0 && <Alert type="warning" showIcon title={<ul className="missing">{scan.warnings.map((w) => <li key={w}>{w}</li>)}</ul>} />}
            </section>
          )}
        </>}

        {!done && step === 1 && scan && mode && <>
          <fieldset className="ob-modes">
            <legend className="wb-subhead">交付形态</legend>
            {DELIVERY_MODES.map((m) => {
              const info = scan.modes.find((x) => x.id === m)
              return (
                <label key={m} className={`ob-mode${mode === m ? ' on' : ''}`}>
                  <span className="between nowrap">
                    <span><input type="radio" name="delivery-mode" value={m} checked={mode === m} onChange={() => choose(m)} /> <strong>{info?.label ?? DELIVERY[m].label}</strong></span>
                    {scan.recommendedMode === m && <Mark tone="ok">推荐</Mark>}
                  </span>
                  <span className="muted">{info?.summary ?? DELIVERY[m].summary}</span>
                </label>
              )
            })}
          </fieldset>
          {FIELDS[mode].map(({ key, label, placeholder }) => (
            <div key={key}>
              <label htmlFor={`ob-${key}`} className="wb-subhead">{label}（可选）</label>
              <Input id={`ob-${key}`} className="mono" value={params[key] ?? ''} placeholder={placeholder} onChange={(e) => setParams({ ...params, [key]: e.target.value })} />
            </div>
          ))}
          <section className="ob-panel" aria-label="配置预览">
            <div className="wb-subhead">将生成的验证步骤</div>
            {preview?.mode === mode ? <>
              {preview.result.verify.length
                ? <ul className="plain">{preview.result.verify.map((v) => <li key={v.name}>{v.name} <code className="mono muted">{verifyText(v)}</code></li>)}</ul>
                : <span className="muted">没有识别出验证步骤，导入后请在配置里补充</span>}
              {preview.result.services.length > 0 && <div className="muted">服务：{preview.result.services.join('、')}</div>}
              {preview.result.warnings.length > 0 && <Alert type="warning" showIcon title={<ul className="missing">{preview.result.warnings.map((w) => <li key={w}>{w}</li>)}</ul>} />}
              <details>
                <summary>预览 project.yaml 草案</summary>
                <pre className="log" tabIndex={0} aria-label="project.yaml 草案">{preview.result.draftYaml}</pre>
                {FIELDS[mode].length > 0 && <div className="muted">上面的可选参数在导入时写入，预览里不包含。</div>}
              </details>
            </> : scanning ? <span className="muted">正在更新预览…</span>
              : <Button size="small" onClick={() => void probe(mode)}>重新生成预览</Button>}
          </section>
        </>}

        {!done && step === 2 && mode && <>
          <Descriptions column={1} size="small" items={[
            { key: 'n', label: '名称', children: name.trim() },
            { key: 'p', label: '目录', children: <span className="mono">{path.trim()}</span> },
            { key: 'm', label: '交付形态', children: DELIVERY[mode].label },
            ...FIELDS[mode].filter(({ key }) => params[key]?.trim()).map(({ key, label }) => ({ key, label, children: <span className="mono">{params[key]!.trim()}</span> })),
            { key: 'v', label: '验证步骤', children: preview?.result.verify.map((v) => v.name).join('、') || '待补充' },
          ]} />
          <Alert type="info" showIcon title="导入后项目处于「未确认信任」状态，核对配置并确认信任后才能派工。" />
        </>}

        {done && (
          <Result status="success" title={done.existing ? '这个位置已经导入过' : `已导入：${name.trim()}`}
            subTitle={done.existing ? '没有重复导入，可以直接打开它的配置。' : '下一步核对配置并确认信任，之后才能派工。'} />
        )}
      </div>
    </Modal>
  )
}
