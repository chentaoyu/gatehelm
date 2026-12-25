import { useSyncExternalStore } from 'react'
import * as seed from './data'
import { createLive } from './live'
import { RELEASE_STEPS, VERIFY_STEPS, missingForVerify, type Run, type StepState } from './pipeline'
import { log as logFile, report, runs as seedRuns } from './runs'
import { DELIVERY, DELIVERY_MODES, missingForClose, missingForDispatch, missingForRelease, type Checkpoint, type Decision, type DoctorCheck, type Environment, type Lease, type LogEvent, type Milestone, type ModelCatalogState, type PoolPolicy, type Project, type Quota, type Release, type Scorecard, type Task, type DeliveryMode, type ImportOptions, type ImportResult, type ProbeResult, type SaveConfigResult, type ScaffoldInfo, type ScaffoldRunResult, type ValidateResult, type VerifyStep } from './model'

export interface State {
  projects: Project[]; tasks: Task[]; events: LogEvent[]; decisions: Decision[]; milestones: Milestone[]
  environments: Environment[]; releases: Release[]; runs: Run[]; quota: Quota
  poolPolicies?: PoolPolicy[]; leases?: Lease[]; checkpoints?: Checkpoint[]; doctorChecks?: DoctorCheck[]; scorecard?: Scorecard; models?: ModelCatalogState
}
export interface View extends State { connected: boolean; syncedAt: number; project: string }

// ---------- 原型模式的项目扫描与配置示例。真实数据由后台扫描得出 ----------

const SEED_MODE: Record<string, DeliveryMode> = { 'demo-report': 'docker_compose', 'demo-ui': 'package_release', 'demo-new': 'merge_only' }
const SAMPLE_RECOMMENDED: DeliveryMode = 'docker_compose'
const SAMPLE_REASON = '发现 compose.yaml，推荐用 Docker Compose 交付。'

function sampleVerify(mode: DeliveryMode): VerifyStep[] {
  const base: VerifyStep[] = [{ name: '卫生检查', use: 'hygiene' }, { name: '单元测试', cmd: ['pnpm', 'test'] }]
  if (mode === 'docker_compose') return [...base, { name: '镜像构建', cmd: ['docker', 'compose', 'build'] }]
  if (mode === 'kubernetes') return [...base, { name: '清单校验', cmd: ['kubectl', 'apply', '--dry-run=client', '-f', 'deploy/'] }]
  if (mode === 'package_release') return [...base, { name: '打包检查', cmd: ['pnpm', 'pack', '--dry-run'] }]
  return base
}

function sampleYaml(id: string, name: string, mode: DeliveryMode, o: ImportOptions = {}): string {
  const q = JSON.stringify
  const steps = sampleVerify(mode).map((v) => `  - { name: ${v.name}, ${v.use ? `use: ${v.use}` : `cmd: [${v.cmd!.map((x) => q(x)).join(', ')}]`} }`)
  const env = mode === 'merge_only' ? [] : ['environments:', '  prod:', '    name: 本机', `    use: ${mode === 'docker_compose' ? 'docker' : mode === 'kubernetes' ? 'kubernetes' : 'command'}`,
    ...(o.env_url ? [`    url: ${q(o.env_url)}`] : []),
    ...(o.service_cmd ? [`    deploy: [bash, -c, ${q(o.service_cmd)}]`] : []),
    ...(o.release_cmd ? [`    deploy: [bash, -c, ${q(o.release_cmd)}]`] : [])]
  return ['# 示例草案（原型模式生成，非真实扫描结果）', `id: ${id}`, `name: ${q(name)}`, `delivery_mode: ${mode}`, 'tests: project', 'test_files: ["tests/**"]', 'verify:', ...steps, ...env, ''].join('\n')
}

/** 取某个顶层键下面缩进的内容 */
const block = (yaml: string, key: string) => yaml.split(new RegExp(`^${key}:[ \\t]*$`, 'm'))[1]?.split(/^\S/m)[0] ?? ''
const yamlMode = (yaml: string): DeliveryMode | undefined => DELIVERY_MODES.find((m) => m === /^delivery_mode:\s*(\w+)/m.exec(yaml)?.[1])

