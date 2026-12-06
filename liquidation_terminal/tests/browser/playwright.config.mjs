import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: '.',
  testMatch: 'terminal.spec.mjs',
  timeout: 60_000,
  expect: { timeout: 15_000 },
  workers: 1,
  fullyParallel: false,
  outputDir: '../../../.cache/terminal-browser-results',
  reporter: [['list']],
  use: {
    baseURL: 'http://127.0.0.1:3061',
    viewport: { width: 1440, height: 1000 },
    screenshot: 'only-on-failure',
    trace: 'retain-on-failure',
    launchOptions: {
      ...(process.env.TERMINAL_CHROMIUM_PATH ? { executablePath: process.env.TERMINAL_CHROMIUM_PATH } : {}),
      args: ['--no-sandbox', '--disable-dev-shm-usage', '--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'],
    },
  },
  webServer: {
    command: `${process.env.TERMINAL_PYTHON || 'python'} liquidation_terminal/tests/browser/fixture_server.py`,
    cwd: '../../..',
    url: 'http://127.0.0.1:3061/health',
    timeout: 60_000,
    reuseExistingServer: false,
  },
});
