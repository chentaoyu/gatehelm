import { expect, test, type Page, type Route } from '@playwright/test'
import type { Release } from '../src/model'
import { env, integration, liveState, mockLive, task, topic } from './live-mock'

const problems: string[] = []
test.beforeEach(async ({ page }) => {
  problems.length = 0
  page.on('console', (m) => { if (m.type() === 'error' || m.type() === 'warning') problems.push(m.text()) })
  // WebKit 在画布与提示框同帧改变尺寸时偶发这条无害告警
  page.on('pageerror', (e) => { if (!e.message.includes('ResizeObserver loop completed with undelivered notifications.')) problems.push(e.message) })
})
test.afterEach(() => expect(problems).toEqual([]))

const sleep = (ms: number) => new Promise((done) => setTimeout(done, ms))
const width = (page: Page) => page.viewportSize()!.width

// ---------- Pod 日志 ----------

const pod = (name: string) => ({ name, kind: 'k8s', phase: 'Running', ready: '1/1', restarts: 0, reason: '', node: 'n1', startedAt: '', ip: '', containers: ['api', 'sidecar'] })

async function mockPods(page: Page, delay: (q: URLSearchParams) => number) {
  await mockLive(page)
  const seen = { started: [] as number[], inFlight: 0, peak: 0 }
  await page.route('**/api/services/demo/prod/api/pods', (r) => r.fulfill({ json: { pods: [pod('pod-a'), pod('pod-b')] } }))
  await page.route('**/api/services/demo/prod/api/logs?**', async (r: Route) => {
    const q = new URL(r.request().url()).searchParams
    const n = seen.started.push(Date.now())
    seen.peak = Math.max(seen.peak, ++seen.inFlight)
    const text = `CONTENT ${q.get('pod')} ${q.get('container')} ${q.get('previous') ? 'previous' : 'current'} #${n}`
    await sleep(delay(q))
    seen.inFlight--
    // 页面已经取消的请求无法再应答
    await r.fulfill({ json: { pod: q.get('pod'), container: q.get('container'), previous: false, tail: 200, lines: 1, truncated: false, text } }).catch(() => {})
  })
  await page.goto('/#/service/demo/prod/api')
  return seen
}

test('P1-12 切换 Pod、容器、崩溃前日志时旧内容立即清空', async ({ page }) => {
  let slow = false
  await mockPods(page, () => (slow ? 1500 : 0))
  const log = page.getByLabel('Pod 运行日志')
  await expect(log).toContainText('CONTENT pod-a api current')
  slow = true

  await page.getByRole('button', { name: /pod-b/ }).click()
  await expect(log).toHaveText('加载中…', { timeout: 800 })
  await expect(page.getByText('pod-b / api', { exact: true })).toBeVisible()
  await expect(log).toContainText('CONTENT pod-b api current')

  await page.getByRole('switch').first().click() // 崩溃前日志
  await expect(log).toHaveText('加载中…', { timeout: 800 })
  await expect(log).toContainText('CONTENT pod-b api previous')

  await page.getByLabel('选择容器').click()
  await page.getByTitle('sidecar').click()
  await expect(log).toHaveText('加载中…', { timeout: 800 })
  await expect(log).toContainText('CONTENT pod-b sidecar previous')
})

test('P1-12 迟到的旧 Pod 响应不会覆盖当前 Pod，且在途请求被取消', async ({ page }) => {
  const aborted: string[] = []
  page.on('requestfailed', (r) => aborted.push(r.url()))
  await mockPods(page, (q) => (q.get('pod') === 'pod-a' ? 1500 : 0))
  await page.getByRole('button', { name: /pod-b/ }).click()
  const log = page.getByLabel('Pod 运行日志')
  await expect(log).toContainText('CONTENT pod-b')
  await expect.poll(() => aborted.filter((u) => u.includes('pod=pod-a')).length).toBe(1)
  await page.waitForTimeout(1800)
  await expect(log).toContainText('CONTENT pod-b')
})

