import { defineConfig, devices } from '@playwright/test'

const sizes = { wide: [1440, 900], beside: [760, 900], phone: [390, 844] } as const
const browsers = { chromium: devices['Desktop Chrome'], webkit: devices['Desktop Safari'] }
export default defineConfig({
  testDir: 'tests', testMatch: '*.e2e.ts', outputDir: '/tmp/ap-e2e', reporter: 'line',
  use: { baseURL: 'http://127.0.0.1:7421' },
  webServer: { command: 'pnpm exec vite preview', url: 'http://127.0.0.1:7421', reuseExistingServer: false },
  projects: Object.entries(browsers).flatMap(([b, device]) => Object.entries(sizes).map(([s, [width, height]]) => ({
    name: `${b}-${s}`, use: { ...device, viewport: { width, height } },
  }))),
})
