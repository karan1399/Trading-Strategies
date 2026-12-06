import { test, expect } from '@playwright/test';

// The HTTP server and calculations are real; market/ledger inputs are explicit
// deterministic TEST fixtures. These tests do NOT certify exchange/MT5 access.
test.beforeEach(async ({ page }) => {
  page._errors = [];
  page.on('pageerror', error => page._errors.push(error.message));
  await page.route('**/*', route => new URL(route.request().url()).hostname === '127.0.0.1' ? route.continue() : route.abort());
  await page.routeWebSocket(/wss?:\/\//, ws => ws.close());
});
test.afterEach(async ({ page }) => { expect(page._errors).toEqual([]); });

async function openChart(page) {
  await page.goto('/');
  await expect(page.locator('.chart-empty')).toHaveCount(0);
  await expect(page.locator('.chart-readout')).toContainText('Close');
}
async function settings(page) {
  if (!await page.locator('.chart-settings').getAttribute('open').then(v => v !== null)) {
    await page.locator('.chart-settings > summary').click();
  }
}
async function changeQuery(page, action, param, value) {
  const response = page.waitForResponse(r => {
    const u = new URL(r.url());
    return u.pathname === '/api/liq/chart' && u.searchParams.get(param) === value && r.ok();
  });
  await action();
  const data = await (await response).json();
  expect(data.ok).toBe(true);
  expect(data.candles).toHaveLength(320);
  await expect(page.locator('.chart-empty')).toHaveCount(0);
  return data;
}

test('HTTP chart data becomes painted candles, metrics and footprint ladder; execution is disabled', async ({ page, request }) => {
  const chartResponse = page.waitForResponse(r => r.url().includes('/api/liq/chart?') && r.ok());
  await openChart(page);
  const payload = await (await chartResponse).json();
  expect(payload.heatCells.length).toBeGreaterThan(0);
  expect(payload.walls.length).toBeGreaterThan(0);
  await expect(page.getByRole('switch', { name: /MT5 auto execution/ })).toBeDisabled();
  await expect(page.locator('#kpiRibbon')).toContainText('$5.00M');
  await expect(page.locator('.footprint-ladder')).toContainText('POC');
  // Inspect actual raster output: mounting an empty canvas is NOT a chart pass.
  await expect.poll(() => page.locator('.chart-viewport canvas').evaluateAll(canvases => {
    let colored = 0;
    for (const canvas of canvases) {
      const ctx = canvas.getContext('2d');
      if (!ctx) continue;
      const pixels = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
      for (let i = 0; i < pixels.length; i += 4) {
        if (pixels[i + 1] > 130 && pixels[i] < 70 && pixels[i + 2] > 80) colored++;
      }
    }
    return colored;
  })).toBeGreaterThan(100);
  expect((await request.post('/api/liq/live-engine/toggle', { data: { enabled: true } })).status()).toBe(403);
});

test('all timeframe controls fetch the selected series and update the chart', async ({ page }) => {
  await openChart(page);
  for (const tf of ['5m', '30m', '1h', '2h', '4h', '1d', '15m']) {
    const data = await changeQuery(page, () => page.locator('#tfGrp').getByRole('button', { name: tf, exact: true }).click(), 'tf', tf);
    expect(data.tf).toBe(tf);
    await expect(page.locator('#tfGrp').getByRole('button', { name: tf, exact: true })).toHaveAttribute('aria-pressed', 'true');
  }
});

test('history, model, scope, display settings and saved layout survive reload', async ({ page }) => {
  await openChart(page);
  await settings(page);
  for (const model of ['2', '3', '1']) {
    const data = await changeQuery(page, () => page.locator('#modGrp').selectOption(model), 'model', model);
    expect(data.model).toBe(Number(model));
  }
  for (const mode of ['pair', 'coin']) {
    expect((await changeQuery(page, () => page.locator('#modeGrp').selectOption(mode), 'mode', mode)).mode).toBe(mode);
  }
  await page.locator('#lensGrp').selectOption('heat');
  await page.locator('#sensGrp').selectOption('high');
  await page.locator('#heatPaletteBtn').selectOption('neon');
  await page.locator('#saveLayoutBtn').click();
  await expect.poll(() => page.evaluate(() => JSON.parse(localStorage.getItem('terminalLayout.v1')).heatPalette)).toBe('neon');
  await page.reload();
  await expect(page.locator('.chart-readout')).toContainText('Close');
  await settings(page);
  await expect(page.locator('#lensGrp')).toHaveValue('heat');
  await expect(page.locator('#sensGrp')).toHaveValue('high');
  await expect(page.locator('#heatPaletteBtn')).toHaveValue('neon');
  await page.keyboard.press('Escape');
  for (const [label, win] of [['1D','24h'], ['5D','5d'], ['1M','30d'], ['ALL','all'], ['1W','7d']]) {
    await changeQuery(page, () => page.getByRole('group', { name: 'Quick history ranges' }).getByRole('button', { name: label, exact: true }).click(), 'window', win);
  }
});

test('market search changes HTTP query and rendered market, not only the label', async ({ page }) => {
  await openChart(page);
  await page.locator('#cmdKBtn').click();
  const dialog = page.getByRole('dialog');
  await dialog.getByRole('combobox').fill('ETH');
  await changeQuery(page, () => dialog.getByRole('option', { name: /Ethereum/ }).first().click(), 'sym', 'ETH');
  await expect(dialog).not.toBeVisible();
  await expect(page.locator('.chart-readout')).toContainText('ETH');
  await expect(page.locator('#livePrice')).toContainText('20');
});

test('footprint modes, cluster modes, tick sizing and overlays interact without render errors', async ({ page }) => {
  await openChart(page);
  for (const name of ['Footprint', 'FP + Liq', 'Candles', 'Footprint']) {
    await page.locator('#chartTypeGrp').getByRole('button', { name, exact: true }).click();
    await expect(page.locator('#chartTypeGrp').getByRole('button', { name, exact: true })).toHaveAttribute('aria-pressed', 'true');
  }
  await settings(page);
  for (const cluster of ['delta_profile', 'vol_delta', 'heat_ladder', 'bid_ask']) await page.locator('#fpClusterModeGrp').selectOption(cluster);
  const fpResponse = page.waitForResponse(r => r.url().includes('/api/liq/fp?') && new URL(r.url()).searchParams.get('tick_mult') === '2');
  await page.locator('#fpTickMultGrp').selectOption('2');
  expect((await (await fpResponse).json()).coveredBars).toBeGreaterThan(0);
  for (const label of ['EMA ribbon', 'VWAP bands', 'Key levels', 'Liq profile', 'Signals', 'GEX levels', 'Icebergs', 'Whale orders']) {
    const control = page.locator('.settings-toggles').getByLabel(label, { exact: true });
    const original = await control.isChecked();
    await control.setChecked(!original);
    await expect(control).toBeChecked({ checked: !original });
    await control.setChecked(original);
  }
});

test('replay steps and exits; focus mode can be exited', async ({ page }) => {
  await openChart(page);
  await page.getByRole('button', { name: 'Replay', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Exit replay' })).toBeVisible();
  await page.getByRole('button', { name: 'Step replay forward' }).click();
  await page.getByRole('button', { name: 'Play replay' }).click();
  await expect(page.getByRole('button', { name: 'Pause replay' })).toBeVisible();
  await page.getByRole('button', { name: 'Pause replay' }).click();
  await page.getByRole('button', { name: 'Exit replay' }).click();
  await expect(page.getByRole('button', { name: 'Replay', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Focus chart', exact: true }).click();
  await expect(page.locator('.terminal-shell')).toHaveClass(/is-focused/);
  await page.getByRole('button', { name: 'Exit focus mode', exact: true }).click();
  await expect(page.locator('.terminal-shell')).not.toHaveClass(/is-focused/);
});

test('order-flow views and tape filters are usable; unavailable APIs remain explicitly degraded', async ({ page }) => {
  await openChart(page);
  for (const [button, panel] of [['#sideTabIceBtn','#liveIceSection'], ['#sideTabDomBtn','#liveDomSection'], ['#sideTabWhalesBtn','#liveWhalesSection']]) {
    await page.locator(button).click();
    await expect(page.locator(panel)).toBeVisible();
  }
  await page.locator('#sideTabSweepBtn').click();
  await expect(page.locator('.orderflow-panel')).toContainText(/Sweep/i);
  await page.locator('#sideTabRiskBtn').click();
  await expect(page.locator('.orderflow-panel')).toContainText(/Risk/i);
  await page.locator('#sideTabLiqBtn').click();
  await expect(page.locator('#liveLiqList')).toContainText('400.0K');
  await page.locator('#liqVenueGrp').getByRole('button', { name: 'OKX', exact: true }).click();
  await expect(page.locator('#liveLiqList')).toContainText('No matching liquidations');
  await page.locator('#liqVenueGrp').getByRole('button', { name: 'BN', exact: true }).click();
  await expect(page.locator('#liveLiqList')).toContainText('400.0K');
  await page.locator('#liqThreshSel').selectOption('500000');
  await expect(page.locator('#liveLiqList')).toContainText('No matching liquidations');
  await page.locator('#tradeSignalsBtn').click();
  await expect(page.getByRole('region', { name: 'Scrollable signals and watches' })).toBeVisible();
  const sound = page.getByRole('switch', { name: 'Trade signal sound' });
  const old = await sound.getAttribute('aria-checked');
  await sound.click();
  await expect(sound).toHaveAttribute('aria-checked', old === 'true' ? 'false' : 'true');
  await page.getByRole('button', { name: 'Strategy rules' }).click();
  await expect(page.locator('.trade-signals-panel')).toContainText('4H EMA 233');
});

test('each analytics drawer opens, including explicit quant-unavailable state', async ({ page }) => {
  await openChart(page);
  const nav = page.getByRole('navigation', { name: 'Analytics panels' });
  for (const name of [/^Signals/, /^Walls/, /Conf & GEX/, /^Icebergs/, /^Quant/, /^ML Engine/]) {
    const button = nav.getByRole('button', { name });
    await button.click();
    await expect(page.getByRole('region', { name: 'Analytics workspace' })).toBeVisible();
    await expect(button).toHaveAttribute('aria-expanded', 'true');
    await button.click();
    await expect(button).toHaveAttribute('aria-expanded', 'false');
  }
  await expect(page.locator('.api-health-banner')).toContainText('Data APIs degraded');
  await page.locator('.api-health-banner > summary').click();
  await expect(page.locator('.api-health-banner')).toContainText('/api/liq/quant');
  await expect(page.locator('.api-health-banner')).toContainText('Empty panels do not confirm zero events');
});

test('HTML gateway failure is actionable and Retry chart recovers to real rendered candles', async ({ page }) => {
  await page.route('**/api/liq/chart?**', route => route.fulfill({ status: 502, contentType: 'text/html', body: '<!DOCTYPE html><h1>Gateway failed</h1>' }));
  await page.goto('/');
  await expect(page.locator('.chart-empty')).toContainText('Chart unavailable');
  await expect(page.locator('.chart-empty')).toContainText('non-JSON response (HTTP 502)');
  await expect(page.locator('.chart-empty')).not.toContainText('Unexpected token');
  await expect(page.locator('.api-health-banner')).toBeVisible();
  // The diagnostics banner must not overlap/reorder the footer or chart.
  const chartBox = await page.locator('.chart-panel').boundingBox();
  const footerBox = await page.locator('.workspace-footer').boundingBox();
  expect(footerBox.y).toBeGreaterThanOrEqual(chartBox.y + chartBox.height - 1);
  await page.unroute('**/api/liq/chart?**');
  await page.getByRole('button', { name: 'Retry chart', exact: true }).click();
  await expect(page.locator('.chart-empty')).toHaveCount(0);
  await page.mouse.move(0, 0);
  await expect(page.locator('.chart-readout')).toContainText('Close');
  await page.locator('.api-health-banner > summary').click();
  await expect(page.locator('.api-health-banner')).not.toContainText('/api/liq/chart:');
});

test('mobile chart, settings, order-flow navigation and error diagnostics fit viewport', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await openChart(page);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.getByRole('button', { name: 'Order flow', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Back to chart' })).toBeVisible();
  await page.getByRole('button', { name: 'Back to chart' }).click();
  await settings(page);
  await expect(page.locator('#modGrp')).toBeVisible();
  await page.keyboard.press('Escape');
  await page.locator('.api-health-banner > summary').click();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});


test('seeded iceberg, DOM, deep-trade and whale records render and pin/clear chart levels', async ({ page }) => {
  await openChart(page);
  await page.locator('#sideTabIceBtn').click();
  await expect(page.locator('#liveIceList')).toContainText('BUY ICE');
  await page.locator('#liveIceList').getByText('BUY ICE', { exact: true }).click();
  await expect(page.getByRole('button', { name: 'Clear Pin', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Clear Pin', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Clear Pin', exact: true })).toHaveCount(0);
  await page.locator('#sideTabDomBtn').click();
  await expect(page.locator('#liveDomSection')).toContainText('MID $40005.0');
  await page.locator('#liveDomSection').getByText('40010.0', { exact: true }).click();
  await expect(page.getByRole('button', { name: 'Clear Pin', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Clear Pin', exact: true }).click();
  await page.locator('#deepTradesModeBtn').click();
  await expect(page.locator('#liveDomSection')).toContainText('800.0K');
  await page.locator('#sideTabWhalesBtn').click();
  await expect(page.locator('#liveWhalesList')).toContainText('TEST Whale');
  await page.locator('#liveWhalesList').getByText('TEST Whale', { exact: true }).click();
  await expect(page.getByRole('button', { name: 'Clear Pin', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Clear Pin', exact: true }).click();
});
