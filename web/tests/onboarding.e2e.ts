import { expect, test, type Page } from '@playwright/test'
import type { DeliveryMode, Project } from '../src/model'
import { integration, liveState, mockLive, probeResult, project, scaffoldInfo, task, topic } from './live-mock'

const problems: string[] = []
/** 用例里故意让后台拒绝时，浏览器会自己记一条资源加载失败 */
let expectedFailures = false
test.beforeEach(async ({ page }) => {
  problems.length = 0
  expectedFailures = false
  page.on('console', (m) => {
    if (m.type() !== 'error' && m.type() !== 'warning') return
    if (expectedFailures && m.text().startsWith('Failed to load resource')) return
    problems.push(m.text())
  })
  page.on('pageerror', (e) => { if (!e.message.includes('ResizeObserver loop completed with undelivered notifications.')) problems.push(e.message) })
})
test.afterEach(() => expect(problems).toEqual([]))

const overflow = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth - innerWidth)
/** 页面和弹窗内部都不能横向溢出 */
async function fits(page: Page) {
  expect(await overflow(page)).toBeLessThanOrEqual(0)
  const wide = await page.locator('.ant-modal-container:visible').evaluateAll((els) => els.flatMap((box) => {
    const edge = box.getBoundingClientRect()
    return [...box.querySelectorAll('.ob-panel, .ob-mode, .ob-row, .gh-cmd, textarea, input, button, .ant-descriptions, .ant-alert')]
      .filter((e) => { const r = e.getBoundingClientRect(); return r.width > 0 && (r.right > edge.right + 1 || r.left < edge.left - 1) })
      .map((e) => `${e.tagName}.${e.className}`)
  }))
  expect(wide).toEqual([])
}
const shot = (page: Page, name: string) => page.screenshot({ path: `/tmp/ap-shots/${test.info().project.name}_ob_${name}.png` })

const wizard = (page: Page) => page.getByRole('dialog', { name: '导入项目' })
const configDialog = (page: Page) => page.getByRole('dialog', { name: /^配置与编排/ })
const trustDialog = (page: Page) => page.getByRole('dialog', { name: /^确认信任/ })
const card = (page: Page, text: string) => page.locator('.ob-card', { hasText: text })
const next = (page: Page) => wizard(page).getByRole('button', { name: '下一步' })
const mode = (page: Page, name: RegExp) => wizard(page).getByRole('radio', { name })

async function openWizard(page: Page, path: string) {
  await page.getByRole('button', { name: '导入项目' }).click()
  await wizard(page).getByLabel('目录', { exact: true }).fill(path)
}

const stubClipboard = (page: Page) => page.addInitScript(() => {
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: async (t: string) => { (window as unknown as { __copied: string }).__copied = t } } })
})
const copied = (page: Page) => page.evaluate(() => (window as unknown as { __copied: string }).__copied)

// ---------- 原型模式 ----------

test('原型模式：扫描、选形态、填参数、导入，再打开配置与编排', async ({ page }) => {
  await page.goto('/#/')
  await openWizard(page, '/tmp/sample-service')
  await expect(next(page)).toBeDisabled()
  await wizard(page).getByRole('button', { name: '扫描技术栈' }).click()
  const scanned = wizard(page).getByRole('region', { name: '扫描结果' })
  await expect(scanned).toContainText('Node · pnpm')
  await expect(scanned).toContainText('测试文件 12 个')
  await expect(scanned).toContainText('推荐交付形态：Docker Compose')
  await expect(wizard(page).getByLabel('名称')).toHaveValue('sample-service')
  await fits(page)
  await shot(page, 'step1')

  await next(page).click()
  await expect(wizard(page).getByRole('radio')).toHaveCount(6)
  await expect(wizard(page).locator('.ob-mode', { hasText: '推荐' })).toContainText('Docker Compose')
  await mode(page, /^本地服务/).check()
  await wizard(page).getByLabel('健康检查 URL（可选）').fill('http://127.0.0.1:8000/health')
  await wizard(page).getByLabel('启动命令（可选）').fill('pnpm start')
  await wizard(page).getByText('预览 project.yaml 草案').click()
  await expect(wizard(page).getByLabel('project.yaml 草案')).toContainText('delivery_mode: local_service')
  await fits(page)
  await shot(page, 'step2')

  await next(page).click()
  await expect(wizard(page)).toContainText('pnpm start')
  await fits(page)
  await wizard(page).getByRole('button', { name: '确认导入' }).click()
  await expect(wizard(page)).toContainText('已导入：sample-service')
  await fits(page)
  await wizard(page).getByRole('button', { name: '打开配置与编排' }).click()

  await expect(configDialog(page)).toContainText('技术栈指纹')
  await expect(card(page, '/tmp/sample-service')).toContainText('本地服务')
  await fits(page)
  await shot(page, 'agent')
  await configDialog(page).getByRole('tab', { name: 'YAML 配置与校验' }).click()
  await expect(configDialog(page).getByLabel('project.yaml 内容')).toHaveValue(/delivery_mode: local_service/)
  await configDialog(page).getByRole('button', { name: '校验配置' }).click()
  await expect(configDialog(page).getByRole('region', { name: '校验结果' })).toContainText('单元测试')
  await fits(page)
  await shot(page, 'yaml')
})

