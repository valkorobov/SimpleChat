import { defineConfig } from '@playwright/test'

export default defineConfig({
  testDir: './e2e',
  // Tests issue their own single-use invitations. Keep local registration bursts bounded.
  workers: 1,
  retries: 0,
  timeout: 60_000,
  expect: { timeout: 10_000 },
  reporter: 'line',
  preserveOutput: 'never',
  use: {
    baseURL: process.env.SIMPLECHAT_BASE_URL ?? 'https://localhost:8443',
    ignoreHTTPSErrors: true,
    actionTimeout: 10_000,
    serviceWorkers: 'block',
    screenshot: 'off',
    trace: 'off',
    video: 'off',
  },
})
