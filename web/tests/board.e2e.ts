/** 清单第 41、43 至 48、50 和 66 条。用例由主会话增减、另一家模型审查，见 docs/TESTING.md。 */
import { readFileSync } from 'node:fs'
import { createServer, type ServerResponse } from 'node:http'
import { expect, test as base, type Page, type Request, type Route } from '@playwright/test'
import type { Milestone, Release, Task } from '../src/model'
import type { Run } from '../src/pipeline'
import { env, integration, liveState, mockLive, project, task, topic } from './live-mock'
import { popupMotionSelector, waitForPopup } from './popup.mjs'

const test = base.extend<{ noise: RegExp[] }>({
  /** 页面不能有报错。用例故意制造的失败，把对应的浏览器提示放进 noise */
  noise: [async ({ page }, use) => {
    const seen: string[] = [], expected: RegExp[] = [/ResizeObserver loop completed/]
    page.on('console', (m) => { if (['error', 'warning'].includes(m.type())) seen.push(m.text()) })
    page.on('pageerror', (e) => seen.push(e.message))
    await use(expected)
    expect(seen.filter((x) => !expected.some((r) => r.test(x)))).toEqual([])
  }, { auto: true }],
})
const only = { tag: '@critical' }
const FAILED = /Failed to load resource|Could not connect|connection ?refused/i
const defer = () => { let go!: () => void; return { wait: new Promise<void>((r) => { go = r }), go } }
const overflow = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth - innerWidth)
/** 等页面把刚收到的内容画出来 */
const twoFrames = (page: Page) => page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))))
const button = (page: Page, name: string | RegExp) => page.getByRole('button', { name, exact: typeof name === 'string' })
const dialog = (page: Page, name?: string | RegExp) => page.getByRole('dialog', name ? { name } : {})

const PAGES = [
  ['/', '示例 · 日报服务'], ['/topics', '可导出、可追溯'], ['/flow', '待验收'], ['/task/RP-10', '还缺'], ['/session', '最近一次自检'], ['/workers', '最后动静'],
  ['/releases', '生产环境'], ['/runs', 'RUN-52'], ['/runs/RUN-52', 'Agent 只收到这些'], ['/logs', '时间'], ['/review', '可信完成率'], ['/setup', '全局 CLI 与运行环境'],
  ['/release/REL-3', '包含 1 个数据库迁移'], ['/service/demo/prod/api', 'Pod 与容器运行日志'], // 这两页只有接上后台才有内容
] as const
const DETAIL = /^\/(release|service)\//

