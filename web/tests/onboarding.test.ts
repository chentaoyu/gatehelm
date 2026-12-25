import { afterEach, describe, expect, it, vi } from 'vitest'
import { createLive, errorText } from '../src/live'
import { DELIVERY, DELIVERY_MODES, type DeliveryMode, type Environment, type Milestone, type Release, type Task } from '../src/model'
import { buildTopicPipelineGraph, isMergeDelivery, mergeDelivered } from '../src/pipeline-graph'
import { specPolicy } from '../src/pipeline-inspector'
import { createStore, type State } from '../src/store'

const topic = (patch: Partial<Milestone> = {}): Milestone => ({ id: 'LIB-T1', project: 'lib', name: '纯库改动', goal: '改一处', target: 0, planned: 1, exit: [], ...patch })
const task = (id: string, patch: Partial<Task> = {}): Task => ({
  id, project: 'lib', milestone: 'LIB-T1', title: `任务 ${id}`, status: 'done', risk: 'low', goal: id, nonGoals: '无', scope: ['src/**'], updatedAt: 1,
  criteria: [], dispatches: [], findings: [], evidence: [], delivery: { branch: `ap/${id}`, commit: 'abc1234', files: 1, merged: true, summary: id }, ...patch,
})
const release: Release = { id: 'REL-1', project: 'lib', env: 'lib/prod', version: 'v1.0.0', commit: 'abc1234', tasks: ['LIB-1'], status: '已上线', checks: [], updatedAt: 1 }
const prod: Environment = { id: 'lib/prod', project: 'lib', name: '生产', production: true, url: '', version: 'v1.0.0', commit: 'abc1234', deployedAt: 1, health: '正常' }
const DOWNSTREAM = ['build', 'gate', 'prod', 'undo']

describe('纯代码合并交付：三阶段画布', () => {
  it('没有目标环境和发布记录时只构建三个阶段，连线不指向不存在的节点', () => {
    const g = buildTopicPipelineGraph(topic(), [task('LIB-1'), task('LIB-2', { dependsOn: ['LIB-1'] })], [], [], 'merge_only')
    expect(g.stageCount).toBe(3)
    expect([...new Set(g.nodes.map((n) => n.stage))].sort()).toEqual([1, 2, 3])
    expect(g.nodes.map((n) => n.id)).not.toEqual(expect.arrayContaining(DOWNSTREAM))
    const ids = new Set(g.nodes.map((n) => n.id))
    for (const e of g.edges) expect([ids.has(e.source), ids.has(e.target)]).toEqual([true, true])
    expect(g.riskPolicy).toBe('纯代码合并交付（测试通过合入主线即完成）')
    expect(g.nodes.find((n) => n.id === 'merge')).toMatchObject({ state: 'ok', title: '已合入主线 · 交付完成' })
  })

  it('还没拆任务时同样是三阶段', () => {
    const g = buildTopicPipelineGraph(topic(), [], [], [], 'merge_only')
    expect(g.stageCount).toBe(3)
    expect(g.nodes.map((n) => n.id)).toEqual(['spec', 'task-empty', 'merge'])
  })

  it('集成已合入但还有未关闭的任务时，不宣称交付完成', () => {
    const t = topic({ integration: { id: 'INT-1', topic: 'LIB-T1', project: 'lib', baseCommit: '1111111', commit: '2222222', tasks: ['LIB-1'], branches: [], status: '已合入', conflicts: [], createdAt: 1, updatedAt: 1 } })
    const tasks = [task('LIB-1'), task('LIB-2', { status: 'running', delivery: undefined })]
    const merge = buildTopicPipelineGraph(t, tasks, [], [], 'merge_only').nodes.find((n) => n.id === 'merge')!
    expect(merge.title).toBe('已合入主线')
    expect(mergeDelivered(t, tasks)).toBe(false)
    expect(mergeDelivered(t, [task('LIB-1')])).toBe(true)
  })

  it('待合入时保持原有节点标题，交付也未完成', () => {
    const t = topic({ integration: { id: 'INT-2', topic: 'LIB-T1', project: 'lib', baseCommit: '1111111', commit: '2222222', tasks: ['LIB-1'], branches: [], status: '待合入', conflicts: [], createdAt: 1, updatedAt: 1 } })
    const tasks = [task('LIB-1', { delivery: { branch: 'b', commit: 'c', files: 1, merged: false, summary: '' } })]
    expect(buildTopicPipelineGraph(t, tasks, [], [], 'merge_only').nodes.find((n) => n.id === 'merge')!.title).toBe('待确认合入 main')
    expect(mergeDelivered(t, tasks)).toBe(false)
  })

  const tasks = [task('LIB-1')]
  it.each<[string, Milestone, Release[]]>([
    ['主题写了目标环境', topic({ targetEnv: 'prod' }), []],
    ['有按主题关联的历史发布', topic(), [{ ...release, tasks: [], topics: ['LIB-T1'] }]],
    ['有按任务关联的历史发布', topic(), [release]],
    ['后台记录过部署', topic({ deploy: { state: '已上线', liveTasks: 1, closedTasks: 1, totalTasks: 1, latestRelease: 'REL-9', releases: [] } }), []],
  ])('%s时保留五阶段', (_why, t, releases) => {
    expect(isMergeDelivery(t, tasks, releases, 'merge_only')).toBe(false)
    const g = buildTopicPipelineGraph(t, tasks, releases, [prod], 'merge_only')
    expect(g.stageCount).toBe(5)
    expect(g.nodes.map((n) => n.id)).toEqual(expect.arrayContaining(DOWNSTREAM))
  })

  it('不传形态或传其他形态时与原四参调用结果一致', () => {
    const before = buildTopicPipelineGraph(topic(), tasks, [], [])
    expect(before.stageCount).toBe(5)
    for (const mode of [undefined, ...DELIVERY_MODES.filter((m) => m !== 'merge_only')]) {
      expect(buildTopicPipelineGraph(topic(), tasks, [], [], mode)).toEqual(before)
    }
  })
})

