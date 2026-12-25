import { expect, test, type Page } from '@playwright/test'

const problems: string[] = []
test.beforeEach(async ({ page }) => {
  problems.length = 0
  page.on('console', (m) => { if (m.type() === 'error' || m.type() === 'warning') problems.push(m.text()) })
  page.on('pageerror', (e) => problems.push(e.message))
})
test.afterEach(() => expect(problems).toEqual([]))

const noOverflow = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth - innerWidth)

for (const [path, text] of [['/', '示例 · 日报服务'], ['/topics', '可导出、可追溯'], ['/flow', '待验收'], ['/task/RP-10', '还缺'], ['/session', '最近一次自检'], ['/workers', '最后动静'], ['/releases', '生产环境'], ['/runs', 'RUN-52'], ['/runs/RUN-52', 'Agent 只收到这些'], ['/logs', '搜索'], ['/review', '可信完成率'], ['/setup', '全局 CLI 与运行环境']] as const) {
  test(`页面 ${path} 可用且不横向溢出`, async ({ page }, info) => {
    await page.goto(`/#${path}`)
    if (text === '搜索') await expect(page.getByLabel('搜索日志')).toBeVisible()
    else await expect(page.locator('main').getByText(text).first()).toBeVisible()
    expect(await noOverflow(page)).toBeLessThanOrEqual(0)
    await page.screenshot({ path: `/tmp/ap-shots/${info.project.name}${path.replaceAll('/', '_')}.png` })
  })
}

test('证据不齐时不能关闭，齐全时可以关闭并归档', async ({ page }) => {
  await page.goto('/#/task/RP-10')
  await page.getByRole('button', { name: '验收并关闭' }).click()
  await expect(page.getByText(/拒绝关闭/)).toBeVisible()
  await expect(page.getByRole('button', { name: '验收并关闭' })).toBeVisible()
  await page.goto('/#/task/RP-11')
  await page.getByRole('button', { name: '验收并关闭' }).click()
  await page.getByRole('button', { name: /^归\s?档$/ }).click()
  await expect(page.getByText('任务已归档')).toBeVisible()
})

test('退回必须写原因，原因进入时间线', async ({ page }) => {
  await page.goto('/#/task/RP-10')
  await page.getByRole('button', { name: '退回返修' }).click()
  const confirm = page.getByRole('dialog').getByRole('button', { name: /^退\s?回$/ })
  await expect(confirm).toBeDisabled()
  await page.getByLabel('原因会写入日志').fill('回滚脚本需要处理索引')
  await confirm.click()
  await expect(page.getByText('退回返修：回滚脚本需要处理索引')).toBeVisible()
})

test('回答问题后从待办移除，并出现在主会话记录', async ({ page }) => {
  await page.goto('/#/')
  await expect(page.getByText('等你处理（6）')).toBeVisible()
  await page.getByRole('button', { name: '支持退订', exact: true }).click()
  await expect(page.getByText('等你处理（5）')).toBeVisible()
  await page.goto('/#/session')
  await expect(page.getByText('支持退订', { exact: true })).toBeVisible()
})

test('只看网页就能回答 13 个管理问题', async ({ page }) => {
  const main = page.locator('main')
  const see = (t: string | RegExp) => expect(main.getByText(t).first()).toBeVisible()
  await page.goto('/#/')
  await see('当前里程碑：可导出、可追溯') // 1 现在在做哪个目标
  await see('里程碑 1/3 已达成') // 2 整体到哪了
  await see(/正在：/) // 3 主会话在做什么
  await see('等你处理（6）') // 4 我要做什么
  await see(/阻塞：/) // 5 卡在哪
  await see(/Worker 需要核实：13 分钟没有心跳/) // 失联不会被当成还在执行
  await see(/今天完成 \d+ · 用量/) // 6 今天进展和花费
  await see(/线上：v1.4.1 · 正常/) // 13 上线了没有、线上正不正常
  await see('1 个已完成任务还没上线')
  await page.goto('/#/flow')
  await page.getByText('里程碑', { exact: true }).first().click()
  await see(/离完成还差：3 个任务、2 条达成条件/) // 7 还差多少
  await see(/目标 .+ · 还有 3 天/) // 8 什么时候要完成
  await see(/比计划多了 1 个任务/) // 9 范围有没有变
  await see(/等待 UI-05、UI-08 完成/) // 10 谁在等谁
  await page.goto('/#/task/UI-06')
  await see('改为只渲染可见的行。') // 11 交付了什么
  await page.goto('/#/task/RP-10')
  await see('高风险任务缺少不同模型家族的审查') // 12 结果可不可信
})