test('每个页面在默认和最小窗口都能打开、不溢出、深浅主题可读', only, async ({ page }) => {
  test.setTimeout(90_000)
  const wrong: unknown[] = []
  // 以后新增页面没有加进 PAGES 时，这里会失败
  const routes = [...readFileSync('src/main.tsx', 'utf8').matchAll(/^\s+at\('([^']+)'/gm)].map((m) => m[1])
  expect(routes.length).toBeGreaterThan(10)
  expect(routes.filter((r) => !PAGES.some(([path]) => new RegExp(`^${r.replace(/\$\w+/g, '[^/]+')}$`).test(path)))).toEqual([])
  const visit = async (pages: readonly (readonly [string, string])[]) => {
    for (const [width, height] of [[1360, 880], [768, 560]]) for (const scheme of ['light', 'dark'] as const) {
      await page.setViewportSize({ width, height })
      await page.emulateMedia({ colorScheme: scheme })
      await page.goto('about:blank') // 主题只在打开时读一次
      for (const [path, text] of pages) {
        await page.goto(`/#${path}`)
        if (path === '/logs') await expect(page.getByLabel('搜索日志')).toBeVisible()
        else await expect(page.locator('main').getByText(text).first()).toBeVisible()
        await expect.poll(() => page.evaluate(() => document.documentElement.style.colorScheme)).toBe(scheme)
        await page.evaluate(() => Promise.all(document.getAnimations().filter((a) => a.effect?.getComputedTiming().iterations !== Infinity).map((a) => a.finished.catch(() => {}))))
        const where = `${width} ${scheme} ${path}`
        if (await overflow(page) > 0) wrong.push(`${where} 横向溢出`)
        // 按 WCAG 公式算文字与实际背景的对比度，正文要求 4.5
        wrong.push(...await page.evaluate((at) => {
          const rgb = (s: string) => { const v = (s.match(/[\d.]+/g) ?? []).map(Number); return s.startsWith('color(') ? [...v.slice(0, 3).map((x) => x * 255), v[3] ?? 1] : [v[0] ?? 0, v[1] ?? 0, v[2] ?? 0, v[3] ?? 1] }
          const lum = (c: number[]) => c.slice(0, 3).map((v) => v / 255).map((v) => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4)).reduce((s, v, i) => s + v * [0.2126, 0.7152, 0.0722][i], 0)
          const over = (a: number[], b: number[]) => [0, 1, 2].map((i) => a[i] * a[3] + b[i] * (1 - a[3])).concat(1)
          const back = (e: Element | null): number[] => { if (!e) return [255, 255, 255, 1]; const c = rgb(getComputedStyle(e).backgroundColor); return c[3] === 1 ? c : over(c, back(e.parentElement)) }
          return [...document.querySelectorAll('.card-title, .meta, .muted, .feed-text, a, .mark, .col-head, .reason, button:not(:disabled), th, td, .ant-segmented-item-label, .ant-alert li, .ant-descriptions-item-label')]
            .filter((e) => e.textContent?.trim() && (e as HTMLElement).offsetParent).map((e) => {
              const bg = back(e), [a, b] = [lum(over(rgb(getComputedStyle(e).color), bg)), lum(bg)].sort((x, y) => y - x)
              return { at, text: e.textContent!.slice(0, 14), ratio: Math.round(((a + 0.05) / (b + 0.05)) * 100) / 100 }
            }).filter((x) => x.ratio < 4.5)
        }, where))
      }
    }
  }
  await visit(PAGES.filter(([path]) => !DETAIL.test(path)))
  await mockLive(page, liveState({ releases: [{ id: 'REL-3', project: 'demo', env: 'demo/prod', version: 'v2', commit: 'bbbbbbb', tasks: ['DA-1'], status: '待批准', checks: [], updatedAt: 1,
    migrations: ['sql/001.sql'], missing: [], runs: [], services: ['api'], note: '本次更新说明' }] }))
  await page.route('**/api/services/demo/prod/api/pods', (r) => r.fulfill({ json: { pods: [pod('pod-a')] } }))
  await page.route('**/api/services/demo/prod/api/logs?**', (r) => r.fulfill({ json: { pod: 'pod-a', container: 'api', previous: false, tail: 200, lines: 1, truncated: false, text: '一行日志' } }))
  await visit(PAGES.filter(([path]) => DETAIL.test(path)))
  expect(wrong).toEqual([])
})

const pod = (name: string) => ({ name, kind: 'k8s', phase: 'Running', ready: '1/1', restarts: 0, reason: '', node: 'n1', startedAt: '', ip: '', containers: ['api'] })
const since = 1_700_000_000_000
const run = (patch: Partial<Run> = {}): Run => ({ id: 'RUN-101', project: 'demo', kind: '验证', task: 'DA-1', commit: 'abcdef1', trigger: '自动', status: '运行中', startedAt: since,
  steps: [{ name: '测试', state: 'pending' }], artifacts: [], ...patch })

/** 只查询、不改数据的 POST */
const READS = /\/api\/do\/(run_status|release_preview)$/

