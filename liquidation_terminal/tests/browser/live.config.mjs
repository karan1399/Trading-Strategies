import { defineConfig } from '@playwright/test';

// Intentionally no webServer/fixture process: this targets the running terminal.
export default defineConfig({
  testDir: '.',
  testMatch: 'terminal.live.spec.mjs',
  timeout: 120_000,
  expect: { timeout: 30_000 },
  workers: 1,
  fullyParallel: false,
  outputDir: '../../../.cache/terminal-live-results',
  reporter: [['list']],
  use: {
    baseURL: process.env.TERMINAL_LIVE_URL || 'http://127.0.0.1:3057',
    viewport: { width: 1440, height: 1000 },
    screenshot: 'only-on-failure',
    trace: 'retain-on-failure',
    launchOptions: {
      ...(process.env.TERMINAL_CHROMIUM_PATH ? { executablePath: process.env.TERMINAL_CHROMIUM_PATH } : {}),
      args: ['--no-sandbox', '--disable-dev-shm-usage', '--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'],
    },
  },
});
