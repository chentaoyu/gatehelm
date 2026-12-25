import { expect, test, type Page } from '@playwright/test'
import type { ClientInfo, UpdateInfo } from '../src/pages/setup'
import { mockLive } from './live-mock'

const SITE = 'https://chentaoyu.github.io/gatehelm/'
const problems: string[] = []
test.beforeEach(async ({ page }) => {
  problems.length = 0
  page.on('console', (m) => { if (m.type() === 'error' || m.type() === 'warning') problems.push(m.text()) })
  page.on('pageerror', (e) => problems.push(e.message))
})
test.afterEach(() => expect(problems).toEqual([]))

const width = (page: Page) => page.viewportSize()!.width
const overflow = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth - innerWidth)
const writeButton = (page: Page) => page.getByRole('button', { name: /^写入选中客户端规则/ })
const box = (page: Page, name: string) => page.getByRole('checkbox', { name: `写入规则：${name}` })
const confirmDialog = (page: Page) => page.getByRole('dialog', { name: '确认写入接入规则' })
const updateDialog = (page: Page) => page.getByRole('dialog', { name: '版本与更新' })

const client = (id: string, name: string, patch: Partial<ClientInfo> = {}): ClientInfo => ({
  id, name, tier: 1, category: 'agent', installed: true, supportsProvision: true, provisioned: false, configPath: `/home/u/.${id}/AGENTS.md`, summary: `${name} 客户端`, ...patch,
})
const newer: UpdateInfo = {
  current: '1.0.0', latest: '1.1.0', hasUpdate: true, releaseUrl: 'https://github.com/chentaoyu/gatehelm/releases/tag/v1.1.0', websiteUrl: SITE,
  notes: '新增接入中心\n<img src=x onerror=alert(1)>', installCmd: `curl -fsSL ${SITE}install.sh | bash`, checkedAt: 1,
}

/** 模拟带 Gatehelm 接口的后台：写操作改内存状态，并记录每次请求 */
async function mockBackend(page: Page, update: UpdateInfo = { current: '1.0.0', hasUpdate: false, releaseUrl: '', websiteUrl: SITE, installCmd: '', checkedAt: 1 }) {
  await mockLive(page)
  const backend = {
    update,
    cli: false,
    clients: [
      client('claude', 'Claude Code', { provisioned: true }), client('codex', 'Codex'), client('gemini', 'Gemini CLI', { tier: 3 }),
      client('cursor', 'Cursor', { tier: 3, installed: false, supportsProvision: false, configPath: '' }),
      client('docker', 'Docker', { tier: 0, category: 'tool', installed: false, supportsProvision: false, configPath: '' }),
    ],
    posts: [] as { name: string; body: unknown; web?: string }[],
    checks: [] as string[],
  }
  await page.route('**/api/meta', (r) => r.fulfill({ json: { name: 'Gatehelm', version: '1.0.0', websiteUrl: SITE, repoUrl: 'https://github.com/chentaoyu/gatehelm', home: '/tmp/gh', cliInstalled: backend.cli, cliInPath: false, cliBinDir: '/home/u/.local/bin' } }))
  const overview = () => ({ clients: backend.clients, summary: { agents: 4, installed: 3, provisioned: backend.clients.filter((c) => c.provisioned).length, orcaReady: true, missingTools: ['docker'] } })
  await page.route('**/api/clients', (r) => r.fulfill({ json: overview() }))
  await page.route('**/api/update-check*', (r) => { backend.checks.push(new URL(r.request().url()).search); return r.fulfill({ json: backend.update }) })
  await page.route('**/api/do/**', async (r) => {
    const name = new URL(r.request().url()).pathname.split('/').pop()!
    const body = r.request().postDataJSON() as { client_ids?: string[]; enable?: boolean }
    backend.posts.push({ name, body, web: r.request().headers()['x-ap-web'] })
    if (name === 'install_cli') {
      backend.cli = true
      return r.fulfill({ json: { ok: true, installed: true, binDir: '/home/u/.local/bin', paths: [], inPath: false, pathHint: '' } })
    }
    backend.clients = backend.clients.map((c) => (body.client_ids!.includes(c.id) ? { ...c, provisioned: body.enable! } : c))
    await r.fulfill({ json: { ok: true, results: body.client_ids!.map((id) => ({ id, configPath: '', changed: true, provisioned: body.enable })), ...overview() } })
  })
  return backend
}