test('批准部署后上线，再退回旧版本', async ({ page }) => {
  await page.goto('/#/releases')
  await expect(page.getByText('还缺 3 项，不能部署')).toBeVisible()
  const prod = page.locator('.ant-card', { has: page.getByText('生产环境') }).first()
  await page.getByRole('button', { name: '批准部署' }).click()
  await expect(page.getByRole('dialog').getByText('v1.4.1 → v1.4.2')).toBeVisible()
  await page.getByRole('button', { name: '确认部署' }).click()
  await expect(prod.getByText('v1.4.2')).toBeVisible({ timeout: 15_000 })
  await expect(prod.getByText('正常')).toBeVisible({ timeout: 15_000 })
  await page.getByRole('button', { name: '退回 v1.4.1' }).click()
  await expect(page.getByRole('button', { name: '确认退回' })).toBeDisabled()
  await page.getByLabel('退回原因会写入日志').fill('页面报错')
  await page.getByRole('button', { name: '确认退回' }).click()
  await expect(prod.getByText('v1.4.1')).toBeVisible()
})

test('导入项目并确认信任', async ({ page }) => {
  await page.goto('/#/')
  await page.getByRole('button', { name: '导入项目' }).click()
  await page.getByLabel('名称').fill('我的项目')
  await page.getByLabel('目录', { exact: true }).fill('/tmp/mine')
  await page.getByRole('button', { name: '导入', exact: true }).click()
  await expect(page.getByText('项目（4）')).toBeVisible()
  await page.locator('.ant-card', { hasText: '/tmp/mine' }).getByRole('button', { name: '确认信任' }).click()
  await page.getByRole('dialog').getByLabel('测试命令').fill('npm test')
  await page.getByRole('dialog').getByRole('button', { name: '确认信任' }).click()
  await expect(page.locator('.ant-card', { hasText: '/tmp/mine' }).getByText('还没有里程碑')).toBeVisible()
})

const column = (page: Page, name: string) => page.getByRole('region', { name, exact: true })
async function drag(page: Page, id: string, to: string) {
  const handle = page.getByLabel(`移动 ${id}`)
  await handle.scrollIntoViewIfNeeded()
  const a = (await handle.boundingBox())!, b = (await column(page, to).boundingBox())!
  await page.mouse.move(a.x + a.width / 2, a.y + a.height / 2)
  await page.mouse.down()
  await page.mouse.move(a.x + 20, a.y + 20, { steps: 5 })
  await page.mouse.move(b.x + b.width / 2, b.y + 110, { steps: 15 })
  await page.waitForTimeout(150)
  await page.mouse.up()
}

test('拖动任务要过门禁', async ({ page }) => {
  test.skip(page.viewportSize()!.width < 1200)
  await page.goto('/#/flow')
  await page.screenshot({ path: `/tmp/ap-shots/${test.info().project.name}_board.png` })
  await drag(page, 'RP-10', '已完成')
  await expect(page.locator('.ant-modal-confirm-title', { hasText: '还缺 4 项，不能关闭' })).toBeVisible()
  await page.getByRole('button', { name: '知道了' }).click()
  await expect(page.locator('.ant-modal-wrap')).toBeHidden()
  await expect(column(page, '待验收').getByText('RP-10')).toBeVisible()
  await drag(page, 'RP-11', '已完成')
  await expect(column(page, '已完成').getByText('RP-11')).toBeVisible()
  await drag(page, 'UI-09', '执行中')
  await expect(page.getByText(/依赖未完成：UI-05/)).toBeVisible()
  await page.getByRole('button', { name: '知道了' }).click()
  await expect(page.locator('.ant-modal-wrap')).toBeHidden()
  await drag(page, 'UI-08', '执行中')
  await expect(column(page, '执行中').getByText('UI-08')).toBeVisible()
  await expect(page.getByRole('button', { name: '等你处理 4' })).toBeVisible()
})

test('不允许的列不接收，执行中的任务不能拖', async ({ page }) => {
  test.skip(page.viewportSize()!.width < 1200)
  await page.goto('/#/flow')
  await expect(page.getByLabel('移动 RP-12')).toHaveCount(0)
  await drag(page, 'UI-06', '已完成')
  await expect(column(page, '待审查').getByText('UI-06')).toBeVisible()
})

