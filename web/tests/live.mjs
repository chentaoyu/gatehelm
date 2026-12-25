// 用真实后台检查看板：启动临时平台和临时仓库，走一遍导入、信任、试跑、验收。运行：pnpm live
import { execFileSync } from 'node:child_process'
import { mkdtempSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { chromium, expect, webkit } from '@playwright/test'

const root = new URL('../..', import.meta.url).pathname
const port = 20000 + Math.floor(Math.random() * 20000)
let hasDocker = true
try { execFileSync('docker', ['info'], { stdio: 'ignore' }) } catch { hasDocker = false; console.log('Docker 没有运行，跳过服务部署') }

/** 两个真实容器：列出全部服务，只部署一个，看日志，再只退回它 */
async function services(page, { url, home, ap, run, put, name }) {
  const repo = join(home, 'shop'), docker = (...a) => run('docker', ...a).trim()
  for (const x of ['web', 'admin']) {
    put(join(repo, x, 'index.html'), 'v1')
    put(join(repo, x, 'Dockerfile'), 'FROM nginx:alpine\nCOPY index.html /usr/share/nginx/html/index.html\n')
  }
  put(join(repo, 'compose.yaml'), 'services:\n  web: {image: "${AP_IMAGE_WEB}"}\n  admin: {image: "${AP_IMAGE_ADMIN}"}\n  cache: {image: "nginx:alpine"}\n')
  const commit = (text) => { run('git', '-C', repo, 'add', '.'); run('git', '-C', repo, 'commit', '-qm', text) }
  run('git', '-C', repo, 'init', '-qb', 'main'); commit('init')
  ap('import', repo)
  put(join(home, 'projects/shop/tests/unit/test_ok.py'), 'def test_ok():\n    pass\n')
  put(join(home, 'projects/shop/project.yaml'), `id: shop\ntests: platform\nverify:\n  - {name: 单元测试, use: pytest, path: unit}\nservices:\n  web: {image: ${name}-web, context: web, paths: ['web/**']}\n  admin: {image: ${name}-admin, context: admin, paths: ['admin/**']}\n`
    + `environments:\n  local: {name: 本机, use: docker, project: ${name}, production: true, approve: agent, timeout_s: 60, health: {cmd: ['true']}}\n`)
  ap('trust', 'shop', '--quote', '测试')
  try {
    run('docker', 'run', '-d', '--name', `${name}-cache`, '--label', `com.docker.compose.project=${name}`, '--label', 'com.docker.compose.service=cache', 'nginx:alpine')
    await page.goto(`${url}/#/releases`)
    const shop = page.getByLabel('shop 的部署'), row = (x) => shop.getByRole('row').filter({ has: page.getByText(x, { exact: true }) }).first()
    await expect(row('cache')).toContainText('第三方组件', { timeout: 90_000 })
    await expect(shop.getByText('自动化部署产线')).toBeVisible()
    await shop.getByRole('button', { name: '节点 web' }).click()
    await expect(shop.getByLabel(/实时运维控制台/).getByRole('button', { name: '发布 web' })).toBeVisible()
    await expect(row('cache').getByRole('button')).toHaveCount(0)
    await expect(row('admin')).toContainText('未运行')
    await shop.getByRole('button', { name: '部署 web' }).click()
    const dialog = page.getByRole('dialog')
    await expect(dialog).toContainText('自动退回')
    await dialog.getByRole('button', { name: '确认部署' }).click()
    // 点一次就完成：直接进入日志页，不需要再批准
    await expect(page.getByRole('heading', { name: /REL-\d+ · web/ })).toBeVisible()
    await expect(page.getByText('已上线', { exact: true })).toBeVisible({ timeout: 90_000 })
    await page.getByRole('button', { name: /构建/ }).first().click()
    await expect(page.locator('pre.log').first()).toContainText(/nginx/, { timeout: 10_000 })
    const up = () => docker('ps', '--filter', `label=com.docker.compose.project=${name}`, '--format', '{{.Label "com.docker.compose.service"}}').split('\n').sort().join()
    expect(up()).toBe('cache,web')
    // 改动后显示落后，再部署一次，服务页有历史和日志
    put(join(repo, 'web/index.html'), 'v2'); commit('改首页')
    await page.goto(`${url}/#/service/shop/local/web`)
    await expect(page.getByText('落后 1 个提交')).toBeVisible({ timeout: 90_000 })
    await page.getByRole('button', { name: '部署 web' }).click()
    await expect(page.getByRole('dialog')).toContainText('改首页')
    await page.getByRole('dialog').getByRole('button', { name: '确认部署' }).click()
    await expect(page.getByRole('heading', { name: /REL-\d+ · web/ })).toBeVisible()
    await expect(page.getByText('已上线', { exact: true })).toBeVisible({ timeout: 90_000 })
    await page.goto(`${url}/#/service/shop/local/web`)
    await expect(page.getByText('部署历史（2）')).toBeVisible()
    await page.getByRole('button', { name: /已取代/ }).click()
    await expect(page.getByRole('button', { name: /已取代/ })).toHaveAttribute('aria-pressed', 'true')
    await page.getByRole('button', { name: /^退回/ }).click()
    await page.getByLabel('退回原因会写入日志').fill('演练')
    await page.getByRole('button', { name: '确认退回' }).click()
    await expect(page.getByRole('button', { name: /已回退/ })).toBeVisible({ timeout: 60_000 })
    expect(up()).toBe('cache,web')
    // 实测 Pod/容器实时运行日志 Tab：在部署画布点击 web -> 切到「Pod 与容器日志」看到真实容器实例与 nginx 日志
    await page.goto(`${url}/#/releases`)
    const shop2 = page.getByLabel('shop 的部署')
    await shop2.getByRole('button', { name: '节点 web' }).click()
    await shop2.getByRole('tab', { name: 'Pod 与容器日志' }).click()
    await expect(shop2.getByLabel('Pod 运行日志')).toContainText(/nginx|docker-entrypoint/i, { timeout: 15_000 })
    // Docker 没有崩溃前日志：界面不给开关，接口收到 previous 也如实返回 false
    await expect(shop2.getByText('崩溃前日志')).toHaveCount(0)
    const api = async (path) => (await page.request.get(`${url}/api/services/shop/local/web/${path}`)).json()
    const [box] = (await api('pods')).pods
    expect(await api(`logs?pod=${encodeURIComponent(box.name)}&previous=true`)).toMatchObject({ previous: false, previousSupported: false })
    // 手机宽度不能横向溢出，操作仍可用
    await page.setViewportSize({ width: 390, height: 844 })
    for (const path of ['releases', 'service/shop/local/web']) {
      await page.goto(`${url}/#/${path}`)
      await expect(page.getByRole('button', { name: '部署 web' })).toBeVisible()
      // 视口刚缩小时 antd 表格要过一帧才重排，单次读数会偶发超宽；一直超宽仍然失败
      await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
    }
    await page.setViewportSize({ width: 1280, height: 900 })
  } finally {
    const ids = docker('ps', '-aq', '--filter', `label=com.docker.compose.project=${name}`).split('\n').filter(Boolean)
    if (ids.length) docker('rm', '-f', ...ids)
    try { docker('network', 'rm', `${name}_default`) } catch { /* 没有创建 */ }
    for (const x of ['web', 'admin']) for (const ref of docker('images', `${name}-${x}`, '--format', '{{.Repository}}:{{.Tag}}').split('\n').filter(Boolean)) docker('rmi', '-f', ref)
  }
}
// 可以只跑一个：node tests/live.mjs webkit
for (const engine of [chromium, webkit].filter((e) => !process.argv[2] || e.name() === process.argv[2])) {
  const home = mkdtempSync(join(tmpdir(), 'ap-live-')), repo = join(home, 'demo-app')
  const url = `http://127.0.0.1:${port + (engine === webkit ? 1 : 0)}`
  const env = { ...process.env, AP_HOME: home, AP_PORT: url.split(':')[2], GIT_AUTHOR_NAME: 't', GIT_AUTHOR_EMAIL: 't@example.com', GIT_COMMITTER_NAME: 't', GIT_COMMITTER_EMAIL: 't@example.com' }
  const run = (cmd, ...a) => execFileSync(cmd, a, { env, encoding: 'utf8' })
  const ap = (...a) => JSON.parse(run(join(root, 'server/.venv/bin/ap'), ...a))
  const put = (path, text) => { mkdirSync(join(path, '..'), { recursive: true }); writeFileSync(path, text) }
  put(join(home, 'live'), 'old\n') // 现网当前版本：没有经过批准的部署就应一直是它
  put(join(repo, 'index.html'), '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>示例</title><h1>你好</h1></html>')
  run('git', '-C', repo, 'init', '-qb', 'main'); run('git', '-C', repo, 'add', '.'); run('git', '-C', repo, 'commit', '-qm', 'init')
  // 用假的 Orca 代替，不真正启动 Worker
  env.ORCA_CLI_COMMAND = join(home, 'orca')
  const orca = (liveness) => writeFileSync(join(home, 'orca.json'), JSON.stringify({ ok: true, result: { dispatchId: 'orca-x', liveness, state: 'running',
    rateLimits: { claude: { status: 'ok', weekly: { usedPercent: 7, resetsAt: Date.now() + 86_400_000 } }, codex: { status: 'ok', weekly: { usedPercent: 99 } } } } }))
  orca('live')
  writeFileSync(env.ORCA_CLI_COMMAND, `#!/bin/sh\ncat '${home}/orca.json'\n`, { mode: 0o755 })
  Object.assign(env, { AP_SESSIONS_HOME: join(home, 'sessions'), AP_CHECK_SECONDS: '1' })
  ap('up')
  const browser = await engine.launch(), problems = []
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })
    page.on('console', (m) => { if (['error', 'warning'].includes(m.type())) problems.push(m.text()) })
    page.on('pageerror', (e) => problems.push(e.message))
    await page.goto(url)
    await expect(page.getByText('原型 · 示例数据')).toHaveCount(0)
    ap('import', repo) // 网页不刷新也应出现
    await expect(page.getByText('demo-app').first()).toBeVisible()
    put(join(home, 'projects/demo-app/project.yaml'), 'id: demo-app\ntests: platform\nverify:\n  - {name: 浏览器测试, use: playwright, path: browser}\n'
      + `environments:\n  prod:\n    name: 生产\n    use: command\n    production: true\n    url: http://127.0.0.1:9\n    baseline: ${run('git', '-C', repo, 'rev-parse', 'HEAD').trim()}\n    health: {cmd: [sh, -c, 'test -s ${home}/live']}\n`
      + `    before: [{name: 备份数据, cmd: ['true']}]\n    deploy: [{name: 写入版本, cmd: [sh, -c, 'echo 正在写入; sleep 5; echo $AP_COMMIT > ${home}/live']}]\n    rollback: [{name: 写回旧版本, cmd: [sh, -c, 'echo old > ${home}/live']}]\n`)
    put(join(home, 'projects/demo-app/tests/browser/a.spec.ts'), "import { expect, test } from '@playwright/test'\ntest('标题', async ({ page }) => { await page.goto('/'); await expect(page.locator('h1')).toHaveText('你好') })\n")
    await page.reload()
    await page.getByRole('button', { name: '确认信任' }).first().click()
    const dialog = page.getByRole('dialog')
    await expect(dialog.getByText('浏览器测试')).toBeVisible()
    await dialog.getByRole('button', { name: '确认信任' }).click()
    await expect(page.getByText('已确认，可以派工')).toBeVisible()
    const tp = ap('topic', 'add', 'demo-app', '标题检查主题', '--goal', '端到端验证标题与发布版本', '--plan', '步骤一：补浏览器测试', '--exit', '生产环境标题正常').topic
    const t = ap('add', 'demo-app', '检查标题', '--topic', tp, '--goal', 'g', '--non-goals', 'n', '--scope', '**', '--accept', '标题正确').task
    const wt = ap('dispatch', t, '--agent', 'codex', '--manual').path
    put(join(wt, 'index.html'), '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>示例</title><h1>你好</h1><!-- v2 --></html>')
    run('git', '-C', wt, 'commit', '-qam', 'update html comment')
    ap('submit', t, '--summary', '加测试', '--no-tokens', '测试')
    const reviewer = ap('dispatch', t, '--review', '--agent', 'claude').dispatch
    // 用量和失联都由平台自己发现，网页不刷新也会更新
    const cwd = join(home, 'data/worktrees', t)
    put(join(home, `sessions/.claude/projects/x-${t}/s.jsonl`), [{ type: 'user', cwd, message: { content: 'orca-x' } },
      { type: 'assistant', cwd, message: { id: 'm', model: 'claude-x', usage: { input_tokens: 20000, cache_read_input_tokens: 300000, output_tokens: 5000 } } }].map((r) => JSON.stringify(r)).join('\n') + '\n')
    await page.goto(`${url}/#/task/${t}`)
    await expect(page.getByText('用量 32.5 万（新输入 2.0 万，缓存 30.0 万，输出 5000），1 次调用')).toBeVisible({ timeout: 10_000 })
    orca('exited')
    await page.goto(`${url}/#/`)
    await expect(page.getByText('Worker 需要核实：已退出，没有交付')).toBeVisible({ timeout: 10_000 })
    await expect(page.getByText('不能派工')).toHaveCount(1)
    await expect(page.getByRole('progressbar', { name: 'Codex 本周已用' })).toBeVisible()
    orca('live')
    await expect(page.getByText(/Worker 需要核实/)).toHaveCount(0, { timeout: 10_000 })
    run(join(home, 'data/workers', reviewer, 'ap'), 'review', t, '--verdict', 'pass')
    await page.goto(`${url}/#/task/${t}`)
    await page.getByRole('button', { name: '运行测试' }).click()
    await expect(page.getByText('2/2 通过')).toBeVisible({ timeout: 60_000 })
    await page.getByRole('link', { name: 'RUN-1' }).first().click()
    await expect(page.getByLabel('Agent 收到的回执')).toContainText('"passed":2')
    await expect(page.locator('pre.log').first()).toContainText('2 passed')
    await page.getByRole('button', { name: /^截图/ }).first().click()
    await expect.poll(() => page.locator('.ant-image img').evaluate((e) => e.naturalWidth)).toBeGreaterThan(0)
    await page.getByRole('button', { name: /^录像/ }).first().click()
    await expect.poll(() => page.locator('video').evaluate((e) => e.readyState)).toBeGreaterThan(0)
    ap('accept', t, '1', '--run', 'RUN-1')
    try { ap('close', t, '--risk-left', '无') } catch { /* 中风险任务由用户关闭 */ }
    await page.goto(`${url}/#/task/${t}`)
    await page.getByRole('button', { name: '验收并关闭' }).click()
    await expect(page.getByText('任务已关闭').first()).toBeVisible()
    // 治理面板：/session 展示真实自检与主控租约、/workers 支持额度池暂停/恢复、/review 展示后端计分板
    ap('claim', 'demo-app', '--ttl', '600')
    await page.goto(`${url}/#/session`)
    await expect(page.getByText('管理服务与数据库')).toBeVisible()
    await expect(page.getByRole('button', { name: '释放租约' })).toBeVisible()
    await page.getByRole('button', { name: '释放租约' }).click()
    await expect(page.getByText('空闲（无活跃租约）')).toBeVisible()
    await page.goto(`${url}/#/workers`)
    await expect(page.getByText('模型额度池治理')).toBeVisible()
    await page.getByRole('button', { name: '暂停池' }).first().click()
    await expect(page.getByText('已暂停').first()).toBeVisible()
    await page.getByRole('button', { name: '恢复池' }).first().click()
    await page.goto(`${url}/#/flow`)
    await page.getByText('里程碑', { exact: true }).first().click()
    await expect(page.locator('main').getByText('DA-T1').first()).toBeVisible()
    await expect(page.locator('main').getByText('标题检查主题').first()).toBeVisible()
    await page.getByRole('link', { name: /DA-T1.*标题检查主题/ }).click()
    await expect(page).toHaveURL(/#\/topics/)
    await expect(page.locator('main').getByText('五阶段交付流水线')).toBeVisible()
    // 切换文档视图检查实施计划，再切回画布在 Stage 3 一键合入主线并自动发起发布准备
    await page.getByText('文档与任务', { exact: true }).click()
    await expect(page.locator('main').getByText('补浏览器测试')).toBeVisible()
    await page.getByText('交付画布', { exact: true }).click()
    await page.getByRole('button', { name: new RegExp(`${t}.*检查标题`) }).click()
    await expect(page.getByLabel('任务检视面板').getByText('验收标准')).toBeVisible()
    await page.getByRole('button', { name: /INT-1.*待确认合入 main/ }).click()
    // prod 没写 approve，默认由用户批准：两段确认，合入只写主线，发布停在「待批准」
    const panel = page.getByLabel('任务检视面板'), rel = 'REL-1'
    const liveNow = () => readFileSync(join(home, 'live'), 'utf8').trim()
    const merge = panel.getByRole('button', { name: '合入主线（发布将停在待批准）', exact: true })
    await expect(merge).toBeVisible({ timeout: 15_000 })
    await expect(page.locator('main').getByText(/自动部署（CD）|自动放行/)).toHaveCount(0)
    await merge.click()
    await expect(panel.getByText('已合入', { exact: true })).toBeVisible({ timeout: 15_000 })
    await expect(page.getByText(`${rel} 将停在待批准`)).toBeVisible()
    await expect(panel.getByRole('link', { name: rel, exact: true })).toBeVisible()
    expect(ap('rel', rel, '--wait').status).toBe('待批准')
    expect(liveNow()).toBe('old')
    await expect(page.getByRole('button', { name: /HUMAN GATE.*等你批准部署/ })).toBeVisible({ timeout: 15_000 })
    await expect(page.locator('main').getByText('已上线', { exact: true })).toHaveCount(0)
    // 主会话不能替用户批准、取消或退回这次生产发布
    const refused = (...a) => { try { ap(...a) } catch (e) { return String(e.stdout) } return '' }
    for (const args of [['deploy', rel], ['cancel', rel], ['rollback', rel, '--reason', 'x']]) expect(refused(...args), args.join(' ')).toContain('只能由用户')
    expect(ap('rel', rel).status).toBe('待批准')
    expect(liveNow()).toBe('old')
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(1280)
    await page.goto(`${url}/#/review`)
    await expect(page.getByText('派工结果登记率')).toBeVisible()
    await expect(page.getByText('模型绩效与净 Token 成本矩阵')).toBeVisible()
    // 第二段确认：用户在看板批准 -> 实时日志 -> 退回旧版本
    await page.goto(`${url}/#/`)
    await expect(page.getByText('可以部署：demo-app')).toBeVisible()
    await page.goto(`${url}/#/releases`)
    await page.getByRole('button', { name: '批准部署' }).click()
    const approve = page.getByRole('dialog')
    await expect(approve.getByText('备份数据')).toBeVisible()
    await expect(approve.getByText(/自动退回/)).toBeVisible()
    await approve.getByRole('button', { name: '确认部署' }).click()
    // 部署过程中，从记录进入实时日志，不用刷新
    await page.getByRole('link', { name: rel }).first().click()
    await expect(page.getByLabel('实时日志')).toContainText('正在写入', { timeout: 15_000 })
    // 运行中也能回看已完成的步骤，再跟回最新一步
    await page.getByRole('button', { name: /备份数据/ }).click()
    await expect(page.getByLabel('实时日志')).not.toContainText('正在写入')
    await page.getByRole('button', { name: '跟随最新一步' }).click()
    await expect(page.getByLabel('实时日志')).toContainText('正在写入')
    await expect(page.getByRole('button', { name: /^退回/ })).toBeVisible({ timeout: 30_000 })
    const line = page.getByLabel(`${rel} 的记录`)
    for (const text of ['开始准备', '批准部署', '部署完成']) await expect(line).toContainText(text)
    for (const text of ['写入版本', '健康检查']) await expect(page.getByLabel('部署', { exact: true }).getByRole('button', { name: text }).first()).toBeVisible()
    expect(liveNow()).toHaveLength(40)
    // 批准后主题才变为「已上线」
    await page.goto(`${url}/#/topics?id=DA-T1`)
    await expect(page.locator('main').getByText('已上线', { exact: true }).first()).toBeVisible({ timeout: 30_000 })
    await page.goto(`${url}/#/release/${rel}`)
    await page.getByRole('button', { name: /^退回/ }).click()
    await page.getByLabel('退回原因会写入日志').fill('演练')
    await page.getByRole('button', { name: '确认退回' }).click()
    await expect(page.getByText('已回退', { exact: true })).toBeVisible({ timeout: 30_000 })
    expect(liveNow()).toBe('old')
    if (hasDocker) await services(page, { url, home, ap, run, put, name: `ap-live-${port}-${engine.name()}` })
    process.kill(Number(readFileSync(join(home, 'data/server.pid'), 'utf8')))
    await expect(page.getByText(/连接已断开/)).toBeVisible({ timeout: 15_000 })
    const before = problems.filter((p) => !/ERR_|Failed to load|EventSource|connect|access control|Could not/i.test(p))
    expect(before).toEqual([])
    ap('up')
    await expect(page.getByText(/连接已断开/)).toHaveCount(0, { timeout: 15_000 })
    console.log(`${engine.name()} 通过`)
  } finally {
    await browser.close()
    try { process.kill(Number(readFileSync(join(home, 'data/server.pid'), 'utf8'))) } catch { /* 已停止 */ }
  }
}