test('原型模式：默认全部未勾选，勾选并确认后才写入，可单独移除', async ({ page }, info) => {
  await page.goto('/#/setup')
  await expect(page.getByRole('heading', { name: '接入与环境' })).toBeVisible()
  for (const group of ['Tier 1 · 原生全闭环编排', 'Tier 2 · 经 Orca 动态发现', 'Tier 3 · 通用终端主会话', '基础工具']) await expect(page.getByRole('region', { name: group })).toBeVisible()
  const boxes = page.getByRole('checkbox')
  expect(await boxes.count()).toBeGreaterThan(3)
  for (const b of await boxes.all()) await expect(b).not.toBeChecked()
  await expect(writeButton(page)).toBeDisabled()
  expect(await overflow(page)).toBeLessThanOrEqual(0)
  await page.screenshot({ path: `/tmp/ap-shots/${info.project.name}_setup.png`, fullPage: true })

  await box(page, 'Codex').check()
  await writeButton(page).click()
  await expect(confirmDialog(page)).toContainText('<!-- gatehelm:begin -->')
  await expect(confirmDialog(page)).toContainText('~/.codex/AGENTS.md')
  await expect(confirmDialog(page)).toContainText('绝不覆盖')
  expect(await overflow(page)).toBeLessThanOrEqual(0)
  await confirmDialog(page).getByRole('button', { name: '取消' }).click()
  await expect(confirmDialog(page)).toBeHidden()
  await expect(box(page, 'Codex')).toBeChecked()

  await writeButton(page).click()
  await confirmDialog(page).getByRole('button', { name: '确认写入' }).click()
  await expect(page.getByRole('button', { name: '移除规则：Codex' })).toBeVisible()
  await expect(writeButton(page)).toBeDisabled()
  await page.getByRole('button', { name: '移除规则：Codex' }).click()
  await expect(box(page, 'Codex')).not.toBeChecked()

  await page.getByRole('button', { name: '一键安装全局命令 ap' }).click()
  await expect(page.getByText('ap 已就绪')).toBeVisible()
})

test('真实后台：确认前不发请求，只提交勾选项，移除与安装参数正确', async ({ page }) => {
  const backend = await mockBackend(page)
  await page.goto('/#/setup')
  await expect(box(page, 'Codex')).not.toBeChecked()
  await expect(box(page, 'Gemini CLI')).not.toBeChecked()
  await expect(box(page, 'Claude Code')).toHaveCount(0)
  await expect(box(page, 'Cursor')).toHaveCount(0)
  await expect(page.getByRole('listitem', { name: 'Cursor' })).toContainText('仅探测')
  await expect(page.getByText('已检测到 3/4 个 Agent')).toBeVisible()
  await expect(page.getByText('缺少工具：docker')).toBeVisible()
  await expect(writeButton(page)).toBeDisabled()
  expect(backend.posts).toEqual([])

  await box(page, 'Codex').check()
  await writeButton(page).click()
  await expect(confirmDialog(page)).toContainText('/home/u/.codex/AGENTS.md')
  expect(backend.posts).toEqual([])
  await confirmDialog(page).getByRole('button', { name: '确认写入' }).click()
  await expect(page.getByText('接入规则已写入')).toBeVisible()
  await expect(page.getByRole('button', { name: '移除规则：Codex' })).toBeVisible()
  await expect(box(page, 'Gemini CLI')).not.toBeChecked()

  await page.getByRole('button', { name: '移除规则：Claude Code' }).click()
  await expect(box(page, 'Claude Code')).not.toBeChecked()
  await page.getByRole('button', { name: '一键安装全局命令 ap' }).click()
  await expect(page.getByText('已安装，请按下方提示配置 PATH')).toBeVisible()
  await expect(page.getByRole('button', { name: '一键安装全局命令 ap' })).toBeDisabled()
  expect(backend.posts).toEqual([
    { name: 'clients_provision', body: { client_ids: ['codex'], enable: true }, web: '1' },
    { name: 'clients_provision', body: { client_ids: ['claude'], enable: false }, web: '1' },
    { name: 'install_cli', body: {}, web: '1' },
  ])
  expect(await overflow(page)).toBeLessThanOrEqual(0)
})