test('原型模式：缺名称时不能直接导入；重新打开向导从头开始', async ({ page }) => {
  await page.goto('/#/')
  await openWizard(page, '/tmp/no-name')
  await wizard(page).getByRole('button', { name: '导入', exact: true }).click()
  await expect(wizard(page).getByRole('alert').filter({ hasText: '请填写名称' })).toBeVisible()
  await wizard(page).getByRole('button', { name: '取消' }).click()
  await expect(wizard(page)).toBeHidden()
  await page.getByRole('button', { name: '导入项目' }).click()
  await expect(wizard(page).getByLabel('目录', { exact: true })).toHaveValue('')
  await expect(wizard(page).getByRole('alert')).toHaveCount(0)
})

test('桌面端：选择文件夹后填入目录和名称，手填过的名称不被覆盖', async ({ page }) => {
  await page.addInitScript(() => {
    let n = 0
    Object.assign(window, { __TAURI__: { core: { invoke: async () => `/tmp/picked-${++n}` } } })
  })
  await page.goto('/#/')
  await page.getByRole('button', { name: '导入项目' }).click()
  const pick = wizard(page).getByRole('button', { name: '选择文件夹' })
  await pick.click()
  await expect(wizard(page).getByLabel('目录', { exact: true })).toHaveValue('/tmp/picked-1')
  await expect(wizard(page).getByLabel('名称')).toHaveValue('picked-1')
  await pick.click()
  await expect(wizard(page).getByLabel('名称')).toHaveValue('picked-2')
  await wizard(page).getByLabel('名称').fill('我起的名字')
  await pick.click()
  await expect(wizard(page).getByLabel('目录', { exact: true })).toHaveValue('/tmp/picked-3')
  await expect(wizard(page).getByLabel('名称')).toHaveValue('我起的名字')
})

// ---------- 真实数据源 ----------

/** 记录写请求，并像后台一样修改状态 */
async function mockBackend(page: Page, patch: Partial<Project> = {}) {
  const backend = await mockLive(page, liveState({ projects: [{ ...project, deliveryMode: 'merge_only', configYaml: 'id: demo\n', configHash: 'hash-1', testCommand: '测试（pnpm test）', ...patch }] }))
  const posts: { path: string; body: Record<string, string>; web?: string }[] = []
  /** 读取编排信息的请求带的 X-AP-Web 头 */
  const reads: (string | undefined)[] = []
  const setProject = (change: Partial<Project>) => { backend.state = { ...backend.state, projects: backend.state.projects.map((p) => (p.id === 'demo' ? { ...p, ...change } : p)) } }
  await page.route('**/api/projects/demo/scaffold', (r) => {
    reads.push(r.request().headers()['x-ap-web'])
    return r.fulfill({ json: scaffoldInfo() })
  })
  await page.route('**/api/projects/probe', async (r) => {
    const body = r.request().postDataJSON() as { path: string; deliveryMode?: DeliveryMode }
    posts.push({ path: 'probe', body, web: r.request().headers()['x-ap-web'] })
    if (body.path.includes('slow')) await new Promise((done) => setTimeout(done, 1500))
    if (body.path.includes('broken')) return r.fulfill({ status: 409, json: { error: '不是 Git 仓库的根目录' } })
    // 页面已经不需要的响应可能无法应答
    const warnings = body.deliveryMode === 'package_release' ? ['没有找到发包脚本'] : []
    await r.fulfill({ json: probeResult(body.deliveryMode, { name: body.path.split('/').pop()!, warnings }) }).catch(() => {})
  })
  await page.route('**/api/do/**', async (r) => {
    const name = new URL(r.request().url()).pathname.split('/').pop()!
    const body = r.request().postDataJSON() as Record<string, string>
    posts.push({ path: name, body, web: r.request().headers()['x-ap-web'] })
    if (name === 'project_add') {
      backend.state = { ...backend.state, projects: [...backend.state.projects, { ...project, id: 'added', name: body.name, path: body.path, trusted: false, deliveryMode: 'package_release', configYaml: 'id: added\n' }] }
      return r.fulfill({ json: { project: 'added' } })
    }
    if (name === 'project_scaffold_run') {
      setProject({ configYaml: 'id: demo\n# 草案\n', configHash: 'hash-2', trusted: false })
      return r.fulfill({ json: { ok: true, project: 'demo', agent: body.agent, deliveryMode: 'kubernetes', yaml: 'id: demo\n# 草案\n', configHash: 'hash-2', trusted: false, warnings: ['请核对镜像名'] } })
    }
    if (name === 'project_config_save') {
      setProject({ configYaml: body.yaml_text, configHash: 'hash-3', trusted: false, configError: undefined })
      return r.fulfill({ json: { ok: true, project: 'demo', deliveryMode: 'merge_only', configHash: 'hash-3', trusted: false } })
    }
    if (name === 'project_validate') return r.fulfill({ json: { ok: true, project: 'demo', deliveryMode: 'merge_only', verifySteps: ['单元测试'], environments: [], warnings: ['没有部署环境'], configHash: 'hash-3' } })
    if (name === 'trust') setProject({ trusted: true })
    await r.fulfill({ json: { ok: true } })
  })
  return Object.assign(backend, { posts, reads, setProject })
}

