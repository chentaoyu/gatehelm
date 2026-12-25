// 平台统一的浏览器测试配置。路径由流水线传入，项目只需要写测试文件。
import { defineConfig, devices } from '@playwright/test'

const env = (name: string) => process.env[name] ?? (() => { throw new Error(`缺少 ${name}，请通过平台运行`) })()
// 部署后的冒烟测试直接访问已部署的地址，不另起服务
const deployed = process.env.AP_BASE_URL
const url = deployed ?? `http://127.0.0.1:${env('AP_WEB_PORT')}`

export default defineConfig({
  testDir: env('AP_TESTS'),
  outputDir: env('AP_OUT'),
  timeout: 30_000,
  forbidOnly: true,
  retries: 0,
  reporter: [['list'], ['junit', { outputFile: env('AP_JUNIT') }]],
  use: { baseURL: url, screenshot: 'on', video: 'on' },
  projects: [
    { name: 'desktop', use: devices['Desktop Chrome'] },
    { name: 'phone', use: devices['iPhone 14'] },
  ],
  webServer: deployed ? undefined : { command: `python3 -m http.server ${env('AP_WEB_PORT')} --bind 127.0.0.1`, cwd: env('AP_SERVE'), url },
})
