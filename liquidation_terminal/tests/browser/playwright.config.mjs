import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { defineConfig } from '@playwright/test';

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..');
const venvPythonPosix = path.join(repoRoot, '.venv', 'bin', 'python');
const venvPythonWin = path.join(repoRoot, '.venv', 'Scripts', 'python.exe');
const resolvedPython =
  process.env.TERMINAL_PYTHON ||
  (fs.existsSync(venvPythonPosix) ? venvPythonPosix : fs.existsSync(venvPythonWin) ? venvPythonWin : 'python');

export default defineConfig({
  testDir: '.',
  testMatch: 'terminal.spec.mjs',
  timeout: 60_000,
  expect: { timeout: 15_000 },
  workers: 1,
  fullyParallel: false,
  outputDir: '../../../.cache/terminal-browser-results',
  reporter: process.env.GITHUB_ACTIONS ? [['list'], ['github']] : [['list']],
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
    command: `"${resolvedPython}" liquidation_terminal/tests/browser/fixture_server.py`,
    cwd: '../../..',
    url: 'http://127.0.0.1:3061/health',
    timeout: 60_000,
    reuseExistingServer: false,
  },
});