test('真实后台：切换形态重新扫描，导入请求只带该形态的参数', async ({ page }) => {
  const backend = await mockBackend(page)
  await page.goto('/#/')
  await openWizard(page, '/tmp/fresh-lib')
  await wizard(page).getByLabel('目录', { exact: true }).press('Enter')
  await expect(wizard(page).getByRole('region', { name: '扫描结果' })).toContainText('2 个未提交改动不会带入')
  await next(page).click()
  await mode(page, /^本地服务/).check()
  await wizard(page).getByLabel('启动命令（可选）').fill('不该带上')
  await mode(page, /^客户端/).check()
  await expect(wizard(page).getByRole('region', { name: '配置预览' })).toContainText('步骤-package_release')
  await expect(wizard(page).getByRole('region', { name: '配置预览' })).toContainText('没有找到发包脚本')
  await wizard(page).getByLabel('发布命令（可选）').fill('  make release  ')
  await next(page).click()
  await wizard(page).getByRole('button', { name: '确认导入' }).click()
  await expect(wizard(page)).toContainText('已导入：fresh-lib')

  expect(backend.posts.map((p) => [p.path, p.web, p.body])).toEqual([
    ['probe', '1', { path: '/tmp/fresh-lib' }],
    ['probe', '1', { path: '/tmp/fresh-lib', deliveryMode: 'local_service' }],
    ['probe', '1', { path: '/tmp/fresh-lib', deliveryMode: 'package_release' }],
    ['project_add', '1', { name: 'fresh-lib', path: '/tmp/fresh-lib', delivery_mode: 'package_release', release_cmd: 'make release' }],
  ])
  await wizard(page).getByRole('button', { name: '确认信任' }).click()
  await expect(trustDialog(page)).toContainText('fresh-lib')
})

test('真实后台：改了目录后丢弃迟到的扫描结果；扫描失败显示原因', async ({ page }) => {
  await mockBackend(page)
  await page.goto('/#/')
  await openWizard(page, '/tmp/slow-repo')
  await wizard(page).getByRole('button', { name: '扫描技术栈' }).click()
  await wizard(page).getByLabel('目录', { exact: true }).fill('/tmp/other-repo')
  await page.waitForTimeout(2000)
  await expect(wizard(page).getByRole('region', { name: '扫描结果' })).toHaveCount(0)
  await expect(next(page)).toBeDisabled()

  expectedFailures = true
  await wizard(page).getByLabel('目录', { exact: true }).fill('/tmp/broken')
  await wizard(page).getByRole('button', { name: '扫描技术栈' }).click()
  await expect(wizard(page).getByRole('alert')).toContainText('不是 Git 仓库的根目录')
  await expect(next(page)).toBeDisabled()
  await fits(page)
})