test('P1-12 单次请求超过 3 秒的慢集群仍持续刷新且不堆积', async ({ page }) => {
  test.setTimeout(60_000)
  const seen = await mockPods(page, () => 3600)
  const log = page.getByLabel('Pod 运行日志')
  await expect(log).toContainText('#1', { timeout: 8_000 })
  await page.getByRole('switch').last().click() // 3s 追踪
  await expect(log).toContainText('#2', { timeout: 8_000 })
  await expect(log).toContainText('#3', { timeout: 10_000 })
  expect(seen.peak).toBe(1)
  // 上一次完成（3.6s）后再等 3s 才发下一次
  expect(seen.started[2] - seen.started[1]).toBeGreaterThanOrEqual(6400)

  const aborted: string[] = []
  page.on('requestfailed', (r) => aborted.push(r.url()))
  await expect.poll(() => seen.inFlight, { timeout: 8_000 }).toBe(1)
  await page.getByRole('switch').last().click()
  await expect.poll(() => aborted.length).toBe(1)
  const count = seen.started.length
  await page.waitForTimeout(7_000)
  expect(seen.started.length).toBe(count)
  await expect(page.getByText('拉取中…')).toHaveCount(0)
})

// ---------- 需求主题选中态 ----------

const detail = (page: Page, id: string) => page.getByRole('region', { name: `${id} 需求主题详情` })
const listItem = (page: Page, id: string) => page.getByRole('complementary', { name: '需求主题列表' }).getByRole('button', { name: new RegExp(id) })
const mergeNode = (page: Page, n: number) => page.getByRole('button', { name: new RegExp(`INT-${n}.*待确认合入`) })
const mergeButtons = (page: Page) => page.getByRole('button', { name: '仅合入主线' })

test('P1-13 URL 带 ?id= 时左侧列表点击生效并同步 URL', async ({ page }) => {
  await mockLive(page)
  await page.goto('/#/topics?id=DA-T1')
  await expect(detail(page, 'DA-T1')).toBeVisible()
  await listItem(page, 'DA-T2').click()
  await expect(detail(page, 'DA-T2')).toBeVisible()
  await expect(page).toHaveURL(/id=DA-T2/)
  await listItem(page, 'DA-T1').click()
  await expect(detail(page, 'DA-T1')).toBeVisible()
  await expect(page).toHaveURL(/id=DA-T1/)
})

test('P1-14 未带 id 时刷新排序不换主题；换主题立即清掉节点检视', async ({ page }) => {
  const backend = await mockLive(page)
  await page.goto('/#/topics')
  await expect(detail(page, 'DA-T2')).toBeVisible()
  await mergeNode(page, 2).click()
  await expect(mergeButtons(page)).toHaveCount(1)

  const [t1, t2] = backend.state.milestones
  backend.state = { ...backend.state, milestones: [{ ...t1, updatedAt: 3000 }, t2] }
  await backend.push()
  await expect(page.locator('.wb-tlist > li').first()).toContainText('DA-T1')
  await expect(page.locator('section[aria-label="DA-T2 需求主题详情"]')).toBeVisible()
  await expect(mergeButtons(page)).toHaveCount(1)

  await page.evaluate(() => { location.hash = '#/topics?id=DA-T1' })
  await expect(detail(page, 'DA-T1')).toBeVisible()
  await expect(mergeButtons(page)).toHaveCount(0)

  // 当前主题被删除时才换走，检视面板不跟过去
  await mergeNode(page, 1).click()
  await expect(mergeButtons(page)).toHaveCount(1)
  backend.state = { ...backend.state, milestones: [t2] }
  await backend.push()
  await expect(detail(page, 'DA-T2')).toBeVisible()
  await expect(mergeButtons(page)).toHaveCount(0)
})

// ---------- 命令面板 ----------

const composing = (page: Page, key: string, init: { isComposing?: boolean; keyCode?: number }) =>
  page.getByLabel('全局命令搜索').evaluate((el, [k, i]) => {
    el.dispatchEvent(new KeyboardEvent('keydown', { key: k as string, bubbles: true, cancelable: true, ...(i as object) }))
  }, [key, init] as const)