test('键盘可以调整就绪优先级', async ({ page }) => {
  await page.goto('/#/flow')
  const ids = () => column(page, '就绪').locator('.mono').allInnerTexts()
  expect(await ids()).toEqual(['UI-09', 'UI-08'])
  await page.getByLabel('移动 UI-09').focus()
  await page.keyboard.press('Space'); await page.waitForTimeout(200)
  await page.keyboard.press('ArrowDown'); await page.waitForTimeout(300)
  await page.keyboard.press('Space')
  await expect.poll(ids).toEqual(['UI-08', 'UI-09'])
})

test('里程碑页截图且不溢出', async ({ page }, info) => {
  await page.goto('/#/flow')
  await page.getByText('里程碑', { exact: true }).first().click()
  await expect(page.getByRole('heading', { name: '示例 · 组件站点' })).toBeVisible()
  expect(await noOverflow(page)).toBeLessThanOrEqual(0)
  await page.screenshot({ path: `/tmp/ap-shots/${info.project.name}_milestones.png`, fullPage: true })
})

test('断线时提示并停用操作，恢复后补齐', async ({ page }) => {
  await page.goto('/#/task/RP-11')
  await page.getByRole('button', { name: '模拟断线' }).click()
  await expect(page.getByText(/不是实时数据/)).toBeVisible()
  await expect(page.getByRole('button', { name: '验收并关闭' })).toBeDisabled()
  await page.getByRole('button', { name: '恢复连接' }).click()
  await expect(page.getByRole('button', { name: '验收并关闭' })).toBeEnabled()
})

test('宽屏看板七列全部可见', async ({ page }) => {
  test.skip(page.viewportSize()!.width < 1200)
  await page.goto('/#/flow')
  const board = page.getByRole('region', { name: /任务看板/ })
  await expect(board).toBeVisible()
  expect(await board.evaluate((e) => e.scrollWidth - e.clientWidth)).toBeLessThanOrEqual(0)
})

for (const mode of ['浅色', '深色'] as const) {
  test(`${mode}主题文字对比度达标`, async ({ page }, info) => {
    await page.emulateMedia({ colorScheme: mode === '深色' ? 'dark' : 'light' })
    const low: unknown[] = []
    for (const path of ['/', '/topics', '/flow', '/task/RP-10', '/task/RP-11', '/task/UI-05', '/workers', '/releases', '/runs', '/runs/RUN-52', '/task/UI-06', '/setup']) {
      await page.goto(`/#${path}`)
      await page.waitForTimeout(500)
      await page.screenshot({ path: `/tmp/ap-shots/${info.project.name}_${mode}${path.replaceAll('/', '_')}.png` })
      // 按 WCAG 公式计算文字与实际背景的对比度，正文要求 4.5
      low.push(...await page.evaluate((where) => {
        const rgb = (s: string) => { const v = (s.match(/[\d.]+/g) ?? []).map(Number); return s.startsWith('color(') ? [...v.slice(0, 3).map((x) => x * 255), v[3] ?? 1] : [v[0] ?? 0, v[1] ?? 0, v[2] ?? 0, v[3] ?? 1] }
        const lum = (c: number[]) => c.slice(0, 3).map((v) => v / 255).map((v) => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4)).reduce((s, v, i) => s + v * [0.2126, 0.7152, 0.0722][i], 0)
        const over = (a: number[], b: number[]) => [0, 1, 2].map((i) => a[i] * a[3] + b[i] * (1 - a[3])).concat(1)
        const back = (e: Element | null): number[] => { if (!e) return [255, 255, 255, 1]; const c = rgb(getComputedStyle(e).backgroundColor); return c[3] === 1 ? c : over(c, back(e.parentElement)) }
        return [...document.querySelectorAll('.card-title, .meta, .muted, .feed-text, a, .mark, .col-head, .reason, button:not(:disabled), th, td, .ant-segmented-item-label, .ant-alert li, .ant-descriptions-item-label')]
          .filter((e) => e.textContent?.trim() && (e as HTMLElement).offsetParent).map((e) => {
            const bg = back(e), [a, b] = [lum(over(rgb(getComputedStyle(e).color), bg)), lum(bg)].sort((x, y) => y - x)
            return { where, text: e.textContent!.slice(0, 14), ratio: Math.round(((a + 0.05) / (b + 0.05)) * 100) / 100 }
          }).filter((x) => x.ratio < 4.5)
      }, path))
    }
    expect(low).toEqual([])
  })
}