function sampleProbe(path: string, deliveryMode?: DeliveryMode): ProbeResult {
  const name = path.replace(/\/+$/, '').split('/').pop() || '新项目'
  const id = name.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '') || 'sample'
  const mode = deliveryMode ?? SAMPLE_RECOMMENDED
  return {
    ok: true, path, name, id, prefix: id.slice(0, 3).toUpperCase(), branch: 'main', dirtyFiles: 0, testFilesFound: 12,
    stacks: ['Node · pnpm', 'Python · uv', 'Docker Compose'], recommendedMode: SAMPLE_RECOMMENDED, modeReason: SAMPLE_REASON,
    modes: DELIVERY_MODES.map((m) => ({ id: m, label: DELIVERY[m].label, summary: DELIVERY[m].summary, recommended: m === SAMPLE_RECOMMENDED })),
    verify: sampleVerify(mode), services: mode === 'merge_only' ? [] : ['api', 'web'], draftYaml: sampleYaml(id, name, mode),
    warnings: ['原型模式：扫描结果是内置示例，没有读取本机目录。'],
  }
}

/** 模拟后台：server 是真实状态，view 是界面看到的状态。断线时 view 停住，重连后补齐。 */
export function createStore() {
  let server: State = structuredClone({ projects: seed.projects, tasks: seed.tasks, events: seed.events, decisions: seed.decisions, milestones: seed.milestones, environments: seed.environments, releases: seed.releases, runs: seedRuns, quota: seed.quota })
  server.projects = server.projects.map((p) => (SEED_MODE[p.id] ? { ...p, deliveryMode: SEED_MODE[p.id], configYaml: sampleYaml(p.id, p.name, SEED_MODE[p.id]) } : p))
  let view: View = { ...server, connected: true, syncedAt: Date.now(), project: 'all' }
  const listeners = new Set<() => void>()
  const publish = () => {
    if (view.connected) view = { ...view, ...server, syncedAt: Date.now() }
    listeners.forEach((f) => f())
  }
  const log = (e: Omit<LogEvent, 'seq' | 'time'>) => {
    server = { ...server, events: [...server.events, { ...e, seq: server.events.length + 1, time: Date.now() }] }
  }
  const patch = (id: string, f: (t: Task) => Partial<Task>) => {
    server = { ...server, tasks: server.tasks.map((t) => (t.id === id ? { ...t, ...f(t), updatedAt: Date.now() } : t)) }
  }
  const find = (id: string) => server.tasks.find((t) => t.id === id)
  const start = (id: string): string[] => {
    const t = find(id)
    if (!t || t.status !== 'ready') return ['任务不在就绪状态']
    const missing = missingForDispatch(t, server.tasks, server.projects.find((p) => p.id === t.project))
    if (missing.length) {
      log({ project: t.project, task: id, category: '管理', source: 'observed', actor: '门禁', text: `拒绝派工：${missing.join('；')}` })
      return missing
    }
    const dispatch = `D-${50 + server.tasks.flatMap((x) => x.dispatches).length}`
    patch(id, (x) => ({ status: 'running', dispatches: [...x.dispatches, { id: dispatch, kind: '实现', tool: 'Claude', model: '示例模型 B', family: 'claude', state: 'running', action: '正在读取项目规范', startedAt: Date.now(), lastBeat: Date.now(), minutes: 0 }] }))
    // 派工后，同一任务的派工审批不再等待答复
    server = { ...server, decisions: server.decisions.map((d) => (d.task === id && !d.answer && d.options.includes('批准派工') ? { ...d, answer: '批准派工' } : d)) }
    log({ project: t.project, task: id, category: 'Worker', source: 'observed', actor: '平台', text: `派工 ${dispatch} 已启动，独立工作树已建立` })
    return []
  }
  const patchRelease = (id: string, change: Partial<Release>) => {
    server = { ...server, releases: server.releases.map((r) => (r.id === id ? { ...r, ...change, updatedAt: Date.now() } : r)) }
  }
  const patchEnv = (id: string, change: Partial<Environment>) => {
    server = { ...server, environments: server.environments.map((e) => (e.id === id ? { ...e, ...change } : e)) }
  }
  const patchRun = (id: string, f: (r: Run) => Partial<Run>) => {
    server = { ...server, runs: server.runs.map((r) => (r.id === id ? { ...r, ...f(r) } : r)) }
  }
  const setSteps = (id: string, states: StepState[], status: Run['status']) =>
    patchRun(id, (r) => ({ status, steps: r.steps.map((s, i) => ({ ...s, state: states[i] ?? s.state })) }))
  const releaseRun = (release: string) => server.runs.find((r) => r.release === release)
  /** 模拟验证流水线：每次前进两步，全部完成后写入结果 */
  const advanceRuns = () => {
    for (const run of server.runs.filter((r) => r.kind === '验证' && r.status === '运行中')) {
      const done = run.steps.filter((s) => s.state === 'pass').length + 2
      if (done < run.steps.length) { patchRun(run.id, (r) => ({ steps: r.steps.map((s, i) => ({ ...s, state: i < done ? 'pass' : i === done ? 'running' : 'pending', seconds: i < done ? s.seconds ?? 6 + i * 4 : undefined })) })); continue }
      patchRun(run.id, (r) => ({
        status: '通过', steps: r.steps.map((s, i) => ({ ...s, state: 'pass', seconds: s.seconds ?? 6 + i * 4 })), tests: { total: 31, passed: 31, failed: 0, skipped: 0 },
        artifacts: [logFile(`${r.id}-L`, '完整日志', '31 项通过，0 项失败', 288_000), report(`${r.id}-R`, 940_000)],
      }))
      if (run.task) patch(run.task, () => ({ verified: { run: run.id, commit: run.commit } }))
      log({ project: run.project, task: run.task, category: '任务', source: 'observed', actor: '流水线', text: `${run.id} 通过，31 项测试，0 项失败` })
    }
  }
  /** 模拟部署进度：部署中 → 观察中 → 已上线 */
  const advance = () => {
    for (const r of server.releases) {
      const say = (text: string) => log({ project: r.project, category: '系统', source: 'observed', actor: '平台', text: `${r.id} ${text}` })
      if (r.status === '部署中') {
        patchRelease(r.id, { status: '观察中' })
        if (releaseRun(r.id)) setSteps(releaseRun(r.id)!.id, RELEASE_STEPS.map((_, i) => (i < 6 ? 'pass' : 'running')), '运行中')
        patchEnv(r.env, { version: r.version, commit: r.commit, deployedAt: Date.now(), health: '检查中' })
        say(`${r.version} 已部署，开始健康检查`)
      } else if (r.status === '观察中') {
        patchRelease(r.id, { status: '已上线' })
        if (releaseRun(r.id)) setSteps(releaseRun(r.id)!.id, RELEASE_STEPS.map(() => 'pass'), '通过')
        patchEnv(r.env, { health: '正常' })
        say(`${r.version} 健康检查通过，已上线`)
      }
    }
  }
  const online = () => { if (!view.connected) throw new Error('连接已断开，恢复后才能操作') }
  const project = (id: string): Project => {
    const p = server.projects.find((x) => x.id === id)
    if (!p) throw new Error('没有这个项目')
    return p
  }
  const writeConfig = (id: string, yaml: string, how: string): DeliveryMode => {
    const p = project(id)
    const deliveryMode = yamlMode(yaml) ?? p.deliveryMode ?? 'merge_only'
    const configError = block(yaml, 'verify').trim() ? undefined : '项目配置没有验证步骤'
    server = { ...server, projects: server.projects.map((x) => (x.id === id ? { ...x, configYaml: yaml, deliveryMode, configError, trusted: false } : x)) }
    log({ project: id, category: '管理', source: 'user', actor: '你', text: `${how}，等待确认信任` })
    publish()
    return deliveryMode
  }

  return {
    get: () => view,
    subscribe: (f: () => void) => { listeners.add(f); return () => { listeners.delete(f) } },
    selectProject(project: string) { view = { ...view, project }; publish() },
    setConnected(connected: boolean) { view = { ...view, connected }; publish() },
    refresh(): void | Promise<void> { view = { ...view, syncedAt: Date.now() }; publish() },

    close(id: string): string[] {
      online()
      const t = find(id)
      if (!t || t.status !== 'accept') return ['任务不在待验收状态']
      const missing = missingForClose(t)
      if (missing.length) log({ project: t.project, task: id, category: '管理', source: 'observed', actor: '门禁', text: `拒绝关闭：缺少 ${missing.length} 项` })
      else {
        patch(id, () => ({ status: 'done' }))
        log({ project: t.project, task: id, category: '管理', source: 'user', actor: '你', text: '验收通过，任务已关闭' })
      }
      publish()
      return missing
    },
    sendBack(id: string, reason: string) {
      online()
      const t = find(id)
      if (!t || (t.status !== 'accept' && t.status !== 'review')) throw new Error('当前状态不能退回')
      if (!reason.trim()) throw new Error('请填写退回原因')
      patch(id, () => ({ status: 'ready' }))
      log({ project: t.project, task: id, category: '管理', source: 'user', actor: '你', text: `退回返修：${reason.trim()}` })
      publish()
    },
    dispatch(id: string): string[] {
      online()
      const missing = start(id)
      publish()
      return missing
    },
    /** 调整就绪任务的优先级：把 id 放到就绪列第 index 位 */
    prioritize(id: string, order: string[]) {
      online()
      const t = find(id)
      if (!t || t.status !== 'ready') throw new Error('只有就绪任务可以调整优先级')
      const rank = new Map(order.map((x, i) => [x, i]))
      const sorted = server.tasks.filter((x) => rank.has(x.id)).sort((a, b) => rank.get(a.id)! - rank.get(b.id)!)
      let i = 0
      server = { ...server, tasks: server.tasks.map((x) => (rank.has(x.id) ? sorted[i++] : x)) }
      log({ project: t.project, task: id, category: '管理', source: 'user', actor: '你', text: `就绪优先级调整为第 ${rank.get(id)! + 1} 位` })
      publish()
    },
    deploy(id: string): string[] {
      online()
      const r = server.releases.find((x) => x.id === id)
      if (!r || r.status !== '准备中') return ['这次部署不在准备状态']
      const missing = missingForRelease(r, server.tasks, server.releases)
      if (missing.length) log({ project: r.project, category: '管理', source: 'observed', actor: '门禁', text: `拒绝部署 ${r.id}：缺少 ${missing.length} 项` })
      else {
        patchRelease(id, { status: '部署中' })
        if (releaseRun(id)) setSteps(releaseRun(id)!.id, ['pass', 'pass', 'pass', 'pass', 'pass', 'running', 'pending'], '运行中')
        log({ project: r.project, category: '管理', source: 'user', actor: '你', text: `批准部署 ${r.id}：${r.version}` })
      }
      publish()
      return missing
    },
    /** 启动验证流水线。同一提交已经通过时直接复用，不重跑。 */
    verify(id: string): { missing: string[]; run?: string; reused?: boolean } {
      online()
      const t = find(id)
      if (!t) return { missing: ['没有这个任务'] }
      const missing = missingForVerify(t)
      if (missing.length) return { missing }
      const same = server.runs.find((r) => r.task === id && r.kind === '验证' && r.commit === t.delivery!.commit && (r.status === '通过' || r.status === '运行中'))
      if (same) {
        log({ project: t.project, task: id, category: '任务', source: 'observed', actor: '流水线', text: `提交 ${same.commit} 没有变化，复用 ${same.id}` })
        publish()
        return { missing: [], run: same.id, reused: true }
      }
      const run = `RUN-${Math.max(...server.runs.map((r) => Number(r.id.slice(4)))) + 1}`
      server = { ...server, runs: [{ id: run, project: t.project, kind: '验证', task: id, commit: t.delivery!.commit, trigger: '你', status: '运行中', startedAt: Date.now(), steps: VERIFY_STEPS.map((name, i) => ({ name, state: i ? 'pending' : 'running' })), artifacts: [] }, ...server.runs] }
      log({ project: t.project, task: id, category: '任务', source: 'user', actor: '你', text: `启动 ${run}，提交 ${t.delivery!.commit}` })
      publish()
      return { missing: [], run }
    },
    rollback(id: string, reason: string) {
      online()
      const r = server.releases.find((x) => x.id === id)
      const env = server.environments.find((e) => e.id === r?.env)
      if (!r || !env || (r.status !== '已上线' && r.status !== '观察中') || env.version !== r.version) throw new Error('只能退回当前运行的版本')
      if (!r.rollbackTo) throw new Error('没有可退回的版本')
      if (!reason.trim()) throw new Error('请填写退回原因')
      patchRelease(id, { status: '已回退' })
      if (releaseRun(id)) patchRun(releaseRun(id)!.id, () => ({ status: '已回退' }))
      patchEnv(env.id, { ...r.rollbackTo, deployedAt: Date.now(), health: '正常' })
      log({ project: r.project, category: '管理', source: 'user', actor: '你', text: `${env.name}环境从 ${r.version} 退回 ${r.rollbackTo.version}：${reason.trim()}` })
      publish()
    },
    importProject(name: string, path: string, options: ImportOptions = {}): ImportResult | Promise<ImportResult> {
      online()
      if (!name.trim() || !path.trim()) throw new Error('请填写名称和位置')
      if (server.projects.some((p) => p.path === path.trim())) throw new Error('这个位置已经导入过')
      const id = `import-${server.projects.length + 1}`
      const deliveryMode = options.delivery_mode ?? SAMPLE_RECOMMENDED
      server = { ...server, projects: [...server.projects, { id, name: name.trim(), path: path.trim(), branch: 'main', trusted: false, mode: '手动', paused: false, deliveryMode, configYaml: sampleYaml(id, name.trim(), deliveryMode, options) }] }
      log({ project: id, category: '管理', source: 'user', actor: '你', text: `导入项目 ${name.trim()}，等待确认信任` })
      publish()
      return { project: id }
    },
    probeProject(path: string, deliveryMode?: DeliveryMode): ProbeResult | Promise<ProbeResult> {
      online()
      if (!path.trim()) throw new Error('请填写目录')
      return sampleProbe(path.trim(), deliveryMode)
    },
    projectScaffold(id: string): ScaffoldInfo | Promise<ScaffoldInfo> {
      const p = project(id)
      const configPath = `projects/${p.id}/project.yaml`
      return {
        project: p.id, name: p.name, path: p.path, configPath, deliveryMode: p.deliveryMode ?? 'merge_only',
        recommendedMode: SAMPLE_RECOMMENDED, modeReason: SAMPLE_REASON, stacks: ['Node · pnpm', 'Python · uv', 'Docker Compose'],
        prompt: `请阅读仓库 ${p.path} 的 README、依赖清单和部署文件，起草 ${configPath}：\n1. 写明验证步骤（verify），命令必须是仓库里真实存在的；\n2. 按交付形态补充 services 与 environments，不写任何密钥；\n3. 写完运行校验命令，只改这一个文件，确认信任由用户完成。`,
        cliCommand: `ap project scaffold ${p.id}`, validateCommand: `ap project validate ${p.id}`,
        availableAgents: [
          { id: 'claude', name: 'Claude Code', installed: true, bin: '/usr/local/bin/claude' },
          { id: 'codex', name: 'Codex', installed: true, bin: '/usr/local/bin/codex' },
          { id: 'opencode', name: 'OpenCode', installed: false, bin: null },
          { id: 'gemini', name: 'Gemini CLI', installed: false, bin: null },
        ],
      }
    },
    validateProject(id: string): ValidateResult | Promise<ValidateResult> {
      online()
      const p = project(id)
      const yaml = p.configYaml ?? ''
      const verifySteps = [...block(yaml, 'verify').matchAll(/name:\s*([^,}\n]+)/g)].map((m) => m[1].trim())
      if (!verifySteps.length) throw new Error('项目配置没有验证步骤')
      return {
        ok: true, project: id, deliveryMode: p.deliveryMode ?? 'merge_only', verifySteps, configHash: 'sample',
        environments: [...block(yaml, 'environments').matchAll(/^ {2}([\w-]+):/gm)].map((m) => m[1]),
        warnings: yaml.includes('待填写') ? ['验证命令还没有填写'] : [],
      }
    },
    saveProjectConfig(id: string, yaml: string): SaveConfigResult | Promise<SaveConfigResult> {
      online()
      if (!yaml.trim()) throw new Error('配置内容不能为空')
      const deliveryMode = writeConfig(id, yaml, '保存配置草案')
      return { ok: true, project: id, deliveryMode, configHash: 'sample', trusted: false }
    },
    runScaffold(id: string, agent: string, deliveryMode?: DeliveryMode, notes?: string): ScaffoldRunResult | Promise<ScaffoldRunResult> {
      online()
      const p = project(id)
      const mode = deliveryMode ?? p.deliveryMode ?? SAMPLE_RECOMMENDED
      const yaml = sampleYaml(p.id, p.name, mode) + (notes?.trim() ? `# 补充要求：${notes.trim().replace(/\n+/g, ' ')}\n` : '')
      writeConfig(id, yaml, `${agent} 起草配置`)
      return { ok: true, project: id, agent, deliveryMode: mode, yaml, configHash: 'sample', trusted: false, warnings: ['原型模式：示例草案，没有真的调用 Agent。'] }
    },
    trust(id: string, testCommand: string) {
      online()
      if (!testCommand.trim()) throw new Error('请填写测试命令')
      server = { ...server, projects: server.projects.map((p) => (p.id === id ? { ...p, trusted: true, testCommand: testCommand.trim() } : p)) }
      log({ project: id, category: '管理', source: 'user', actor: '你', text: `确认信任，测试命令为 ${testCommand.trim()}` })
      publish()
    },
    archive(id: string) {
      online()
      const t = find(id)
      if (!t || t.status !== 'done') throw new Error('只有已完成的任务可以归档')
      patch(id, () => ({ status: 'archived' }))
      log({ project: t.project, task: id, category: '管理', source: 'user', actor: '你', text: '任务已归档' })
      publish()
    },
    answer(id: string, answer: string) {
      online()
      const d = server.decisions.find((x) => x.id === id)
      if (!d || d.answer) throw new Error('这个问题已经处理')
      const target = answer === '批准派工' && d.task ? find(d.task) : undefined
      const missing = target ? missingForDispatch(target, server.tasks, server.projects.find((p) => p.id === d.project)) : []
      if (missing.length) throw new Error(`还不能派工：${missing.join('；')}`)
      server = { ...server, decisions: server.decisions.map((x) => (x.id === id ? { ...x, answer } : x)) }
      log({ project: d.project, task: d.task, category: '管理', source: 'user', actor: '你', text: `${d.question} → ${answer}` })
      if (answer === '批准派工' && d.task) start(d.task)
      publish()
    },
    togglePause(id: string) {
      online()
      const p = server.projects.find((x) => x.id === id)
      if (!p) return
      server = { ...server, projects: server.projects.map((x) => (x.id === id ? { ...x, paused: !x.paused } : x)) }
      log({ project: id, category: '管理', source: 'user', actor: '你', text: p.paused ? '恢复派工' : '暂停新派工，执行中的 Worker 不受影响' })
      publish()
    },
    togglePoolPause(pool: string, paused: boolean) {
      online()
      const cur = server.poolPolicies ?? []
      server = { ...server, poolPolicies: cur.map((x) => (x.pool === pool ? { ...x, paused: !paused, available: paused } : x)) }
      log({ project: '_platform', category: '管理', source: 'user', actor: '你', text: paused ? `恢复额度池 ${pool}` : `暂停额度池 ${pool}` })
      publish()
    },
    releaseLease(project: string) {
      online()
      server = { ...server, leases: (server.leases ?? []).filter((l) => l.project !== project) }
      log({ project, category: '管理', source: 'user', actor: '你', text: '释放主控租约' })
      publish()
    },
    refreshModels() {
      online()
      log({ project: '_platform', category: '管理', source: 'user', actor: '你', text: '刷新模型库' })
      publish()
    },
    toggleModelDisabled(model: string, disabled: boolean, agent?: string) {
      online()
      if (server.models) {
        server = {
          ...server,
          models: {
            ...server.models,
            items: server.models.items.map((x) => (x.model === model && (!agent || x.agent === agent) ? { ...x, disabled } : x)),
          },
        }
      }
      publish()
    },
    integrateTopic(topic: string) {
      online()
      const m = server.milestones.find((x) => x.id === topic)
      if (!m) throw new Error('未找到需求主题')
      const nowMs = Date.now()
      const own = server.tasks.filter((t) => t.milestone === topic && t.status !== 'cancelled')
      const int = {
        id: `INT-${(m.integrations?.length ?? 0) + 1}`, topic, project: m.project, baseCommit: '91d00fe', commit: 'c916cbf',
        tasks: own.map((t) => t.id), branches: own.map((t) => t.delivery?.branch ?? `ap/${t.id}`), run: 'RUN-51',
        status: '待合入' as const, conflicts: [], createdAt: nowMs, updatedAt: nowMs,
      }
      server = { ...server, milestones: server.milestones.map((x) => (x.id === topic ? { ...x, integration: int, integrations: [int, ...(x.integrations ?? [])] } : x)) }
      log({ project: m.project, category: '管理', source: 'user', actor: '你', text: `${int.id}（${topic}）集成验证通过，待合入主线` })
      publish()
    },
    mergeTopic(topic: string, autoDeploy = true) {
      online()
      const m = server.milestones.find((x) => x.id === topic)
      if (!m?.integration || m.integration.status !== '待合入') throw new Error('当前没有待合入的集成提交')
      const nowMs = Date.now()
      const merged = { ...m.integration, status: '已合入' as const, mergedBy: '你', mergedAt: nowMs, updatedAt: nowMs }
      server = {
        ...server,
        milestones: server.milestones.map((x) => (x.id === topic ? { ...x, integration: merged, integrations: [merged, ...(x.integrations ?? []).slice(1)] } : x)),
        tasks: server.tasks.map((t) => (t.milestone === topic && t.delivery ? { ...t, delivery: { ...t.delivery, merged: true } } : t)),
      }
      log({ project: m.project, category: '管理', source: 'user', actor: '你', text: `${merged.id}（${topic}）已合入主线${autoDeploy ? '，进入分级部署流程' : ''}` })
      publish()
    },
    toggleTopicAutoDeploy(topic: string, autoDeploy: boolean) {
      online()
      server = { ...server, milestones: server.milestones.map((x) => (x.id === topic ? { ...x, autoDeploy } : x)) }
      publish()
    },
    cancelRelease(id: string) {
      online()
      patchRelease(id, { status: '已取消' })
      publish()
    },
    /** 模拟 Worker 心跳和进展 */
    tick(n: number) {
      const steps = [
        ['RP-12', 'claimed', 'Worker D-41', '空日报会显示提示，准备运行检查'],
        ['UI-07', 'claimed', 'Worker D-22', '已记录打开前的焦点位置'],
        ['RP-12', 'observed', '平台', '检查 export-empty 通过，退出码 0'],
        ['UI-07', 'observed', '平台', '提交 4d18c02，改动 2 个文件，均在允许范围内'],
      ] as const
      const s = steps[n]
      advance()
      advanceRuns()
      server = { ...server, tasks: server.tasks.map((t) => ({ ...t, dispatches: t.dispatches.map((d) => (d.state === 'running' ? { ...d, lastBeat: Date.now() } : d)) })) }
      if (s) {
        const [id, source, actor, text] = s
        const t = find(id)!
        log({ project: t.project, task: id, category: source === 'claimed' ? 'Worker' : '任务', source, actor, text })
        if (n === 2) patch(id, (x) => ({
          criteria: x.criteria.map((c, i) => (i === 2 ? { ...c, state: 'pass', evidence: 'EV-33' } : c)),
          evidence: [...x.evidence, { id: 'EV-33', command: 'pnpm test export-empty', exitCode: 0, commit: 'c4470de', seconds: 8 }],
        }))
      }
      publish()
    },
  }
}

export type Sample = ReturnType<typeof createStore>
export let store: Sample = createStore()
export let live = false
/** 由平台服务打开时使用真实数据；单独打开原型时没有后台，继续用示例数据 */
export async function connect() {
  const r = await fetch('/api/state').catch(() => undefined)
  if (!r?.ok || !r.headers.get('content-type')?.includes('json')) return
  store = createLive(await r.json() as State)
  live = true
}
export const useStore = () => useSyncExternalStore(store.subscribe, store.get)
export function useScoped() {
  const v = useStore()
  const inScope = (p: string) => v.project === 'all' || v.project === p
  return {
    ...v,
    projects: v.projects.filter((p) => inScope(p.id)),
    tasks: v.tasks.filter((t) => inScope(t.project)),
    events: v.events.filter((e) => inScope(e.project)),
    decisions: v.decisions.filter((d) => inScope(d.project)),
    milestones: v.milestones.filter((m) => inScope(m.project)),
    environments: v.environments.filter((e) => inScope(e.project)),
    releases: v.releases.filter((r) => inScope(r.project)),
    runs: v.runs.filter((r) => inScope(r.project)),
    checkpoints: (v.checkpoints ?? []).filter((c) => inScope(c.project)),
    allProjects: v.projects,
  }
}
