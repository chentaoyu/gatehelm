import type { Page } from '@playwright/test'
import type { Environment, Milestone, Project, Task, TopicIntegration } from '../src/model'
import type { State } from '../src/store'

/** 用浏览器路由模拟平台后台，让页面走真实数据源（live）分支。EventSource 换成可手动触发的假对象。 */
export const project: Project = { id: 'demo', name: '演示项目', path: '/tmp/demo', branch: 'main', trusted: true, mode: '半自动', paused: false }

export const task = (id: string, milestone: string, patch: Partial<Task> = {}): Task => ({
  id, project: 'demo', milestone, title: `任务 ${id}`, status: 'done', risk: 'low', goal: id, nonGoals: '无', scope: ['src/**'], updatedAt: 1000,
  criteria: [], dispatches: [], findings: [], evidence: [], ...patch,
})

export const integration = (n: number, topic: string, patch: Partial<TopicIntegration> = {}): TopicIntegration => ({
  id: `INT-${n}`, topic, project: 'demo', baseCommit: 'aaaaaaa', commit: 'bbbbbbb', tasks: [], branches: [],
  status: '待合入', conflicts: [], createdAt: Date.now(), updatedAt: Date.now(), ...patch,
})

export const topic = (id: string, updatedAt: number, patch: Partial<Milestone> = {}): Milestone => ({
  id, project: 'demo', name: `主题 ${id}`, goal: `目标 ${id}`, target: 0, planned: 1, exit: [], updatedAt, ...patch,
})

export const env = (patch: Partial<Environment> = {}): Environment => ({
  id: 'demo/prod', project: 'demo', name: '生产', production: true, url: 'http://127.0.0.1:9', version: 'v1', commit: 'aaaaaaa', deployedAt: 1000, health: '正常',
  services: ['api', 'web', 'worker', 'sync', 'pdf', 'gateway', 'console', 'publisher', 'research'].map((name) => ({
    name, managed: true, state: '正常' as const, version: 'aaaaaaa', commit: 'aaaaaaa', image: `demo/${name}`, ready: '1/1', need: false, behind: 0,
  })).concat(['数据库', 'Caddy'].map((name) => ({
    name, managed: false, state: '正常' as const, version: '1', commit: '', image: name, ready: 'healthy', need: false, behind: 0,
  }))),
  ...patch,
})

export const liveState = (patch: Partial<State> = {}): State => ({
  projects: [project], events: [], decisions: [], releases: [], runs: [], quota: { pools: [], at: Date.now() },
  milestones: [topic('DA-T1', 1000, { integration: integration(1, 'DA-T1') }), topic('DA-T2', 2000, { integration: integration(2, 'DA-T2') })],
  tasks: [task('DA-1', 'DA-T1'), task('DA-2', 'DA-T2')],
  environments: [env()],
  ...patch,
})

/** 返回可修改的后台状态；改完调用 push() 模拟一次 SSE 变更通知 */
export async function mockLive(page: Page, state: State = liveState()) {
  const backend = { state }
  await page.addInitScript(() => {
    class FakeSource {
      onerror: unknown = null
      addEventListener(_name: string, f: () => void) { (window as unknown as { __push: () => void }).__push = f }
      close() {}
    }
    window.EventSource = FakeSource as unknown as typeof EventSource
  })
  await page.route('**/api/**', (r) => r.fulfill({ json: {} }))
  await page.route('**/api/topics/*/timing', (r) => {
    const topic = decodeURIComponent(new URL(r.request().url()).pathname.split('/')[3])
    const tasks = backend.state.tasks.filter((t) => t.milestone === topic && t.status !== 'cancelled')
    const metrics = { totalMs: 0, flowEfficiency: null, bottleneck: null, trialMs: { test: 0, queue: 0 },
      partsMs: { test: 0, queue: 0, review: 0, rework: 0, development: 0, userWait: 0, mergeWait: 0, handoff: 0 } }
    return r.fulfill({ json: {
      topic, status: 'active', asOf: Date.now(), summary: { ...metrics, wallMs: 0, cancelledCount: 0 },
      batches: [{ topic, batch: 1, integration: null, failures: 0, totalMs: 0, stages: [{ key: 'dispatchWait', ms: 0 }], effect: { status: '未合入' } }],
      tasks: tasks.map((t) => ({ ...metrics, task: t.id, batch: 1, startedAt: null })),
    } })
  })
  await page.route('**/api/state', (r) => r.fulfill({ json: backend.state }))
  return Object.assign(backend, { push: () => page.evaluate(() => (window as unknown as { __push: () => void }).__push()) })
}