test('P1-15 输入法组词时回车和方向键不触发命令面板', async ({ page }) => {
  await page.goto('/#/topics')
  await page.getByRole('button', { name: '打开命令面板' }).click()
  await page.getByLabel('全局命令搜索').fill('RP-1')
  const on = page.locator('.wb-cmd-list button.on')
  const first = await on.innerText()
  for (const init of [{ isComposing: true }, { keyCode: 229 }]) {
    await composing(page, 'ArrowDown', init)
    await expect(on).toHaveText(first, { useInnerText: true })
    await composing(page, 'Enter', init)
    await expect(page.getByLabel('全局命令搜索')).toBeVisible()
    await expect(page).toHaveURL(/#\/topics$/)
  }
  await page.keyboard.press('ArrowDown')
  await expect(on).not.toHaveText(first, { useInnerText: true })
  await page.keyboard.press('Enter')
  await expect(page).toHaveURL(/#\/task\/RP-1/)
})

test('P2-12 命令面板能搜到第 50 个之后的任务，命中最多展示 30 条', async ({ page }) => {
  await mockLive(page, liveState({ tasks: Array.from({ length: 120 }, (_, i) => task(`DA-${i + 1}`, 'DA-T1')) }))
  await page.goto('/#/topics')
  await page.getByRole('button', { name: '打开命令面板' }).click()
  await page.getByLabel('全局命令搜索').fill('DA-117')
  await expect(page.locator('.wb-cmd-list li')).toHaveCount(1)
  await page.getByLabel('全局命令搜索').fill('任务 DA-')
  await expect(page.locator('.wb-cmd-list li')).toHaveCount(30)
  for (let i = 0; i < 29; i++) await page.keyboard.press('ArrowDown')
  await expect(page.locator('.wb-cmd-list button.on')).toBeInViewport()
})

// ---------- 集成合入面板 ----------

async function openMerge(page: Page, patch: Parameters<typeof liveState>[0]) {
  const backend = await mockLive(page, liveState(patch))
  await page.goto('/#/topics?id=DA-T1')
  await page.getByRole('button', { name: /INT-1/ }).click()
  return backend
}
const oneTopic = (status: Parameters<typeof integration>[2] = {}) => [topic('DA-T1', 1000, { integration: integration(1, 'DA-T1', status) })]

for (const [title, patch, label] of [
  ['环境要求用户批准', { environments: [env({ approve: 'user' })] }, '合入主线（发布将停在待批准）'],
  ['含高风险任务', { environments: [env({ approve: 'agent' })], tasks: [task('DA-1', 'DA-T1', { risk: 'high' })] }, '合入主线（发布将停在待批准）'],
  ['环境允许主会话批准', { environments: [env({ approve: 'agent' })] }, '批准合入主线并部署'],
  ['后台未提供审批配置', { environments: [env()] }, '合入主线并发起发布'],
] as const) {
  test(`P1-3 合入按钮如实说明审批：${title}`, async ({ page }) => {
    await openMerge(page, { milestones: oneTopic(), ...(patch as object) })
    await expect(page.getByRole('button', { name: label, exact: true })).toBeVisible()
    await expect(mergeButtons(page)).toBeVisible()
    // 主题卡片、画布闸门节点和按钮说明不能互相矛盾
    if (label.includes('待批准')) await expect(page.getByText(/自动部署（CD）|自动放行/)).toHaveCount(0)
  })
}

test('P2-13 发布被跳过时展示原因，不再声称已触发部署', async ({ page }) => {
  await openMerge(page, { milestones: oneTopic(), environments: [env({ approve: 'agent' })] })
  await page.route('**/api/do/topic_merge', (r) => r.fulfill({ json: { integration: 'INT-1', status: '已合入', releaseSkipped: '现网服务已是最新，无需重复部署' } }))
  await page.getByRole('button', { name: '批准合入主线并部署' }).click()
  await expect(page.getByText('现网服务已是最新，无需重复部署').first()).toBeVisible()
  await expect(page.getByText('已合入主线，但没有启动部署').first()).toBeVisible()
  await expect(page.getByText(/触发分级部署/)).toHaveCount(0)
})

for (const status of ['合并冲突', '验证失败', '合入失败', '已取消', '待合入', '合并中', '验证中'] as const) {
  test(`P1-7 ${status}时可以重新集成`, async ({ page }) => {
    const run = { id: 'RUN-3', project: 'demo', kind: '验证 · 集成', commit: 'bbbbbbb', trigger: '你', status: '失败' as const, startedAt: 0, steps: [], artifacts: [] }
    await openMerge(page, { milestones: oneTopic({ status, run: 'RUN-3', updatedAt: 1000 }), runs: [run] })
    let called = 0
    await page.route('**/api/do/topic_integrate', (r) => { called++; return r.fulfill({ json: { status: '验证中' } }) })
    await page.getByRole('button', { name: '重新集成验证' }).click()
    await expect.poll(() => called).toBe(1)
  })
}

// ---------- 未验证留痕、触发方式、目标环境 ----------

for (const status of ['待合入', '已合入'] as const) {
  test(`P1-2 ${status}且跳过了验证时看板明确标注未验证`, async ({ page }) => {
    const why = '未验证（用户跳过集成验证）'
    await openMerge(page, { milestones: oneTopic({ status, run: null, error: why }) })
    await expect(page.getByRole('alert').filter({ hasText: why })).toBeVisible()
    await expect(page.locator('.ant-descriptions-item-content').getByText(why)).toBeVisible()
    await expect(page.getByText('交叉验证 ✓')).toHaveCount(0)
    if (width(page) >= 768) await expect(page.locator('.react-flow__node[data-id="merge"]')).toContainText('未验证')
  })
}

for (const [approve, shown, hidden] of [['user', '用户已批准', '纯代码自动放行'], ['agent', '纯代码自动放行（CD）', '用户已批准']] as const) {
  test(`P2-1 部署控制台触发方式：approve=${approve}`, async ({ page }) => {
    await mockLive(page, liveState({
      environments: [env({ approve })],
      releases: [{ id: 'REL-3', project: 'demo', env: 'demo/prod', version: 'v2', commit: 'bbbbbbb', tasks: [], status: '已上线', checks: [], updatedAt: 1, auto: true, by: '你' }],
    }))
    await page.goto('/#/releases')
    const panel = page.getByRole('complementary', { name: /实时运维控制台/ })
    await expect(panel.getByText(`你 · ${shown}`)).toBeVisible()
    await expect(panel.getByText(new RegExp(hidden))).toHaveCount(0)
  })
}

test('P2-2 目标环境不存在时如实告警，不显示成生产环境', async ({ page }) => {
  await mockLive(page, liveState({ milestones: [topic('DA-T1', 1000, { targetEnv: 'stagin' })], environments: [env({ approve: 'agent' })] }))
  await page.goto('/#/topics?id=DA-T1')
  await expect(page.getByText('目标环境「stagin」不存在').first()).toBeVisible()
  await expect(page.getByText(/目标：生产|自动部署（CD）|自动放行/)).toHaveCount(0)
  await page.getByRole('button', { name: /目标环境缺失/ }).click()
  await expect(page.getByText(/无法向它发起发布/)).toBeVisible()
  await expect(page.getByText(/将自动向「生产」/)).toHaveCount(0)
})

// ---------- 画布 ----------

const viewport = (page: Page) => page.locator('.react-flow__viewport').evaluate((e) => (e as HTMLElement).style.transform)

/** 放大并拖动一段，返回用户调整后的视口 */
async function adjust(page: Page) {
  await expect(page.locator('.react-flow__node').first()).toBeVisible()
  const fitted = await viewport(page)
  await page.locator('.react-flow__controls-zoomin').click()
  await page.waitForTimeout(300)
  const box = (await page.locator('.rf-canvas').boundingBox())!
  await page.mouse.move(box.x + 8, box.y + box.height / 2)
  await page.mouse.down()
  await page.mouse.move(box.x + 48, box.y + box.height / 2 + 12, { steps: 5 })
  await page.mouse.up()
  const moved = await viewport(page)
  expect(moved).not.toBe(fitted)
  return { fitted, moved }
}

test('P2-11 主题画布：打开检视和任务变化不重置视口，复位按钮与切换主题才适配', async ({ page }) => {
  test.skip(width(page) < 768, '窄屏降级为纵向列表')
  const backend = await mockLive(page)
  await page.goto('/#/topics?id=DA-T1')
  const { fitted, moved } = await adjust(page)

  await page.getByRole('button', { name: /DA-T1 主题 DA-T1/ }).click()
  await page.waitForTimeout(400)
  expect(await viewport(page)).toBe(moved)

  backend.state = { ...backend.state, tasks: [...backend.state.tasks, task('DA-3', 'DA-T1', { status: 'running' })] }
  await backend.push()
  await expect(page.locator('.react-flow__node[data-id="task:DA-3"]')).toBeVisible()
  await page.waitForTimeout(400)
  expect(await viewport(page)).toBe(moved)

  await page.locator('.react-flow__controls-fitview').click()
  await expect.poll(() => viewport(page)).not.toBe(moved)

  await listItem(page, 'DA-T2').click()
  await expect.poll(() => viewport(page)).toBe(fitted)
})

const rect = (page: Page, selector: string) => page.locator(selector).evaluateAll((els) => els.map((e) => {
  const r = e.getBoundingClientRect()
  return { id: e.getAttribute('data-id') ?? '', left: r.left, right: r.right, top: r.top, bottom: r.bottom }
}))

test('P2-11 部署画布：首屏工位完整、控件不挡卡片、点击节点保留视口', async ({ page }) => {
  test.skip(width(page) < 768, '窄屏降级为状态格')
  await mockLive(page)
  await page.goto('/#/releases')
  await expect(page.locator('.react-flow__node[data-id="infra:数据库"]')).toBeVisible()
  await page.waitForTimeout(500)
  const [canvas] = await rect(page, '.rf-canvas')
  const [controls] = await rect(page, '.react-flow__controls')
  const nodes = await rect(page, '.react-flow__node')
  for (const n of nodes) {
    expect(n.left, n.id).toBeGreaterThanOrEqual(canvas.left)
    expect(n.right, n.id).toBeLessThanOrEqual(canvas.right)
    expect(n.top, n.id).toBeGreaterThanOrEqual(canvas.top)
    expect(n.bottom, n.id).toBeLessThanOrEqual(canvas.bottom)
    const covered = n.left < controls.right && n.right > controls.left && n.top < controls.bottom && n.bottom > controls.top
    expect(covered, `控件遮挡 ${n.id}`).toBe(false)
  }
  expect(controls.left - canvas.left).toBeGreaterThan((canvas.right - canvas.left) / 2)

  const { moved } = await adjust(page)
  await page.getByRole('button', { name: '节点 增量构建与检查' }).click()
  await page.waitForTimeout(400)
  expect(await viewport(page)).toBe(moved)
})

test('部署画布：单轨加一条总干线，服务卡片不连线，目标服务高亮', async ({ page }) => {
  test.skip(width(page) < 768, '窄屏降级为状态格')
  const services = ['api', 'web', 'worker', 'sync', 'pdf', 'gateway']
  await mockLive(page, liveState({
    releases: [{ id: 'REL-5', project: 'demo', env: 'demo/prod', version: 'v2', commit: 'bbbbbbb', tasks: [], status: '部署中', checks: [], updatedAt: 1, services }],
  }))
  await page.goto('/#/releases')
  const node = (id: string) => page.locator(`.react-flow__node[data-id="${id}"]`)
  await expect(node('zone:infra')).toBeVisible()
  await expect(page.locator('.react-flow__edge')).toHaveCount(6)
  await expect(page.locator('.react-flow__edge[data-id="rollout->fleet"]')).toHaveCount(1)
  await expect(page.locator('.df-node.is-target')).toHaveCount(services.length)
  await expect(page.locator('.df-node.kind-service .react-flow__handle, .df-node.kind-infra .react-flow__handle')).toHaveCount(0)
  await expect(node('zone:fleet')).toHaveCSS('pointer-events', 'none')

  // 单轨 5 段是直线：包围盒有一边近似为零
  const bends = await page.locator('.react-flow__edge:not([data-id="rollout->fleet"]) .react-flow__edge-path').evaluateAll((els) => els.map((e) => {
    const b = (e as SVGPathElement).getBBox()
    return Math.min(b.width, b.height)
  }))
  expect(bends).toHaveLength(5)
  for (const bend of bends) expect(bend).toBeLessThan(1)

  // 总干线只向下、向左单折一次，不回绕
  const bus = await page.locator('.react-flow__edge[data-id="rollout->fleet"] .react-flow__edge-path').evaluate((e) => {
    const path = e as SVGPathElement
    const total = path.getTotalLength()
    return Array.from({ length: 201 }, (_, i) => path.getPointAtLength((total * i) / 200)).map((p) => ({ x: p.x, y: p.y }))
  })
  for (let i = 1; i < bus.length; i++) {
    expect(bus[i].y - bus[i - 1].y).toBeGreaterThanOrEqual(-0.1)
    expect(bus[i].x - bus[i - 1].x).toBeLessThanOrEqual(0.1)
  }

  // 两个分组框对齐单轨中轴且不超出单轨
  const mid = (r: { left: number; right: number }) => (r.left + r.right) / 2
  const [first] = await rect(page, '.react-flow__node[data-id="st:source"]')
  const [last] = await rect(page, '.react-flow__node[data-id="st:rollback"]')
  for (const zone of await rect(page, '.react-flow__node-zone')) {
    expect(Math.abs(mid(zone) - (first.left + last.right) / 2), zone.id).toBeLessThan(1)
    expect(zone.left, zone.id).toBeGreaterThanOrEqual(first.left)
    expect(zone.right, zone.id).toBeLessThanOrEqual(last.right)
  }

  const [fleet] = await rect(page, '.react-flow__node[data-id="zone:fleet"]')
  const [infra] = await rect(page, '.react-flow__node[data-id="zone:infra"]')
  expect(fleet.bottom).toBeLessThanOrEqual(infra.top)
  for (const [zone, selector] of [[fleet, '[data-id^="svc:"]'], [infra, '[data-id^="infra:"]']] as const) {
    for (const card of await rect(page, `.react-flow__node${selector}`)) {
      expect(card.left, card.id).toBeGreaterThan(zone.left)
      expect(card.right, card.id).toBeLessThan(zone.right)
      expect(card.top, card.id).toBeGreaterThan(zone.top)
      expect(card.bottom, card.id).toBeLessThan(zone.bottom)
    }
  }
  // 卡片固定高度下文字与徽章不被裁掉
  const clipped = await page.locator('.df-node .rf-stage-btn').evaluateAll((els) => els.filter((e) => e.scrollHeight > e.clientHeight).length)
  expect(clipped).toBe(0)

  await page.getByRole('button', { name: '节点 api' }).click()
  await expect(page.getByRole('complementary', { name: /实时运维控制台/ })).toContainText('api')
})

test('部署画布：窄屏降级清单保留 ROLLOUT 工位、不含分组框、不横向溢出', async ({ page }) => {
  test.skip(width(page) >= 768, '宽屏走画布')
  await mockLive(page)
  await page.goto('/#/releases')
  await expect(page.getByRole('button', { name: '节点 集群滚动更新' })).toBeVisible()
  await expect(page.getByRole('button', { name: '节点 数据库' })).toBeVisible()
  await expect(page.getByRole('button', { name: /节点 (托管应用机房|第三方只读基建区)/ })).toHaveCount(0)
  await expect(page.getByText('线上应用与基建（11）')).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0)
})

// ---------- 「等你处理」抽屉跳转 ----------

const release = (n: number, patch: Partial<Release> = {}): Release => ({
  id: `REL-${n}`, project: 'demo', env: 'demo/prod', version: `v${n}`, commit: 'bbbbbbb', tasks: [], status: '待批准', checks: [], updatedAt: n, approver: 'user',
  rollbackTo: { version: 'v1', commit: 'aaaaaaa' }, ...patch,
})
const staging = env({ id: 'demo/staging', name: '预发', production: false })
const drawer = (page: Page) => page.getByRole('dialog', { name: /等你处理/ })
const opsPanel = (page: Page) => page.getByRole('complementary', { name: /实时运维控制台/ })
const openInbox = (page: Page) => page.getByRole('button', { name: /^等你处理 \d/ }).click()
const approve = (page: Page) => opsPanel(page).getByRole('button', { name: '批准部署' })

test('已在部署页时点「查看并批准」：抽屉关闭并锁定目标发布单，手动切换后不被拉回', async ({ page }) => {
  await mockLive(page, liveState({ environments: [env({ approve: 'user' }), staging], releases: [release(11), release(12, { approver: 'agent' })] }))
  await page.goto('/#/releases')
  await expect(opsPanel(page)).toContainText('REL-12 · v12')

  await openInbox(page)
  const button = drawer(page).getByRole('button', { name: '查看并批准' })
  expect((await button.boundingBox())!.height).toBeLessThan(40) // 不折行
  await button.click()
  await expect(drawer(page)).toBeHidden()
  await expect(page).toHaveURL(/release=REL-11/)
  await expect(opsPanel(page)).toContainText('REL-11 · v11')
  await expect(approve(page)).toBeInViewport()
  await expect(approve(page)).toBeEnabled()

  // 参数和路径都没变时再点一次，抽屉同样收起
  await openInbox(page)
  await drawer(page).getByRole('button', { name: '查看并批准' }).click()
  await expect(drawer(page)).toBeHidden()

  await page.getByRole('tab', { name: /预发/ }).click()
  await expect(page).not.toHaveURL(/release=/)
  await expect(page.getByRole('tab', { name: /预发/ })).toHaveAttribute('aria-selected', 'true')
  await page.getByRole('tab', { name: /生产/ }).click()
  await expect(opsPanel(page)).toContainText('REL-12 · v12')

  await openInbox(page)
  await drawer(page).getByRole('button', { name: '查看并批准' }).click()
  await expect(opsPanel(page)).toContainText('REL-11 · v11')
  await page.getByRole('button', { name: /增量构建与检查/ }).click()
  await expect(page).not.toHaveURL(/release=/)
  await expect(opsPanel(page)).toContainText('增量构建与检查')
})

test('?release= 指向其他环境且被项目筛选过滤时，同步切换项目和环境', async ({ page }) => {
  const base = liveState({ environments: [env(), staging], releases: [release(11, { env: 'demo/staging' })] })
  await mockLive(page, { ...base, projects: [...base.projects, { ...base.projects[0], id: 'other', name: '另一个项目' }] })
  await page.goto('/#/releases')
  await page.getByRole('combobox', { name: '选择项目' }).click()
  await page.getByTitle('另一个项目').click()
  await page.evaluate(() => { location.hash = '#/releases?release=REL-11' })
  await expect(page.getByRole('tab', { name: /预发/ })).toHaveAttribute('aria-selected', 'true')
  await expect(opsPanel(page)).toContainText('REL-11 · v11')
})

test('已在主题页时点抽屉里另一主题的链接，抽屉立即关闭', async ({ page }) => {
  await mockLive(page)
  await page.goto('/#/topics?id=DA-T2')
  await openInbox(page)
  const link = drawer(page).getByRole('listitem').filter({ hasText: 'INT-1' }).getByRole('link', { name: '前往画布合入并部署' })
  await link.click()
  await expect(drawer(page)).toBeHidden()
  await expect(detail(page, 'DA-T1')).toBeVisible()

  await openInbox(page)
  await link.click() // 已经在目标主题上
  await expect(drawer(page)).toBeHidden()
})

// ---------- 顶栏刷新按钮 ----------

const refreshButton = (page: Page) => page.getByRole('button', { name: '刷新页面与数据' })
const overflow = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth - innerWidth)
/** 整页重载后 window 上的记号会消失 */
const markPage = (page: Page) => page.evaluate(() => { (window as unknown as { __kept?: boolean }).__kept = true })
const kept = (page: Page) => page.evaluate(() => !!(window as unknown as { __kept?: boolean }).__kept).catch(() => true)
async function expectReload(page: Page) {
  await expect.poll(() => kept(page)).toBe(false)
  await expect(refreshButton(page)).toBeVisible()
}

