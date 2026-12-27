import { execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { defineConfig, devices } from '@playwright/test'

function pickPort() {
  const code = "const s=require('net').createServer();s.listen(0,'127.0.0.1',()=>{console.log(s.address().port);s.close()})"
  return execFileSync(process.execPath, ['-e', code], { encoding: 'utf8' }).trim()
}

const port = (process.env.AP_E2E_PORT ||= pickPort())
const slug = createHash('sha1').update(process.cwd()).digest('hex').slice(0, 8)
const outputDir = (process.env.AP_E2E_OUT ||= join(tmpdir(), `ap-e2e-${slug}-${process.pid}`))
const baseURL = `http://127.0.0.1:${port}`
// 只由脚本的 --project / --grep 选档，继承的旧变量不能缩小发布验证范围。
const profile = process.env.E2E_PROFILE
if (profile !== undefined && profile !== 'full' && profile !== 'critical') {
  throw new Error(`Invalid E2E_PROFILE: ${JSON.stringify(profile)}. Use e2e:full or e2e:critical.`)
}

const sizes = { wide: [1440, 900], beside: [760, 900], phone: [390, 844] } as const
const browsers = { chromium: devices['Desktop Chrome'], webkit: devices['Desktop Safari'] }
const allProjects = Object.entries(browsers).flatMap(([b, device]) => Object.entries(sizes).map(([s, [width, height]]) => ({
  name: `${b}-${s}`, use: { ...device, viewport: { width, height } },
})))

export default defineConfig({
  testDir: 'tests', testMatch: '*.e2e.ts', outputDir, reporter: 'line', retries: 0,
  use: { baseURL },
  webServer: { command: `pnpm exec vite preview --host 127.0.0.1 --port ${port} --strictPort`, url: baseURL, reuseExistingServer: false },
  projects: allProjects,
})