test('看板只读，点遍所有按钮也不发写请求', only, async ({ page }) => {
  test.setTimeout(120_000)
  const writes: string[] = [], clicked = new Set<string>()
  const watch = () => page.on('request', (r) => { if (r.method() !== 'GET' && !READS.test(r.url())) writes.push(`${r.method()} ${r.url()}`) })
  watch()
  // 每种状态都放一个最容易出现操作按钮的对象
  await mockLive(page, liveState({
    projects: [{ ...project, trusted: false, configError: '项目配置没有验证步骤' }],
    tasks: [task('RP-10', 'DA-T1', { status: 'accept' }), task('DA-2', 'DA-T1', { status: 'ready', risk: 'high' }), task('DA-3', 'DA-T2', { status: 'review' }), task('DA-4', 'DA-T2')],
    releases: [release({ status: '待批准' }), release({ id: 'REL-2', version: 'v1', status: '已上线', updatedAt: 1 })],
    runs: [run({ id: 'RUN-52', status: '失败' })],
  }))
  await page.route('**/api/services/demo/prod/api/pods', (r) => r.fulfill({ json: { pods: [pod('pod-a')] } }))
  await page.route('**/api/services/demo/prod/api/logs?**', (r) => r.fulfill({ json: { pod: 'pod-a', container: 'api', previous: false, tail: 200, lines: 1, truncated: false, text: '一行日志' } }))
  // 弹层打开时只点弹层里的，点完关掉，再接着点页面；顶栏和侧栏各页相同，只点一次
  const layers = page.locator('[role=dialog]:visible')
  const settled = async () => { await twoFrames(page); await page.waitForFunction((x) => !document.querySelector(x), popupMotionSelector) } // 弹层的开关动画放完
  const open = async (path: string) => {
    await page.goto('about:blank')
    await page.goto(`/#${path}`)
    await expect(button(page, /^最近进展与需要关注 [1-9]/)).toBeVisible() // 后台数据已经到了
    await settled()
  }
  for (const [path] of PAGES) {
    await open(path)
    for (;;) {
      const layer = await layers.count() ? layers.last() : undefined
      const all = (layer ?? page.locator('body')).locator('button:visible:not(:disabled), [role=button]:visible, [role=switch]:visible, [role=tab]:visible')
      const keys = await all.evaluateAll((found, at) => found.map((e) => `${e.closest('main') ? at : ''} ${(e.getAttribute('aria-label') || e.textContent || '').trim()}`), path)
      const next = keys.findIndex((k) => !clicked.has(k))
      if (next < 0 && !layer) break
      if (next < 0) { await page.keyboard.press('Escape'); await settled(); await expect(layer!).toBeHidden(); continue }
      clicked.add(keys[next])
      await all.nth(next).dispatchEvent('click') // 画布节点可能被检视面板盖住，直接触发点击，不漏点
      await settled()
      if (!page.url().endsWith(`#${path}`)) await open(path)
    }
  }
  expect(clicked.size).toBeGreaterThan(PAGES.length * 2) // 确实点到了按钮
  expect(writes).toEqual([])
})

const release = (patch: Partial<Release> = {}): Release => ({ id: 'REL-3', project: 'demo', env: 'demo/prod', version: 'v2', commit: 'bbbbbbb', tasks: ['DA-1'], status: '待批准', checks: [], updatedAt: 2,
  rollbackTo: { version: 'v1', commit: 'aaaaaaa' }, before: ['停写入'], migrations: ['sql/001.sql'], autoRollback: true, missing: [], runs: [], services: ['api'], ...patch })

test('发布详情如实显示迁移、缺少的条件和能否退回', only, async ({ page }) => {
  const backend = await mockLive(page, liveState({ releases: [release()] }))
  const show = async (patch: Partial<Release>) => { backend.state = { ...backend.state, releases: [release(patch)] }; await backend.push() }
  await page.route('**/api/do/release_preview', (r) => r.fulfill({ json: { short: 'bbbbbbb', added: [], migrations: ['sql/001.sql'], windows: [], missing: ['正式测试没有覆盖全部步骤'], auto_rollback: false,
    services: [{ name: 'api', from: 'aaaaaaa', commits: ['改了导出'], total: 1, files: 1, settings: [] }] } }))
  await page.goto('/#/service/demo/prod/api')
  const main = page.locator('main')
  await main.getByText('查看发布差异').click()
  for (const x of ['现在不能部署', '正式测试没有覆盖全部步骤', 'aaaaaaa → bbbbbbb', '改了导出', 'sql/001.sql', '需要运行全部测试', '暂停，由主会话处理']) await expect(main).toContainText(x)
  await page.goto('/#/releases')
  await expect(main).toContainText('等待主会话处理')
  await expect(main).not.toContainText('待批准') // 没有要用户批准的步骤
  await page.goto('/#/release/REL-3')
  for (const x of ['REL-3', 'v1 → bbbbbbb', '包含 1 个数据库迁移', 'sql/001.sql', '数据库改动会保留', '发布尚未完成']) await expect(main).toContainText(x)
  await expect(main).not.toContainText('已上线')
  await show({ status: '已上线' })
  await expect(main).toContainText('已上线')
  await expect(main).not.toContainText('发布尚未完成')
  await show({ status: '已回退' })
  await expect(main).toContainText('已回退')
  await expect(main).not.toContainText('已上线')
})