async function openLive(page: Page) {
  const backend = await mockLive(page)
  await page.goto('/#/')
  await expect(refreshButton(page)).toBeVisible()
  const seen = { state: [] as string[] }
  page.on('request', (r) => { if (new URL(r.url()).pathname === '/api/state') seen.state.push(r.method()) })
  await markPage(page)
  return { backend, seen }
}

test('刷新按钮在各宽度可见、顶栏不横向溢出，手机宽度单行且只留图标', async ({ page }) => {
  await openLive(page)
  expect(await overflow(page)).toBeLessThanOrEqual(0)
  const label = page.locator('.wb-refresh-txt')
  if (width(page) > 640) await expect(label).toBeVisible()
  else {
    await expect(label).toBeHidden()
    expect((await page.locator('.wb-top').boundingBox())!.height).toBeLessThan(50)
  }
  const box = (await refreshButton(page).boundingBox())!
  expect(box.x + box.width).toBeLessThanOrEqual(width(page))
})

test('前端版本未变时点击刷新只拉取最新状态并更新视图', async ({ page }) => {
  const { backend, seen } = await openLive(page)
  await expect(page.getByRole('button', { name: '等你处理 2' })).toBeVisible()
  backend.state = { ...backend.state, projects: [...backend.state.projects, { ...backend.state.projects[0], id: 'xunyan', name: 'xunyan', trusted: false }] }
  await refreshButton(page).click()
  await expect(page.getByRole('button', { name: '等你处理 3' })).toBeVisible()
  await expect(page.getByText('已刷新最新状态')).toBeVisible()
  expect(seen.state).toEqual(['GET'])
  expect(await kept(page)).toBe(true)
})