test('真实后台：复制提示词、调用 Agent 起草、改 YAML 保存校验，再确认信任', async ({ page }) => {
  await stubClipboard(page)
  const backend = await mockBackend(page)
  await page.goto('/#/')
  await card(page, '演示项目').getByRole('button', { name: '配置与编排' }).click()
  const dialog = configDialog(page)
  await expect(dialog).toContainText('Claude Code · 已安装')
  await expect(dialog).toContainText('Codex · 未安装')
  expect(backend.reads).toEqual(['1'])
  await dialog.getByRole('button', { name: '复制引导提示词' }).click()
  await expect(dialog.getByRole('button', { name: '已复制' })).toBeVisible()
  expect(await copied(page)).toBe(scaffoldInfo().prompt)
  await dialog.getByRole('button', { name: '复制校验命令' }).click()
  await expect.poll(() => copied(page)).toBe('ap project validate demo')
  await fits(page)

  await dialog.getByLabel('补充要求').fill('只部署 api')
  await dialog.getByLabel('目标交付形态').click()
  await page.getByTitle('Kubernetes 集群').click()
  await dialog.getByRole('button', { name: '调用 Agent 起草配置' }).click()
  await expect(dialog.getByRole('tab', { name: 'YAML 配置与校验' })).toHaveAttribute('aria-selected', 'true')
  await expect(dialog.getByText('草案已保存，须人工核对后点确认信任')).toBeVisible()
  await expect(dialog).toContainText('请核对镜像名')
  const yaml = dialog.getByLabel('project.yaml 内容')
  await expect(yaml).toHaveValue('id: demo\n# 草案\n')
  expect(backend.posts.at(-1)).toEqual({ path: 'project_scaffold_run', web: '1', body: { project: 'demo', agent: 'claude', delivery_mode: 'kubernetes', notes: '只部署 api' } })

  const save = dialog.getByRole('button', { name: '保存草案' })
  const check = dialog.getByRole('button', { name: '校验配置' })
  const trust = dialog.getByRole('button', { name: '去确认信任' })
  await expect(save).toBeDisabled()
  await yaml.fill('id: demo\n# 手改\n')
  await expect(check).toBeDisabled()
  await expect(trust).toBeDisabled()

  // 别处也改了配置：提示覆盖风险，保留正在编辑的内容
  backend.setProject({ configYaml: 'id: demo\n# 别处\n' })
  await backend.push()
  await expect(dialog.getByText('配置已在别处改动，保存会覆盖那些改动')).toBeVisible()
  await expect(yaml).toHaveValue('id: demo\n# 手改\n')

  await save.click()
  await expect(dialog.getByText('未保存', { exact: true })).toHaveCount(0)
  expect(backend.posts.at(-1)!.body).toEqual({ project: 'demo', yaml_text: 'id: demo\n# 手改\n' })
  await check.click()
  const result = dialog.getByRole('region', { name: '校验结果' })
  await expect(result).toContainText('单元测试')
  await expect(result).toContainText('没有部署环境')
  await fits(page)

  await trust.click()
  await expect(dialog).toBeHidden()
  await trustDialog(page).getByRole('button', { name: '确认信任' }).click()
  await expect(trustDialog(page)).toBeHidden()
  expect(backend.posts.at(-1)).toMatchObject({ path: 'trust', body: { project: 'demo', seen: 'hash-3' } })
})

test('确认信任窗口展示配置错误，修好后回来按新配置确认', async ({ page }) => {
  const backend = await mockBackend(page, { trusted: false, configError: '项目配置没有验证步骤', testCommand: undefined })
  await page.goto('/#/')
  await card(page, '演示项目').getByRole('button', { name: '确认信任' }).click()
  await expect(trustDialog(page)).toContainText('项目配置没有验证步骤')
  await expect(trustDialog(page).getByRole('button', { name: '确认信任' })).toBeDisabled()
  await fits(page)
  await trustDialog(page).getByRole('button', { name: '配置与 Agent 编排' }).click()
  await configDialog(page).getByRole('tab', { name: 'YAML 配置与校验' }).click()
  await expect(configDialog(page)).toContainText('当前配置有误')
  await expect(configDialog(page).getByRole('button', { name: '去确认信任' })).toBeDisabled()
  await configDialog(page).getByLabel('project.yaml 内容').fill('id: demo\nverify: []\n')
  await configDialog(page).getByRole('button', { name: '保存草案' }).click()
  await configDialog(page).getByRole('button', { name: '去确认信任' }).click()
  await expect(configDialog(page)).toBeHidden()
  await trustDialog(page).getByRole('button', { name: '确认信任' }).click()
  await expect(trustDialog(page)).toBeHidden()
  expect(backend.posts.at(-1)).toMatchObject({ path: 'trust', body: { seen: 'hash-3' } })
})

