import { expect, test, type Page } from '@playwright/test'

// 测试只访问本机副本，外部地址一律拦截
test.beforeEach(async ({ context, baseURL }) => {
  await context.route((url) => !url.href.startsWith(baseURL!) && url.protocol.startsWith('http'), (route) => route.abort())
})

const visible = (page: Page) => page.locator('#feed > :not(h3):visible')
const openDirectory = async (page: Page) => {
  const toggle = page.locator('.directory-toggle').filter({ visible: true }).first()
  if (await toggle.isVisible()) await toggle.click()
  await expect(page.locator('#query')).toBeVisible()
}

test('首页列出的期数与索引一致', async ({ page, request }) => {
  const reports = await (await request.get('reports.json')).json()
  await page.goto('/')
  await expect(page.locator('#feed > :not(h3)')).toHaveCount(reports.length)
})

interface Report { kind?: string; author_id: string; date: string; headline: string }
const load = async (page: Page): Promise<Report[]> => {
  const reports = await (await page.request.get('reports.json')).json()
  await page.goto('/')
  await openDirectory(page)
  return reports
}
/** 可见条目某个属性的全部取值 */
const values = (page: Page, key: string) => visible(page).evaluateAll((all, k) => [...new Set(all.map((e) => (e as HTMLElement).dataset[k]))], key)

for (const [kind, name] of [['daily', '日报'], ['weekly', '周报'], ['article', '文章']]) {
  test(`按${name}筛选，只留下全部${name}`, async ({ page }) => {
    const expected = (await load(page)).filter((r) => (r.kind ?? 'daily') === kind).length
    expect(expected).toBeGreaterThan(0)
    await page.locator(`#tabs button[value="${kind}"]`).click()
    await expect(page.locator(`#tabs button[value="${kind}"]`)).toHaveAttribute('aria-pressed', 'true')
    await expect(visible(page)).toHaveCount(expected)
    expect(await values(page, 'kind')).toEqual([kind])
  })
}

test('按作者筛选，只留下该作者的全部内容', async ({ page }) => {
  const reports = await load(page)
  const expected = reports.filter((r) => r.author_id === 'gh-1').length
  expect(expected).toBeGreaterThan(0)
  expect(expected).toBeLessThan(reports.length)
  await page.locator('#author').selectOption('gh-1')
  await expect(visible(page)).toHaveCount(expected)
  expect(await values(page, 'author')).toEqual(['gh-1'])
})

test('按日期筛选，只留下当天的全部内容', async ({ page }) => {
  const reports = await load(page)
  const day = reports[0].date
  const expected = reports.filter((r) => r.date === day).length
  expect(expected).toBeLessThan(reports.length)
  await page.locator(`#calendar button[value="${day}"]`).click()
  await expect(visible(page)).toHaveCount(expected)
  expect(await values(page, 'date')).toEqual([day])
})

test('搜索真实标题能找到对应内容，其他内容不出现', async ({ page }) => {
  const reports = await load(page)
  const word = reports.find((r) => r.kind === 'article')!.headline.slice(0, 8)
  await page.locator('#query').fill(word)
  await expect.poll(() => visible(page).count()).toBeLessThan(reports.length)
  const found = await visible(page).evaluateAll((all) => all.map((e) => `${e.textContent} ${(e as HTMLElement).title}`))
  expect(found.length).toBeGreaterThan(0)
  for (const text of found) expect(text).toContain(word)
  await expect(page.locator('#empty')).toBeHidden()
})

test('搜不到内容时给出提示，清空后恢复', async ({ page }) => {
  await page.goto('/')
  await openDirectory(page)
  const all = await visible(page).count()
  await page.locator('#query').fill('不存在的关键词zzz')
  await expect(page.locator('#empty')).toBeVisible()
  await expect(visible(page)).toHaveCount(0)
  await page.locator('#query').fill('')
  await expect(visible(page)).toHaveCount(all)
})

test('页面不横向溢出，没有脚本错误', async ({ page }) => {
  const errors: string[] = []
  page.on('pageerror', (e) => errors.push(e.message))
  await page.goto('/')
  expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0)
  expect(errors).toEqual([])
})