/** 让刷新时探测到的首页换成另一套前端资源；页面导航本身不受影响 */
const serveHome = (page: Page, change: (html: string) => string) => page.route((u) => u.pathname === '/', async (r) => {
  if (r.request().resourceType() !== 'fetch') return r.fallback()
  await r.fulfill({ contentType: 'text/html', body: change(await (await r.fetch()).text()) })
})
for (const [title, change, modifiers] of [
  ['服务端换了脚本包', (html: string) => html.replace(/\/assets\/[^"]+\.js/, '/assets/index-next.js'), []],
  ['只有样式包变化', (html: string) => html.replace(/\/assets\/[^"]+\.css/, '/assets/index-next.css'), []],
  ['按住 Shift', undefined, ['Shift']],
] as const) {
  test(`${title}时点击刷新整页重载`, async ({ page }) => {
    await openLive(page)
    if (change) await serveHome(page, change)
    await refreshButton(page).click({ modifiers: [...modifiers] })
    await expectReload(page)
  })
}

test('断线且服务不可达时点击刷新留在页面内并提示，恢复后再点才重载', async ({ page }) => {
  const { backend } = await openLive(page)
  let navigations = 0
  page.on('request', (r) => { if (r.isNavigationRequest()) navigations++ })
  let down: 'refused' | 'bad-gateway' = 'refused'
  const outage = (r: Route) => (down === 'refused' ? r.abort('connectionrefused') : r.fulfill({ status: 502, body: 'bad gateway' }))
  await page.route('**/*', outage)
  await backend.push()
  await expect(page.getByText(/连接已断开/)).toBeVisible()

  for (const mode of ['refused', 'bad-gateway'] as const) {
    down = mode
    await refreshButton(page).click()
    await expect(page.getByText(/刷新失败：服务暂时连不上/).last()).toBeVisible()
    await expect(refreshButton(page)).not.toHaveClass(/ant-btn-loading/)
  }
  expect(navigations).toBe(0)
  expect(await kept(page)).toBe(true)
  await expect(refreshButton(page)).toBeVisible()
  // 上面是故意制造的网络错误，浏览器会把它们记到控制台
  problems.splice(0, problems.length, ...problems.filter((p) => !/Failed to load resource|Could not connect|connection ?refused|502/i.test(p)))

  await page.unroute('**/*', outage)
  await refreshButton(page).click()
  await expectReload(page)
  await expect(page.getByText(/连接已断开/)).toHaveCount(0)
})

test('同一时刻连点两次刷新只发起一次', async ({ page }) => {
  const { seen } = await openLive(page)
  let probes = 0
  page.on('request', (r) => { if (new URL(r.url()).pathname === '/') probes++ })
  await refreshButton(page).evaluate((b: HTMLElement) => { b.click(); b.click() })
  await expect(page.getByText('已刷新最新状态')).toHaveCount(1)
  await page.waitForTimeout(300)
  expect(probes).toBe(1)
  expect(seen.state).toEqual(['GET'])
})

test('刷新失败时提示错误，且不重复并发请求', async ({ page }) => {
  const { seen } = await openLive(page)
  await page.route('**/api/state', async (r) => { await sleep(500); await r.fulfill({ contentType: 'application/json', body: '{' }) })
  await refreshButton(page).click()
  await refreshButton(page).click()
  await expect(page.getByText(/刷新失败/)).toBeVisible()
  await expect(page.getByText('已刷新最新状态')).toHaveCount(0)
  expect(seen.state).toEqual(['GET'])
})

test('原型模式点击刷新给出提示', async ({ page }) => {
  await page.goto('/#/')
  await refreshButton(page).click()
  await expect(page.getByText('已刷新', { exact: true })).toBeVisible()
  expect(await overflow(page)).toBeLessThanOrEqual(0)
})