test('切换项目后只显示该项目', async ({ page }) => {
  await page.goto('/#/logs')
  await page.getByLabel('选择项目').click()
  await page.getByTitle('示例 · 组件站点').click()
  await expect(page.getByRole('link', { name: 'UI-07' }).first()).toBeVisible()
  await expect(page.getByRole('link', { name: 'RP-12' })).toHaveCount(0)
})

test('失败的运行能看日志、截图和录像，Agent 只收到回执', async ({ page }) => {
  await page.goto('/#/runs/RUN-52')
  await expect(page.getByText('失败：空日报不生成文件')).toBeVisible()
  await expect(page.getByLabel('浏览器测试日志')).toContainText('export.spec.ts:41')
  await page.getByRole('button', { name: '失败时的截图' }).click()
  await expect.poll(() => page.getByRole('img', { name: '失败时的截图' }).evaluate((e: HTMLImageElement) => e.naturalWidth)).toBeGreaterThan(0)
  await page.getByRole('button', { name: '操作录像' }).click()
  await expect.poll(() => page.locator('video').evaluate((e: HTMLVideoElement) => e.readyState)).toBeGreaterThan(0)
  const text = await page.getByLabel('Agent 收到的回执').innerText()
  expect(text).toContain('RUN-52')
  expect(text).not.toContain('启动浏览器')
})

test('测试代码改过不能运行；查验有效时一键运行并自动记录结果', async ({ page }) => {
  await page.goto('/#/task/RP-12')
  await expect(page.getByText(/需要重新查验/)).toBeVisible()
  await expect(page.getByRole('button', { name: '运行测试' })).toBeDisabled()
  await page.goto('/#/task/UI-06')
  await page.getByRole('button', { name: '运行测试' }).click()
  await expect(page.getByText('31/31 通过')).toBeVisible({ timeout: 25_000 })
  await page.getByRole('button', { name: '运行测试' }).click()
  await expect(page.getByText(/提交没有变化，复用/)).toBeVisible()
})

test('工作台：需求主题五阶段画布、文档切换、看板抽屉与命令面板跳转', async ({ page }) => {
  await page.goto('/#/topics')
  await page.getByRole('button', { name: /R2.*可导出、可追溯/ }).click()
  await expect(page.getByText('五阶段交付流水线')).toBeVisible()
  await page.getByRole('button', { name: /RP-10.*日报表结构增加来源字段/ }).click()
  await expect(page.getByText(/还缺 4 项，暂时不能关闭/)).toBeVisible()
  if (page.viewportSize()!.width < 1280) await page.keyboard.press('Escape')
  await page.getByRole('button', { name: /MERGE TRAIN.*集成合入主线/ }).click()
  await expect(page.getByText(/还有 \d+ 个任务未关闭/)).toBeVisible()
  expect(await noOverflow(page)).toBeLessThanOrEqual(0)
  if (page.viewportSize()!.width < 1280) await page.keyboard.press('Escape')

  await page.getByText('文档与任务', { exact: true }).click()
  await expect(page.getByText('设计文档')).toBeVisible()
  await expect(page.getByText('补齐来源字段与迁移脚本')).toBeVisible()

  await page.goto('/#/flow')
  await page.getByRole('button', { name: '检视 RP-11' }).click()
  await expect(page.getByText('证据齐全，可以关闭')).toBeVisible()
  await page.keyboard.press('Escape')

  await page.getByRole('button', { name: '打开命令面板' }).click()
  await page.getByLabel('全局命令搜索').fill('RP-10')
  await page.keyboard.press('Enter')
  await expect(page).toHaveURL(/#\/task\/RP-10/)
  await expect(page.getByRole('heading', { name: '日报表结构增加来源字段' })).toBeVisible()

  await page.goto('/#/releases')
  await expect(page.getByText('自动化部署产线').first()).toBeVisible()
  await page.getByRole('button', { name: /节点 增量构建与检查/ }).first().click()
  await expect(page.getByLabel(/实时运维控制台/).first().getByText('增量构建与检查')).toBeVisible()
  expect(await noOverflow(page)).toBeLessThanOrEqual(0)
})