test('需要关注的事如实列出，解决后消失', only, async ({ page }) => {
  const worker = { id: 'D-7', kind: '实现', tool: 'Codex', model: 'm', family: 'gpt', action: '', startedAt: 1, lastBeat: 1 }
  const lost = task('DA-1', 'DA-T1', { title: '失联的任务', status: 'running', dispatches: [{ ...worker, state: 'lost' }] as Task['dispatches'] })
  const failing = task('DA-2', 'DA-T1', { title: '测试失败的任务', status: 'accept' })
  const failed = release({ id: 'REL-5', status: '准备失败', updatedAt: 10, services: ['api', 'web', 'job'] })
  const service = (name: string, need?: boolean) => ({ name, managed: true, state: '正常' as const, version: 'v1', commit: 'aaaaaaa', image: '', need })
  const dropped = { state: '已合入，待部署', liveTasks: 0, closedTasks: 1, totalTasks: 1, releases: [{ id: 'REL-4', version: 'v2', env: 'prod', status: '已取消', updatedAt: 5 }, { id: 'REL-3', version: 'v2', env: 'staging', status: '已上线', updatedAt: 6 }] } as unknown as Milestone['deploy']
  const bad = { projects: [{ ...project, trusted: false }], tasks: [lost, failing], releases: [failed],
    milestones: [topic('DA-T9', 1, { integration: integration(9, 'DA-T9', { status: '验证失败' }) }), topic('DA-T8', 1, { deploy: dropped })],
    environments: [env({ services: [service('api'), service('web'), service('job')], servicesAt: 99 })], // 读到了，但不知道有没有改动
    runs: [run({ id: 'RUN-1', task: 'DA-2', status: '失败' }), run({ id: 'RUN-2', task: 'DA-2', status: '失败', startedAt: since + 1 })] }
  const backend = await mockLive(page, liveState(bad))
  await page.goto('/#/')
  const list = page.locator('main').getByRole('list', { name: '最近进展与需要关注' }), open = list.getByText('由主会话处理')
  for (const x of ['配置未确认', 'Worker 失联 · D-7', 'RUN-2 验证连续失败 2 次', 'INT-9 验证失败', '准备失败', '发布未完成']) await expect(list).toContainText(x)
  await expect(open).toHaveCount(6)

  // 部署到一半失败，现网可能已经换上坏的版本，服务没有待上线的改动也不算解决
  const before = backend.state
  backend.state = { ...before, releases: [{ ...failed, status: '部署失败' }], environments: [env({ services: ['api', 'web', 'job'].map((x) => service(x, false)), servicesAt: 99 })] }
  await backend.push()
  await expect(list).toContainText('部署失败')
  await expect(open).toHaveCount(6)
  backend.state = before

  // 服务数据读取失败，或是这次失败之前读的，都不能证明没有待上线的改动
  for (const old of [{ servicesAt: 99, servicesError: '连不上集群' }, { servicesAt: 9 }]) {
    backend.state = { ...before, environments: [env({ services: ['api', 'web', 'job'].map((x) => service(x, false)), ...old })] }
    await backend.push()
    await twoFrames(page)
    await expect(open).toHaveCount(6)
  }
  backend.state = before

  // 只上线了其中一个服务，这次失败仍然没有解决
  backend.state = { ...backend.state, releases: [failed, release({ id: 'REL-6', status: '已上线', updatedAt: 20, services: ['web'] })] }
  await backend.push()
  await expect(list).toContainText('REL-6')
  await expect(open).toHaveCount(6)

  backend.state = { ...backend.state, projects: [project], environments: [env({ services: [service('api'), service('web'), service('job', false)], servicesAt: 99 })], // job 没有待上线的改动
    releases: [failed, release({ id: 'REL-6', status: '已上线', updatedAt: 20, services: ['web'] }), release({ id: 'REL-7', status: '已上线', updatedAt: 30, services: ['api'] })],
    tasks: [{ ...lost, status: 'review', dispatches: [{ ...worker, state: 'finished', finishedAt: 2 }] as Task['dispatches'] }, failing],
    milestones: [topic('DA-T9', 1, { integration: integration(9, 'DA-T9', { status: '已合入' }) }), topic('DA-T8', 1, { deploy: { ...dropped, state: '已上线' } as Milestone['deploy'] })],
    runs: [...bad.runs, run({ id: 'RUN-3', task: 'DA-2', status: '通过', startedAt: since + 2 })] }
  await backend.push()
  await expect(list).toContainText('REL-7')
  await expect(open).toHaveCount(0) // 后来通过了，之前的失败不再提示
  backend.state = { ...backend.state, tasks: [{ ...failing, status: 'done' }] }
  await backend.push()
  await expect(list.getByRole('listitem').filter({ hasText: 'DA-2' })).toContainText('已关闭')
})