describe('需求节点检视器的交付说明', () => {
  const tasks = [task('LIB-1')]
  const policy = (t: Milestone, envs: Environment[], mode?: DeliveryMode, releases: Release[] = []) => specPolicy(t, tasks, releases, envs, mode)

  it('纯代码合并且没有目标环境时不提部署', () => {
    expect(policy(topic(), [], 'merge_only')).toEqual({ label: '自动集成', text: '纯代码合并交付（无需部署环境）', merging: true })
    expect(policy(topic({ autoDeploy: false }), [], 'merge_only').text).toBe('纯代码合并交付（无需部署环境） · 手动触发集成')
    // 有过发布记录但现在没有任何环境
    expect(policy(topic(), [], 'merge_only', [release]).text).toBe('纯代码合并交付（无需部署环境）')
  })

  it('项目里还有环境时不声称「无需部署环境」，说明与画布一致', () => {
    expect(policy(topic(), [prod], 'merge_only').text).toBe('纯代码合并交付（测试通过合入主线即完成）')
  })

  it('有目标环境、有发布记录或其他交付形态时保持原有说明', () => {
    const cd = { label: '自动部署', text: '纯代码自动部署（CD）', merging: false }
    expect(policy(topic({ targetEnv: 'prod' }), [prod], 'merge_only')).toEqual(cd)
    expect(policy(topic(), [prod], 'merge_only', [release])).toEqual(cd)
    expect(policy(topic(), [prod], 'docker_compose')).toEqual(cd)
    expect(policy(topic(), [prod])).toEqual(cd)
    expect(policy(topic({ autoDeploy: false }), [prod]).text).toBe('仅手动操作')
    expect(policy(topic({ targetEnv: 'gone' }), [], 'merge_only').text).toBe('目标环境「gone」不存在')
  })
})

describe('原型数据源：扫描、导入、配置', () => {
  it('六种交付形态都有中文短标签，扫描结果按所选形态给出验证步骤和草案', async () => {
    expect(DELIVERY_MODES).toHaveLength(6)
    expect(new Set(DELIVERY_MODES.map((m) => DELIVERY[m].short)).size).toBe(6)
    const s = createStore()
    const first = await s.probeProject('/tmp/Sample_Repo/')
    expect(first).toMatchObject({ name: 'Sample_Repo', id: 'sample-repo', recommendedMode: 'docker_compose' })
    expect(first.modes.map((m) => m.id)).toEqual(DELIVERY_MODES)
    for (const mode of DELIVERY_MODES) {
      const r = await s.probeProject('/tmp/Sample_Repo', mode)
      expect(r.draftYaml).toContain(`delivery_mode: ${mode}`)
      expect(r.draftYaml.includes('environments:')).toBe(mode !== 'merge_only')
    }
  })

  it('导入带上交付形态和参数；校验读出步骤与环境', async () => {
    const s = createStore()
    const { project } = await s.importProject('演示', '/tmp/one', { delivery_mode: 'local_service', env_url: 'http://127.0.0.1:8000/health', service_cmd: 'pnpm start' })
    const p = s.get().projects.find((x) => x.id === project)!
    expect(p).toMatchObject({ deliveryMode: 'local_service', trusted: false })
    expect(p.configYaml).toContain('"http://127.0.0.1:8000/health"')
    expect(p.configYaml).toContain('"pnpm start"')
    expect(await s.validateProject(project)).toMatchObject({ verifySteps: ['卫生检查', '单元测试'], environments: ['prod'] })
    expect(() => s.importProject('又一次', '/tmp/one')).toThrow('这个位置已经导入过')
  })

  it('保存草案撤销信任；缺少验证步骤时记录错误且校验拒绝', async () => {
    const s = createStore()
    expect(s.get().projects.find((p) => p.id === 'demo-ui')!.trusted).toBe(true)
    await s.saveProjectConfig('demo-ui', 'id: demo-ui\ndelivery_mode: merge_only\n')
    const p = s.get().projects.find((x) => x.id === 'demo-ui')!
    expect(p).toMatchObject({ trusted: false, deliveryMode: 'merge_only', configError: '项目配置没有验证步骤' })
    expect(() => s.validateProject('demo-ui')).toThrow('项目配置没有验证步骤')
    expect(() => s.saveProjectConfig('demo-ui', '  ')).toThrow('配置内容不能为空')
  })

  it('Agent 起草会保存草案并要求重新确认信任', async () => {
    const s = createStore()
    const r = await s.runScaffold('demo-report', 'claude', 'kubernetes', '只部署 api')
    const p = s.get().projects.find((x) => x.id === 'demo-report')!
    expect(r.trusted).toBe(false)
    expect(p).toMatchObject({ trusted: false, deliveryMode: 'kubernetes', configYaml: r.yaml })
    expect(r.yaml).toContain('# 补充要求：只部署 api')
    expect((await s.projectScaffold('demo-report')).availableAgents.map((a) => a.id)).toEqual(['claude', 'codex', 'opencode', 'gemini'])
  })

  it('断线时不能扫描和改配置', () => {
    const s = createStore()
    s.setConnected(false)
    for (const act of [() => s.probeProject('/tmp/a'), () => s.saveProjectConfig('demo-ui', 'x'), () => s.runScaffold('demo-ui', 'claude'), () => s.validateProject('demo-ui')]) expect(act).toThrow('连接已断开')
  })
})