test('后台返回成功但状态未变时如实提示未生效，勾选保留', async ({ page }) => {
  await mockBackend(page)
  await page.route('**/api/do/clients_provision', (r) => r.fulfill({ json: {} }))
  await page.goto('/#/setup')
  await box(page, 'Codex').check()
  await writeButton(page).click()
  await confirmDialog(page).getByRole('button', { name: '确认写入' }).click()
  await expect(page.getByText('以下客户端没有生效：Codex')).toBeVisible()
  await expect(page.getByText('接入规则已写入')).toHaveCount(0)
  await expect(box(page, 'Codex')).toBeChecked()
})

test('安装被门禁拒绝时列出冲突文件', async ({ page }) => {
  await mockBackend(page)
  await page.route('**/api/do/install_cli', (r) => r.fulfill({ status: 409, json: { error: '已有同名命令，没有覆盖', missing: ['/home/u/.local/bin/ap'], next: '移走后重试' } }))
  await page.goto('/#/setup')
  await page.getByRole('button', { name: '一键安装全局命令 ap' }).click()
  await expect(page.getByText('已有同名命令，没有覆盖：/home/u/.local/bin/ap')).toBeVisible()
  problems.splice(0, problems.length, ...problems.filter((p) => !/Failed to load resource/.test(p)))
})

test('重新检测读到新状态；失败时保留上次结果并提示', async ({ page }) => {
  const backend = await mockBackend(page)
  await page.goto('/#/setup')
  await expect(box(page, 'Codex')).toBeVisible()
  backend.clients = [...backend.clients, client('aider', 'Aider', { tier: 3 })]
  await page.getByRole('button', { name: '重新检测' }).click()
  await expect(box(page, 'Aider')).not.toBeChecked()
  await page.route('**/api/clients', (r) => r.fulfill({ status: 500, body: 'boom' }))
  await page.getByRole('button', { name: '重新检测' }).click()
  await expect(page.getByText('重新检测失败，当前显示的不是最新状态')).toBeVisible()
  await expect(box(page, 'Aider')).toBeVisible()
  await expect(page.getByText('下面显示的是示例数据')).toHaveCount(0)
  problems.splice(0, problems.length, ...problems.filter((p) => !/Failed to load resource/.test(p)))
})

test('旧后台接口 404：显示示例数据并停用写操作', async ({ page }) => {
  await mockLive(page)
  for (const path of ['meta', 'clients', 'update-check*']) await page.route(`**/api/${path}`, (r) => r.fulfill({ status: 404, body: 'Not Found' }))
  await page.goto('/#/setup')
  await expect(page.getByText('当前后台版本还没有接入接口，请先升级 Gatehelm。')).toBeVisible()
  await expect(page.getByRole('listitem', { name: 'Codex' })).toBeVisible()
  await expect(box(page, 'Codex')).toBeDisabled()
  await expect(writeButton(page)).toBeDisabled()
  await expect(page.getByRole('button', { name: '一键安装全局命令 ap' })).toBeDisabled()
  await expect(page.getByRole('button', { name: /^新版/ })).toHaveCount(0)
  await page.getByRole('button', { name: '立即检查更新' }).click()
  await expect(updateDialog(page)).toContainText('当前后台版本还不支持版本检查')
  // 上面是故意制造的 404，浏览器会记到控制台
  problems.splice(0, problems.length, ...problems.filter((p) => !/Failed to load resource/.test(p)))
})