test('断线、请求失败和迟到的旧响应都不会显示成成功或盖住新数据', only, async ({ page, noise }) => {
  const high = task('DA-1', 'DA-T1', { title: '原来的标题', status: 'ready', risk: 'high' })
  const backend = await mockLive(page, liveState({ tasks: [high] }))
  noise.push(FAILED)
  await page.clock.install()
  /** 拨快页面时钟，让页面里还没执行的延迟操作全部执行完 */
  const settle = async () => { await twoFrames(page); await page.clock.runFor(60_000); await twoFrames(page) }
  let loads = 0
  page.on('request', (r) => { if (r.isNavigationRequest()) loads++ })
  await page.goto('/#/task/DA-1')
  // 旧内容哪怕只闪一下也要记下来，不能只看某一刻的画面
  await page.evaluate((old) => {
    const w = window as unknown as { __old: string[] }
    w.__old = []
    new MutationObserver(() => { for (const x of old) if (document.body.textContent!.includes(x)) w.__old.push(x) }).observe(document.body, { childList: true, subtree: true, characterData: true })
  }, ['迟到的旧标题', '内容 pod-a'])
  const flashed = () => page.evaluate(() => (window as unknown as { __old: string[] }).__old)
  // 较早的读取晚到，不能盖住较新的数据
  const late = defer(), seen = defer()
  let n = 0
  const rename = (title: string) => ({ ...backend.state, tasks: [{ ...high, title }] })
  await page.route('**/api/state', async (r) => {
    if (++n > 1) return r.fulfill({ json: rename('新标题') })
    seen.go()
    await late.wait
    await r.fulfill({ json: rename('迟到的旧标题') })
  })
  await backend.push()
  await seen.wait
  await backend.push()
  await expect(page.getByRole('heading', { name: '新标题' })).toBeVisible()
  const done = page.waitForResponse('**/api/state')
  late.go()
  await (await done).finished()
  await settle()
  await expect(page.getByRole('heading', { name: '新标题' })).toBeVisible()
  expect(await flashed()).toEqual([])

  // 断线：写明不是实时数据，刷新失败不说成功；恢复后不再提示
  const down = (r: Route) => r.abort('connectionrefused')
  await page.route('**/*', down)
  await backend.push()
  await expect(page.getByText(/连接已断开/)).toBeVisible()
  await page.getByRole('button', { name: /刷新/ }).first().click()
  await expect(page.getByText(/刷新失败/).first()).toBeVisible()
  expect(await page.getByText('已刷新最新状态').count()).toBe(0)
  await page.unroute('**/*', down)
  let booting = true // 数据先恢复，首页晚一步才就绪
  await page.route((u) => u.pathname === '/', (r) => { if (!booting) return r.fallback(); booting = false; return r.fulfill({ status: 503 }) })
  const probed = page.waitForResponse((r) => new URL(r.url()).pathname === '/' && r.ok())
  await backend.push()
  await expect(page.getByText(/连接已断开/)).toHaveCount(0)
  await (await probed).finished()
  await settle()
  expect(loads).toBe(1) // 首页没就绪、服务没换版本，都不重载

  // 换了 Pod，之前那个的日志晚到也不显示
  const slow = defer(), asked = defer()
  let old = '' // 旧请求的结局。看板可以取消它，也可以收下后丢弃
  const ofOld = (r: Request) => r.url().includes('/logs?') && r.url().includes('pod=pod-a')
  page.on('requestfailed', (r) => { if (ofOld(r)) old = '已取消' })
  page.on('requestfinished', (r) => { if (ofOld(r)) old = '已完成' })
  await page.route('**/api/services/demo/prod/api/pods', (r) => r.fulfill({ json: { pods: [pod('pod-a'), pod('pod-b')] } }))
  await page.route('**/api/services/demo/prod/api/logs?**', async (r) => {
    const name = new URL(r.request().url()).searchParams.get('pod')
    if (name === 'pod-a') { asked.go(); await slow.wait }
    if (name === 'pod-a' && old === '已取消') return // 请求已经不在，回不了
    await r.fulfill({ json: { pod: name, container: 'api', previous: false, tail: 200, lines: 1, truncated: false, text: `内容 ${name}` } })
  })
  await page.goto('/#/service/demo/prod/api')
  await asked.wait
  await button(page, /pod-b/).click()
  const log = page.getByLabel('Pod 运行日志')
  await expect(log).toContainText('内容 pod-b')
  slow.go()
  await expect.poll(() => old).not.toBe('')
  await settle()
  await expect(log).toContainText('内容 pod-b')
  expect(await flashed()).toEqual([])

  // 断线期间服务换了新版：恢复后自动载入新页面，仍停在原处
  await page.route('**/*', down)
  await backend.push()
  await expect(page.getByText(/连接已断开/)).toBeVisible()
  await page.unroute('**/*', down)
  await page.route((u) => u.pathname === '/', async (r) => {
    const x = await r.fetch()
    await r.fulfill({ response: x, body: (await x.text()).replace(/(<script[^>]+src="[^"]+\.js)"/, '$1?new"') })
  })
  await backend.push()
  await expect(page.locator('script[type="module"][src$="?new"]')).toHaveCount(1)
  await expect(button(page, /pod-b/)).toBeVisible()
  await expect(page.getByText(/连接已断开/)).toHaveCount(0)
  await settle()
  expect(loads).toBe(2) // 只重载一次
})

test('跳过验证、未知环境、失败和排队都如实显示', only, async ({ page }) => {
  const why = '未验证（用户跳过集成验证）'
  const backend = await mockLive(page, liveState({ milestones: [topic('DA-T1', 1000, { targetEnv: 'stagin', integration: integration(1, 'DA-T1', { run: null, error: why }) })], environments: [env()] }))
  await page.goto('/#/topics?id=DA-T1')
  await expect(page.getByText('目标环境「stagin」不存在').first()).toBeVisible()
  await expect(page.getByText(/目标：生产|自动部署（CD）|自动放行/)).toHaveCount(0) // 写错的环境不能显示成生产
  await button(page, /INT-1/).click()
  for (const [status, shown] of [['待合入', /INT-1.*待主会话合入主线/], ['已合入', /INT-1.*已合入主线/]] as const) {
    backend.state = { ...backend.state, milestones: [topic('DA-T1', 1000, { integration: integration(1, 'DA-T1', { status, run: null, error: why }) })] }
    await backend.push()
    await expect(button(page, shown)).toBeVisible() // 先确认页面已经换成这个状态
    await expect(page.getByRole('alert').filter({ hasText: why })).toBeVisible()
    await expect(page.getByText('交叉验证 ✓')).toHaveCount(0)
  }
  backend.state = { ...backend.state, milestones: [topic('DA-T1', 1000, { integration: integration(1, 'DA-T1', { status: '验证失败', run: 'RUN-101' }) })], runs: [run({ status: '失败' })] }
  await backend.push()
  await expect(button(page, /INT-1.*验证失败/)).toBeVisible()

  await page.clock.setFixedTime(since + 65_000)
  const show = async (patch: Partial<Run>) => { backend.state = { ...backend.state, runs: [run(patch)] }; await backend.push() }
  await show({ queue: { position: 2, since } })
  await page.goto('/#/runs/RUN-101')
  const mark = page.getByRole('heading', { name: 'RUN-101 · 验证' }).locator('..').locator('.mark')
  await expect(mark).toHaveText('排队中，第 2 位')
  await expect(page.getByText('已排队 1 分 5 秒', { exact: true })).toBeVisible()
  await show({ steps: [{ name: '测试', state: 'running', startedAt: since }] })
  await expect(mark).toHaveText('运行中')
  await show({ status: '失败', steps: [{ name: '测试', state: 'fail', startedAt: since }], failures: [{ name: '登录失败', message: '期望 200' }] } as Partial<Run>)
  await expect(mark).toHaveText('失败')
  await expect(page.getByText(/登录失败/).first()).toBeVisible()
  await show({ status: '已取消' })
  await expect(mark).toHaveText('已取消')
  await expect(mark).toHaveClass(/\bneutral\b/)
})

test('实时日志能看，颜色代码去掉', only, async ({ page }) => {
  const ESC = '\x1b', SHOW = 200_000
  const colored = `${ESC}[2K${ESC}[1G${ESC}[32m通过 ✓${ESC}[0m ${ESC}[1m${ESC}[38;5;196m重要中文${ESC}[0m ${ESC}]8;;https://example.com\x07链接文字${ESC}]8;;\x07 [INFO] arr[0]`
  const running = run({ steps: [{ name: '测试', state: 'running', startedAt: since }], artifacts: [{ id: 'A-1', name: '长日志', type: '日志', bytes: 128, url: '/api/artifacts/A-1', keep: '7 天' }] })
  await mockLive(page, liveState({ runs: [running] }))
  let text = colored
  const clients = new Set<ServerResponse>()
  const frame = (event: string) => `event: ${event}\ndata: ${JSON.stringify({ step: '测试', bytes: 64, text })}\n\n`
  const sse = createServer((req, res) => {
    const cors = { 'access-control-allow-origin': '*', 'access-control-allow-headers': 'X-AP-Web, Accept' }
    if (req.method === 'OPTIONS') { res.writeHead(204, cors); res.end(); return }
    res.writeHead(200, { ...cors, 'content-type': 'text/event-stream; charset=utf-8', 'cache-control': 'no-cache', 'x-accel-buffering': 'no' })
    clients.add(res)
    res.on('close', () => clients.delete(res))
    res.write(frame('snapshot'))
  })
  await new Promise<void>((resolve) => sse.listen(0, '127.0.0.1', resolve))
  const port = (sse.address() as { port: number }).port
  try {
    await page.route('**/api/runs/RUN-101/log**', (r) => r.continue({ url: `http://127.0.0.1:${port}/api/runs/RUN-101/log/stream` }))
    // 只显示末尾一段，截断点落在颜色代码中间
    await page.route('**/api/artifacts/A-1', (r) => r.fulfill({ contentType: 'text/plain; charset=utf-8', body: `HEAD${ESC}[38;5;196m${'X'.repeat(SHOW - 14)}END_MARK` }))
    await page.route('**/api/services/demo/prod/api/pods', (r) => r.fulfill({ json: { pods: [pod('pod-a')] } }))
    await page.route('**/api/services/demo/prod/api/logs?**', (r) => r.fulfill({ json: { pod: 'pod-a', container: 'api', previous: false, tail: 200, lines: 1, truncated: false, text: colored } }))
    const clean = '通过 ✓ 重要中文 链接文字 [INFO] arr[0]'
    await page.goto('/#/runs/RUN-101')
    await expect(page.getByLabel('实时日志', { exact: true })).toHaveText(clean)
    text += `\n${ESC}[31m第二行${ESC}[0m`
    for (const res of clients) res.write(frame('log'))
    await expect(page.getByLabel('实时日志', { exact: true })).toHaveText(`${clean} 第二行`, { timeout: 10_000 }) // 自动更新，更新后也没有颜色代码
    const saved = page.getByLabel('长日志')
    await expect(saved).toContainText('END_MARK')
    expect(await saved.textContent()).not.toMatch(/\x1b|5;196m|196m/) // eslint-disable-line no-control-regex
    await page.goto('/#/service/demo/prod/api')
    await expect(page.getByLabel('Pod 运行日志')).toHaveText(clean)
  } finally {
    for (const res of clients) res.end()
    sse.closeAllConnections()
    await new Promise<void>((resolve) => sse.close(() => resolve()))
  }
})

test('键盘和中文输入法操作正常', only, async ({ page }) => {
  await page.goto('/#/topics')
  await expect(page.locator('main')).toContainText('可导出、可追溯')
  await page.keyboard.press('ControlOrMeta+k')
  await waitForPopup(dialog(page))
  const search = page.getByLabel('全局命令搜索'), on = page.locator('.wb-cmd-list button.on')
  await search.fill('RP-1')
  const first = await on.innerText()
  for (const init of [{ isComposing: true }, { keyCode: 229 }]) for (const key of ['ArrowDown', 'Enter']) { // 组词时的按键归输入法
    await search.evaluate((el, [k, i]) => { el.dispatchEvent(new KeyboardEvent('keydown', { key: k as string, bubbles: true, cancelable: true, ...(i as object) })) }, [key, init] as const)
    await expect(on).toHaveText(first, { useInnerText: true })
    await expect(page).toHaveURL(/#\/topics$/)
  }
  await page.keyboard.press('ArrowDown')
  await expect(on).not.toHaveText(first, { useInnerText: true })
  const picked = (await on.innerText()).match(/RP-\d+/)![0]
  await page.keyboard.press('Enter')
  await expect(page).toHaveURL(new RegExp(`#/task/${picked}$`)) // 打开的就是选中的那一项
  await page.keyboard.press('ControlOrMeta+k')
  await waitForPopup(dialog(page))
  await page.keyboard.press('Escape')
  await expect(dialog(page)).toBeHidden()
})

const CONNECT = `本机已安装 Gatehelm（闸舵），命令是 ap，找不到时用 ~/.local/bin/ap。请按顺序做：
1. 运行 ap clients 找到你自己的编号，用 ap clients --enable 编号 写入接入规则，再读一遍写入的规则。
2. 用 ap import . 导入当前项目。
3. 核对项目配置并确认信任。
4. 运行 ap next，然后告诉我项目情况和下一步。`
const REQUEST = '用 Gatehelm 推进这个需求：【写下你想做的事】。先复述目标和不做什么，再立项推进，完成后在对话里向我汇报。'

test('没有需求时首页带新用户走三步，按实际状态打勾，有需求后消失', only, async ({ page, noise }) => {
  noise.push(FAILED)
  for (const file of ['../../README.md', '../../site/index.html']) expect(readFileSync(new URL(file, import.meta.url), 'utf8')).toContain(CONNECT)
  const writes: string[] = []
  page.on('request', (r) => { if (r.method() !== 'GET') writes.push(`${r.method()} ${r.url()}`) })
  type Copy = { works: boolean; got: string[] }
  await page.addInitScript(() => {
    const copy: Copy = (window as unknown as { __copy: Copy }).__copy = { works: false, got: [] }
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: async (x: string) => { if (!copy.works) throw new Error('denied'); copy.got.push(x) } } })
    document.execCommand = () => false
  })
  const NAMES: Record<string, string> = { claude: 'Claude Code', codex: 'Codex', antigravity: 'Antigravity', gemini: 'Gemini CLI', orca: 'Orca' }
  const mac: { has?: string[] } = { has: ['claude', 'gemini', 'orca'] }
  const empty = { projects: [], milestones: [], tasks: [], environments: [] }
  const backend = await mockLive(page, liveState(empty))
  await page.route('**/api/clients', (r) => (mac.has ? r.fulfill({ json: { clients: Object.entries(NAMES).map(([id, name]) => ({
    id, name, tier: 1, category: id === 'orca' ? 'runtime' : 'agent', installed: mac.has!.includes(id), supportsProvision: id !== 'orca', provisioned: false, summary: '', installHint: `去装 ${name}` })) } })
    : r.fulfill({ status: 500, json: {} })))
  const step = (n: number, done: boolean) => page.getByRole('listitem', { name: new RegExp(`^第 ${n} 步 .+，${done ? '已完成' : '未完成'}$`) })
  const refocus = () => page.evaluate(() => window.dispatchEvent(new Event('focus')))
  const title = page.getByRole('heading', { name: '开始使用 Gatehelm' })

  // 缺第二家模型或缺 Orca 都不算齐，Gemini CLI 不能当第二家
  await page.goto('/#/')
  await expect(title).toBeVisible()
  await expect(step(1, false)).toContainText('未检测到')
  await expect(step(1, false)).toContainText('Claude Code')
  mac.has = ['claude', 'codex']
  await button(page, '重新检测').click()
  await expect(step(1, false)).toContainText('去装 Orca')
  await expect(step(2, false)).toBeVisible()
  await expect(step(3, false)).toBeVisible()
  mac.has = ['claude', 'codex', 'orca']
  await refocus() // 装好后切回窗口，自动重读
  await expect(step(1, true)).toBeVisible()
  mac.has = undefined
  await refocus()
  await expect(step(1, false)).toContainText('暂时读不到环境') // 读不到就不能继续显示齐了

  // 复制失败要如实说，成功时逐字一致
  const copied = page.getByText('已复制', { exact: true })
  await button(page, '复制连接提示词').click()
  await expect(page.getByText('⌘C').first()).toBeVisible()
  await expect(copied).toHaveCount(0)
  await page.evaluate(() => { (window as unknown as { __copy: Copy }).__copy.works = true })
  await button(page, '复制连接提示词').click()
  await expect(copied.first()).toBeVisible()
  await button(page, '复制需求提示词').click()
  await expect.poll(() => page.evaluate(() => (window as unknown as { __copy: Copy }).__copy.got)).toEqual([CONNECT, REQUEST])

  backend.state = liveState({ ...empty, projects: [{ ...project, trusted: false }] })
  await backend.push()
  await expect(step(2, true)).toContainText('演示项目')
  await expect(step(3, false)).toBeVisible()
  // 只有主题或只有单独任务，都算已经开始用
  for (const begun of [{ milestones: [topic('DA-T1', 1)] }, { tasks: [task('DA-1', '')] }]) {
    backend.state = liveState({ ...empty, projects: [project] })
    await backend.push()
    await expect(title).toBeVisible()
    backend.state = liveState({ ...empty, projects: [project], ...begun })
    await backend.push()
    await expect(page.getByRole('heading', { name: '项目（1）' })).toBeVisible()
    await expect(title).toHaveCount(0)
  }
  expect(writes).toEqual([])
})