describe('真实数据源与后台接口契约', () => {
  afterEach(() => vi.unstubAllGlobals())

  function setup(reply: (url: string) => Response = () => Response.json({ ok: true })) {
    const calls: { url: string; method: string; headers: Record<string, string>; body?: unknown }[] = []
    vi.stubGlobal('EventSource', class { addEventListener() {} })
    vi.stubGlobal('fetch', async (url: string, init: RequestInit = {}) => {
      if (url === '/api/state') return Response.json({ projects: [] })
      calls.push({ url, method: init.method ?? 'GET', headers: (init.headers ?? {}) as Record<string, string>, body: init.body ? JSON.parse(init.body as string) : undefined })
      return reply(url)
    })
    return { live: createLive({ projects: [] } as unknown as State), calls }
  }

  it('路径、请求体和 X-AP-Web 头与约定一致', async () => {
    const { live, calls } = setup()
    const mode: DeliveryMode = 'package_release'
    await live.probeProject('/tmp/a')
    await live.probeProject('/tmp/a', mode)
    await live.importProject('甲', '/tmp/a', { delivery_mode: mode, release_cmd: 'make release' })
    await live.projectScaffold('a b')
    await live.validateProject('a')
    await live.saveProjectConfig('a', 'id: a\n')
    await live.runScaffold('a', 'codex')
    await live.runScaffold('a', 'codex', mode, '备注')
    expect(calls.map((c) => [c.method, c.url, c.body])).toEqual([
      ['POST', '/api/projects/probe', { path: '/tmp/a' }],
      ['POST', '/api/projects/probe', { path: '/tmp/a', deliveryMode: mode }],
      ['POST', '/api/do/project_add', { name: '甲', path: '/tmp/a', delivery_mode: mode, release_cmd: 'make release' }],
      ['GET', '/api/projects/a%20b/scaffold', undefined],
      ['POST', '/api/do/project_validate', { project: 'a' }],
      ['POST', '/api/do/project_config_save', { project: 'a', yaml_text: 'id: a\n' }],
      ['POST', '/api/do/project_scaffold_run', { project: 'a', agent: 'codex' }],
      ['POST', '/api/do/project_scaffold_run', { project: 'a', agent: 'codex', delivery_mode: mode, notes: '备注' }],
    ])
    // 脚手架的 GET 同样要带，后台的只读鉴权认这个头
    for (const c of calls) expect([c.url, c.headers['X-AP-Web']]).toEqual([c.url, '1'])
  })

  it('被拒绝时带出缺项；旧后台返回非 JSON 时给出可读错误', async () => {
    const refused = setup(() => Response.json({ error: '配置校验未通过', missing: ['没有验证步骤'] }, { status: 409 }))
    expect(errorText(await Promise.resolve(refused.live.validateProject('a')).catch((e) => e))).toBe('配置校验未通过；没有验证步骤')
    const old = setup(() => new Response('<html>404</html>', { status: 404 }))
    await expect(old.live.probeProject('/tmp/a')).rejects.toThrow('请求失败（404）')
    const html = setup(() => new Response('<html></html>'))
    await expect(html.live.projectScaffold('a')).rejects.toThrow('后台返回了无法识别的内容')
  })
})