test('发现新版：顶栏徽章打开更新说明，可复制升级命令，手机宽度不换行不溢出', async ({ page }, info) => {
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: async (t: string) => { (window as unknown as { __copied: string }).__copied = t } } })
  })
  const backend = await mockBackend(page, newer)
  await page.goto('/#/')
  const badge = page.getByRole('button', { name: '新版 v1.1.0' })
  await expect(badge).toBeVisible()
  expect(backend.checks).toEqual([''])
  expect(await overflow(page)).toBeLessThanOrEqual(0)
  const at = (await badge.boundingBox())!
  expect(at.x + at.width).toBeLessThanOrEqual(width(page))
  if (width(page) <= 640) expect((await page.locator('.wb-top').boundingBox())!.height).toBeLessThan(50)

  await badge.click()
  const dialog = updateDialog(page)
  await expect(dialog).toContainText('发现新版 v1.1.0')
  await expect(dialog.getByLabel('更新日志')).toContainText('<img src=x onerror=alert(1)>') // 按纯文本显示
  await expect(dialog.getByRole('link', { name: '前往下载页' })).toHaveAttribute('href', newer.releaseUrl!)
  await expect(dialog.getByRole('link', { name: '访问官网' })).toHaveAttribute('href', SITE)
  await dialog.getByRole('button', { name: '复制升级命令' }).click()
  expect(await page.evaluate(() => (window as unknown as { __copied: string }).__copied)).toBe(newer.installCmd)
  expect(await overflow(page)).toBeLessThanOrEqual(0)
  await page.screenshot({ path: `/tmp/ap-shots/${info.project.name}_update.png` })
})

test('没有新版时不打扰；主动检查带 force=1 并报告结果', async ({ page }) => {
  const backend = await mockBackend(page)
  await page.goto('/#/setup')
  await expect(box(page, 'Codex')).toBeVisible()
  await expect(page.getByRole('button', { name: /^新版/ })).toHaveCount(0)
  await page.getByRole('button', { name: '立即检查更新' }).click()
  await expect(updateDialog(page)).toContainText('当前已是最新版本 v1.0.0')
  expect(backend.checks).toEqual(['', '?force=1'])

  await page.keyboard.press('Escape')
  await expect(updateDialog(page)).toBeHidden()
  backend.update = { ...backend.update, error: '无法连接 GitHub' }
  await page.getByRole('button', { name: '立即检查更新' }).click()
  await expect(updateDialog(page)).toContainText('检查更新失败：无法连接 GitHub')
  await expect(updateDialog(page)).not.toContainText('最新版本')
})

test('品牌、版本号、官网链接与命令面板入口', async ({ page }) => {
  await page.addInitScript(() => {
    window.open = (url) => { (window as unknown as { __opened: string }).__opened = String(url); return null }
  })
  await page.goto('/#/')
  await expect(page).toHaveTitle('Gatehelm · AI 工程治理工作台')
  await expect(page.locator('.brand')).toHaveText('Gatehelm')
  if (width(page) < 1024) await page.getByRole('button', { name: '打开导航菜单' }).click()
  const foot = page.locator('.gh-version:visible')
  await expect(foot).toContainText('Gatehelm v1.0.0')
  const site = foot.getByRole('link', { name: '官网' })
  await expect(site).toHaveAttribute('href', SITE)
  await expect(site).toHaveAttribute('target', '_blank')
  await expect(site).toHaveAttribute('rel', 'noreferrer')
  await page.getByRole('link', { name: '接入与环境' }).filter({ visible: true }).click()
  await expect(page).toHaveURL(/#\/setup/)

  const run = async (query: string) => {
    await page.getByRole('button', { name: '打开命令面板' }).click()
    await page.getByLabel('全局命令搜索').fill(query)
    await page.keyboard.press('Enter')
  }
  await run('访问官网')
  expect(await page.evaluate(() => (window as unknown as { __opened: string }).__opened)).toBe(SITE)
  await run('检查更新')
  await expect(updateDialog(page)).toContainText('当前已是最新版本')
  await page.keyboard.press('Escape')
  await expect(updateDialog(page)).toBeHidden()
  await page.goto('/#/')
  await run('接入与环境')
  await expect(page).toHaveURL(/#\/setup/)
})