// ---------- 纯代码合并交付 ----------

const mergeOnlyState = () => liveState({
  projects: [{ ...project, deliveryMode: 'merge_only' }],
  environments: [],
  milestones: [topic('DA-T1', 1000, {
    integration: integration(1, 'DA-T1', { status: '已合入', mergedBy: '你' }),
    deploy: { state: '未部署', liveTasks: 0, closedTasks: 1, totalTasks: 1, releases: [] },
  })],
  tasks: [task('DA-1', 'DA-T1')],
})

test('合并交付项目：总览、三阶段画布、部署页', async ({ page }) => {
  await mockLive(page, mergeOnlyState())
  await page.goto('/#/')
  await expect(card(page, '演示项目')).toContainText('仅合并')
  await expect(card(page, '演示项目')).toContainText('交付方式：测试通过合入主线即完成')
  await expect(card(page, '演示项目')).not.toContainText('还没有配置部署环境')
  await expect(card(page, '演示项目')).not.toContainText('未部署')
  await fits(page)

  await page.goto('/#/topics')
  const main = page.locator('main')
  await expect(main.getByText('三阶段交付流水线')).toBeVisible()
  await expect(main.getByText('已合入主线 · 交付完成')).toBeVisible()
  await expect(main.getByText('已合入交付').first()).toBeVisible()
  await expect(main.getByText('未部署')).toHaveCount(0)
  await expect(main.getByText('3. 集成合入交付')).toBeVisible()
  await expect(main.getByText(/4\. 构建与闸门|5\. 生产与自愈|SELF-HEAL|自动放行/)).toHaveCount(0)
  await expect(main.getByText('纯代码合并交付（测试通过合入主线即完成）').first()).toBeVisible()
  await fits(page)
  await shot(page, 'merge_only_topic')

  await page.goto('/#/releases')
  await expect(main).toContainText('纯代码合并交付')
  await expect(main.getByRole('listitem').filter({ hasText: '演示项目' })).toBeVisible()
  await expect(main).toContainText('配置与编排')
  await fits(page)
  await main.getByRole('link', { name: '项目总览' }).click()
  await expect(card(page, '演示项目')).toBeVisible()
})

test('其他交付形态仍是五阶段画布并显示部署状态', async ({ page }) => {
  const state = mergeOnlyState()
  await mockLive(page, { ...state, projects: [{ ...project, deliveryMode: 'docker_compose' }] })
  await page.goto('/#/topics')
  await expect(page.locator('main').getByText('五阶段交付流水线')).toBeVisible()
  await expect(page.locator('main').getByText('未部署').first()).toBeVisible()
  await expect(page.locator('main').getByText('已合入交付')).toHaveCount(0)
})

/** 宽屏是右侧固定面板，窄一些是抽屉 */
async function openSpecNode(page: Page) {
  await page.goto('/#/topics')
  await page.getByRole('region', { name: 'DA-T1 需求主题详情' }).getByRole('button', { name: /DA-T1 ?主题 DA-T1/ }).click()
  const panel = page.viewportSize()!.width >= 1280 ? page.getByRole('complementary', { name: '任务检视面板' }) : page.getByRole('dialog')
  await expect(panel).toContainText('目标 DA-T1')
  return panel
}

test('合并交付主题的需求节点检视器不显示「纯代码自动部署」', async ({ page }) => {
  await mockLive(page, mergeOnlyState())
  const panel = await openSpecNode(page)
  await expect(panel).toContainText('纯代码合并交付（无需部署环境）')
  await expect(panel).toContainText('自动集成')
  await expect(panel).not.toContainText('纯代码自动部署')
  await expect(panel).not.toContainText('自动部署')
  await fits(page)
  await shot(page, 'merge_only_spec')
})

test('对照：同样的数据换成其他交付形态时，需求节点仍是部署说明', async ({ page }) => {
  await mockLive(page, { ...mergeOnlyState(), projects: [{ ...project, deliveryMode: 'docker_compose' }] })
  const panel = await openSpecNode(page)
  await expect(panel).toContainText('纯代码自动部署（CD）')
  await expect(panel).not.toContainText('纯代码合并交付')
})

const mergeableState = (deliveryMode: DeliveryMode, withEnv: boolean) => liveState({
  projects: [{ ...project, deliveryMode }],
  ...(withEnv ? {} : { environments: [] }),
  milestones: [topic('DA-T1', 1000, { integration: integration(1, 'DA-T1') })],
  tasks: [task('DA-1', 'DA-T1')],
})

for (const [why, deliveryMode, withEnv, label] of [
  ['合并交付项目', 'merge_only', false, '前往画布合入主线'],
  ['没有部署环境的项目', 'docker_compose', false, '前往画布合入主线'],
  ['有部署环境的项目', 'docker_compose', true, '前往画布合入并部署'],
] as const) {
  test(`待办里的可合入提示：${why}显示「${label}」`, async ({ page }) => {
    await mockLive(page, mergeableState(deliveryMode, withEnv))
    await page.goto('/#/')
    await expect(page.getByRole('link', { name: /^前往画布合入/ })).toHaveText(label)
  })
}

// ---------- 深浅主题 ----------

/** 按 WCAG 公式计算文字与实际背景的对比度，返回低于 4.5 的项 */
const lowContrast = (page: Page, where: string) => page.evaluate((where) => {
  const rgb = (s: string) => { const v = (s.match(/[\d.]+/g) ?? []).map(Number); return s.startsWith('color(') ? [...v.slice(0, 3).map((x) => x * 255), v[3] ?? 1] : [v[0] ?? 0, v[1] ?? 0, v[2] ?? 0, v[3] ?? 1] }
  const lum = (c: number[]) => c.slice(0, 3).map((v) => v / 255).map((v) => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4)).reduce((s, v, i) => s + v * [0.2126, 0.7152, 0.0722][i], 0)
  const over = (a: number[], b: number[]) => [0, 1, 2].map((i) => a[i] * a[3] + b[i] * (1 - a[3])).concat(1)
  const back = (e: Element | null): number[] => { if (!e) return [255, 255, 255, 1]; const c = rgb(getComputedStyle(e).backgroundColor); return c[3] === 1 ? c : over(c, back(e.parentElement)) }
  return [...document.querySelectorAll('.meta, .muted, .mark, .wb-subhead, .ob-steps li, .ob-mode strong, .ob-panel, .ob-error, summary, button:not(:disabled), a, .ant-descriptions-item-label')]
    .filter((e) => e.textContent?.trim() && (e as HTMLElement).offsetParent).map((e) => {
      const bg = back(e), [a, b] = [lum(over(rgb(getComputedStyle(e).color), bg)), lum(bg)].sort((x, y) => y - x)
      return { where, text: e.textContent!.slice(0, 14), ratio: Math.round(((a + 0.05) / (b + 0.05)) * 100) / 100 }
    }).filter((x) => x.ratio < 4.5)
}, where)

for (const theme of ['light', 'dark'] as const) {
  test(`${theme === 'dark' ? '深色' : '浅色'}主题：向导、配置弹窗和合并交付页面可读且不溢出`, async ({ page }) => {
    await page.emulateMedia({ colorScheme: theme })
    const low: unknown[] = []
    const look = async (name: string) => {
      await page.mouse.move(0, 0) // 量静止状态，刚点过的按钮还带着悬停色
      await page.waitForTimeout(400) // 弹窗动画结束后再取色和量尺寸
      await fits(page)
      low.push(...await lowContrast(page, name))
      await shot(page, `${theme}_${name}`)
    }
    await page.goto('/#/')
    await openWizard(page, '/tmp/themed')
    await wizard(page).getByRole('button', { name: '扫描技术栈' }).click()
    await expect(next(page)).toBeEnabled()
    await look('scan')
    await next(page).click()
    await mode(page, /^自定义命令/).check()
    await look('modes')
    await next(page).click()
    await look('confirm')
    await wizard(page).getByRole('button', { name: '确认导入' }).click()
    await wizard(page).getByRole('button', { name: '打开配置与编排' }).click()
    await expect(configDialog(page)).toContainText('技术栈指纹')
    await look('agent')
    await configDialog(page).getByRole('tab', { name: 'YAML 配置与校验' }).click()
    await configDialog(page).getByRole('button', { name: '校验配置' }).click()
    await expect(configDialog(page).getByRole('region', { name: '校验结果' })).toBeVisible()
    await look('yaml')

    await mockLive(page, mergeOnlyState())
    await page.goto('about:blank')
    await page.goto('/#/topics')
    await expect(page.locator('main').getByText('三阶段交付流水线')).toBeVisible()
    await look('topics')
    await page.goto('/#/releases')
    await expect(page.locator('main')).toContainText('纯代码合并交付')
    await look('releases')
    expect(low).toEqual([])
  })
}
