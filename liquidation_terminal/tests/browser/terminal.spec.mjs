import { test, expect } from '@playwright/test';
import { TRADE_LOG_STORAGE_KEY } from '../../ui/src/utils/liquidationSpikeSignal.ts';

// The HTTP server and calculations are real; market/ledger inputs are explicit
// deterministic TEST fixtures. These tests do NOT certify exchange/MT5 access.
test.beforeEach(async ({ page }) => {
  page._errors = [];
  page.on('pageerror', error => page._errors.push(error.message));
  await page.route('**/*', route => new URL(route.request().url()).hostname === '127.0.0.1' ? route.continue() : route.abort());
  await page.route('**/health', route => route.fulfill({
    json: { ok: true, outbound_exchange_reachable: true },
  }));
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
async function selectFlow(page, selector) {
  const menu = page.locator('.flow-views-menu');
  if ((await menu.getAttribute('open')) === null) await menu.locator('summary').click();
  await menu.locator(selector).click();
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

test('account strip renders verified risk, then redacts it when the snapshot is stale', async ({ page }) => {
  const snapshotTime = new Date();
  await page.clock.install({ time: snapshotTime });
  await page.route('**/api/liq/live-engine', route => route.fulfill({ json: {
    ok: true,
    updated_at: snapshotTime.toISOString(),
    execution_control_available: false,
    equity_verified: true,
    equity_usd: 4980,
    mt5_status: { connected: true, account_match: true, company: 'FundedNext', balance: 4950, book_risk_verified: true },
    prop_firm: { phase_start_balance_usd: 5000, profit_target_usd: 200 },
    breaker_state: { day_start_eq: 5020, daily_drop_usd: 40, peak_eq: 5020, dd_pct: 0.8 },
    dd_limit_pct: 3,
    spread_gate: { enabled: true, daily_loss_halt_usd: 150, max_sl_ratio: 0.14 },
    book_risk_usd: 20,
    max_book_risk_usd: 80,
    open_positions: [],
  } }));
  await page.goto('/');
  const hud = page.locator('.top-cards-dock').getByRole('region', { name: 'Live account and risk' });
  await expect(hud).toContainText('$4,980.00');
  await expect(hud).toContainText('$250.00');
  await expect(hud).toContainText('$110.00');
  await expect(hud.locator('.propfirm-kpi-card')).toHaveCount(6);
  await expect(hud).toContainText('No open legs');
  await page.clock.fastForward(61_000);
  await expect(hud).toContainText('Verified MT5 snapshot unavailable');
  await expect(hud.locator('.propfirm-kpi-card')).toHaveCount(0);
  await expect(hud).not.toContainText('$4,980.00');
});

for (const viewport of [{ width: 1280, height: 800 }, { width: 1920, height: 1080 }]) {
  test(`two-row chrome and three-layer cards fit ${viewport.width}x${viewport.height}`, async ({ page }, testInfo) => {
    const consoleErrors = [];
    page.on('console', message => {
      if (message.type() === 'error' && !/^Failed to load resource|^WebSocket connection/.test(message.text())) consoleErrors.push(message.text());
    });
    await page.setViewportSize(viewport);
    const confirmedAt = Math.floor(Date.now() / 1800_000) * 1800;
    const row = { sym: 'BTC', side: 'short', status: 'DRY_OPEN', setup_tag: 'Z2', confirm_bar_at: confirmedAt - 1800,
      opened_ts: confirmedAt, spike_at: confirmedAt - 3600, entry_price: 40125.33, sl_price: 40275.45,
      tp_price: 39600, expected_r: 3.5, z_score: 3.14, closed_atr: 65, liq_usd: 920000, risk_usd: 6, fr_bps: 0.12 };
    await page.route('**/api/liq/narrative-config', route => route.fulfill({ json: { ok: true, mode: 'LEGACY_EMA', assets: {} } }));
    await page.route('**/api/liq/dry-tick', route => route.fulfill({ json: { ok: true, ledger_revision: 100, z2_trades: [row] } }));
    await page.route('**/api/liq/live-engine', route => route.fulfill({ json: {
      ok: true, updated_at: new Date().toISOString(), execution_control_available: false, equity_verified: true,
      equity_usd: 4998, mt5_status: { connected: true, account_match: true, book_risk_verified: true, company: 'FundedNext', balance: 4951 },
      pnl_summary: { mt5_closed_pnl_usd: 17.5 },
      prop_firm: { phase_start_balance_usd: 5000, profit_target_usd: 200 },
      breaker_state: { day_start_eq: 5000, daily_drop_usd: 2 }, spread_gate: { enabled: true, daily_loss_halt_usd: 150 },
      book_risk_usd: 21, open_positions: [], ledger_revision: 100, z2_trades: [row], z2SignalWriter: 'backend',
      signal_telemetry: [{ sym: 'BTC', side: 'short', setupTag: 'Z2', confirmBarAt: confirmedAt - 1800,
        confirmedAt, convictionTier: 'A+', legendAligned: true, physScore: 4 }],
    } }));
    await openChart(page);
    await expect(page.locator('#sideTabTradeBtn')).toHaveAttribute('aria-pressed', 'true');
    await expect(page.locator('.top-cards-dock .propfirm-kpi-card')).toHaveCount(7);
    await expect(page.locator('#kpiRibbon')).toBeVisible();
    await expect(page.locator('#kpiRibbon .market-metric')).toHaveCount(7);
    await expect(page.getByRole('region', { name: 'Analytics workspace' })).toHaveCount(0);
    const { header, toolbar, chart, canvas, footer, controlsFit } = await page.evaluate(() => {
      const box = selector => document.querySelector(selector).getBoundingClientRect().toJSON();
      const fit = (container, selectors) => {
        const bounds = box(container);
        return selectors.map(box).every((item, i, items) => item.left >= bounds.left - 1 && item.right <= bounds.right + 1 &&
          item.top >= bounds.top - 1 && item.bottom <= bounds.bottom + 1 && (!i || item.left >= items[i - 1].right - 1));
      };
      return { header: box('.workspace-header'), toolbar: box('.chart-toolbar'), chart: box('.chart-panel'), canvas: box('.chart-viewport'), footer: box('.workspace-footer'),
        controlsFit: fit('.workspace-header', ['.workspace-context', '#cmdKBtn', '.workspace-actions']) &&
          fit('.chart-toolbar', ['.chart-toolbar-main', '.chart-actions']) && fit('.chart-primary-controls', ['#tfGrp', '#chartTypeGrp']) &&
          document.documentElement.scrollWidth <= innerWidth };
    });
    expect(header.height).toBe(44);
    expect(toolbar.height).toBe(40);
    expect(chart.top).toBeLessThanOrEqual(210);
    expect(canvas.top).toBeLessThanOrEqual(260);
    expect(chart.height).toBeGreaterThan(viewport.height * .66);
    expect(footer.height).toBe(32);
    expect(controlsFit).toBe(true);
    const card = page.getByRole('article', { name: 'BTC short RUNNING' }).first();
    await expect(card).toBeVisible();
    await expect(card).toContainText('Legend A+');
    await expect(card.locator('.signal-price')).toHaveCount(4);
    expect(await card.locator('.signal-price').evaluateAll(cells => cells.every((cell, i) => {
      const current = cell.getBoundingClientRect();
      const first = cells[0].getBoundingClientRect();
      return Math.abs(current.top - first.top) < 1 && cell.scrollWidth <= cell.clientWidth + 1 &&
        (!i || current.left >= cells[i - 1].getBoundingClientRect().right - 1);
    }))).toBe(true);
    if (process.env.TERMINAL_CAPTURE_LAYOUT) await page.screenshot({ path: testInfo.outputPath('compact.png') });
    await expect(card.getByText('Funding · non-gating')).toHaveCount(0);
    await card.getByRole('button', { name: 'Details' }).click();
    await expect(card).toContainText('0.12 bps');
    await expect(card).toContainText('Crypto Init 4/5');
    await card.getByRole('button', { name: 'Details' }).click();
    await expect(card.getByText('Funding · non-gating')).toHaveCount(0);
    expect(consoleErrors).toEqual([]);
  });
}

test('HTTP chart data becomes painted candles, metrics and footprint ladder; execution is disabled', async ({ page, request }) => {
  const chartResponse = page.waitForResponse(r => r.url().includes('/api/liq/chart?') && r.ok());
  await openChart(page);
  const payload = await (await chartResponse).json();
  expect(payload.heatCells.length).toBeGreaterThan(0);
  expect(payload.walls.length).toBeGreaterThan(0);
  await expect(page.getByRole('switch', { name: /MT5 auto execution/ })).toBeDisabled();
  await expect(page.locator('#kpiRibbon')).toContainText('$5.00M');
  await selectFlow(page, '#sideTabLiqBtn');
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
  for (const win of ['24h', '5d', '30d', 'all', '7d']) {
    await changeQuery(page, () => page.getByRole('combobox', { name: 'History window' }).selectOption(win), 'window', win);
  }
});

test('market search changes HTTP query and rendered market, not only the label', async ({ page }) => {
  await openChart(page);
  await page.locator('#cmdKBtn').click();
  const dialog = page.getByRole('dialog');
  await dialog.getByRole('combobox').fill('ETH');
  await changeQuery(page, () => dialog.getByRole('option', { name: /Ethereum/ }).first().click(), 'sym', 'ETH');
  await expect(dialog).not.toBeVisible();
  await page.locator('#symSelect').hover();
  await expect(page.locator('#symSelect')).toHaveText('ETH');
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
  await page.locator('.overlay-disclosure > summary').click();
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
    await selectFlow(page, button);
    await expect(page.locator(panel)).toBeVisible();
  }
  await selectFlow(page, '#sideTabSweepBtn');
  await expect(page.locator('.orderflow-panel')).toContainText(/Sweep/i);
  await selectFlow(page, '#sideTabRiskBtn');
  await expect(page.locator('.orderflow-panel')).toContainText(/Risk/i);
  await selectFlow(page, '#sideTabLiqBtn');
  await expect(page.locator('#liveLiqList')).toContainText('400.0K');
  await page.locator('#liqVenueGrp').getByRole('button', { name: 'OKX', exact: true }).click();
  await expect(page.locator('#liveLiqList')).toContainText('No matching liquidations');
  await page.locator('#liqVenueGrp').getByRole('button', { name: 'BN', exact: true }).click();
  await expect(page.locator('#liveLiqList')).toContainText('400.0K');
  await page.locator('#liqThreshSel').selectOption('500000');
  await expect(page.locator('#liveLiqList')).toContainText('No matching liquidations');
  await page.locator('#sideTabTradeBtn').click();
  await expect(page.getByRole('region', { name: 'Scrollable Wait and Confirmed 30m Z>2 setups' })).toBeVisible();
  await page.locator('.signal-filter-details > summary').click();
  const sound = page.getByRole('switch', { name: 'Trade signal sound' });
  const old = await sound.getAttribute('aria-checked');
  await sound.click();
  await expect(sound).toHaveAttribute('aria-checked', old === 'true' ? 'false' : 'true');
  await page.getByRole('button', { name: 'Setup rules' }).click();
  await expect(page.locator('.trade-signals-panel')).toContainText(/JSON NARRATIVE ONLY|4H E233 L\+S|MARKOV\+4H BIDIR/);
});

test('each analytics drawer opens, including explicit quant-unavailable state', async ({ page }) => {
  await page.route('**/api/liq/quant?**', route => route.fulfill({status: 502, contentType: 'application/json', body: JSON.stringify({ok:false, error:'TEST: quant upstream offline'})}));
  await openChart(page);
  const nav = page.getByRole('navigation', { name: 'Analytics panels' });
  for (const [name, inMore] of [['Signals', false], ['Walls', false], ['Conf & GEX', false], ['Icebergs', true], ['Quant', false], ['ML Engine', true], ['Strategy Lab', true]]) {
    const button = nav.getByRole('button', { name, exact: true });
    if (inMore) await nav.locator('.analytics-more > summary').click();
    await button.click();
    await expect(page.getByRole('region', { name: 'Analytics workspace' })).toBeVisible();
    if (inMore) await nav.locator('.analytics-more > summary').click();
    await expect(button).toHaveAttribute('aria-expanded', 'true');
    await button.click();
    await expect(page.getByRole('region', { name: 'Analytics workspace' })).toHaveCount(0);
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
  await expect.poll(async () => (await page.locator('.api-health-banner').allTextContents()).join('')).not.toContain('/api/liq/chart:');
});

test('an interrupted Z2 sync retries and the API health button can replay it', async ({ page }) => {
  await page.route('**/api/liq/narrative-config', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ ok: true, mode: 'LEGACY_EMA', assets: {} }),
    });
  });
  await page.addInitScript((storageKey) => {
    if (location.hostname !== '127.0.0.1') return;
    const barAt = Math.floor(Date.now() / 1800_000) * 1800 - 3600;
    localStorage.setItem(storageKey, JSON.stringify([{
      id: 'test-z2-retry', sym: 'BTC', side: 'long', setupTag: 'Z2', source: 'synth_of',
      spikeAt: barAt - 1800, spikeLow: 39900, spikeHigh: 40100, confirmBarAt: barAt,
      confirmedAt: barAt + 1800, confirmClose: 40100, sl: 39900, tp2r: 40600,
      atr: 100, tradeStatus: 'RUNNING', zScore: 2.8, liquidationUsd: 100000,
    }]));
  }, TRADE_LOG_STORAGE_KEY);
  let recovered = false;
  const calls = [];
  await page.route('**/api/liq/z2-sync', async route => {
    calls.push(route.request().postDataJSON());
    if (!recovered) {
      await route.abort('failed');
      return;
    }
    await route.fulfill({ json: { ok: true, z2_trades: [] } });
  });
  await page.goto('/');
  const banner = page.locator('.api-health-banner');
  await expect(banner).toContainText('/api/liq/z2-sync');
  await expect.poll(() => calls.length).toBeGreaterThanOrEqual(2);
  const beforeRetry = calls.length;
  recovered = true;
  await banner.locator('summary').click();
  await banner.getByRole('button', { name: 'Retry data APIs' }).click();
  await expect.poll(() => calls.length, { timeout: 4_000 }).toBeGreaterThan(beforeRetry);
  expect(calls.at(-1).signals.some(signal => signal.id === 'test-z2-retry')).toBe(true);
  await expect.poll(async () => (await banner.allTextContents()).join('')).not.toContain('/api/liq/z2-sync');
});

test('mobile chart, settings, order-flow navigation and error diagnostics fit viewport', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.route('**/api/liq/quant?**', route => route.fulfill({ status: 502, contentType: 'application/json', body: JSON.stringify({ ok: false, error: 'TEST: mobile diagnostics banner' }) }));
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
  await selectFlow(page, '#sideTabIceBtn');
  await expect(page.locator('#liveIceList')).toContainText('BUY ICE');
  await page.locator('#liveIceList').getByText('BUY ICE', { exact: true }).click();
  await expect(page.getByRole('button', { name: 'Clear Pin', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Clear Pin', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Clear Pin', exact: true })).toHaveCount(0);
  await selectFlow(page, '#sideTabDomBtn');
  await expect(page.locator('#liveDomSection')).toContainText('MID $40005.0');
  await page.locator('#liveDomSection').getByText('40010.0', { exact: true }).click();
  await expect(page.getByRole('button', { name: 'Clear Pin', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Clear Pin', exact: true }).click();
  await page.locator('#deepTradesModeBtn').click();
  await expect(page.locator('#liveDomSection')).toContainText('800.0K');
  await selectFlow(page, '#sideTabWhalesBtn');
  await page.getByRole('button', {name: 'HL Ord', exact: true}).click();
  await expect(page.locator('#liveWhalesList')).toContainText('TEST Whale');
  await page.locator('#liveWhalesList').getByText('TEST Whale', { exact: true }).click();
  await expect(page.getByRole('button', { name: 'Clear Pin', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Clear Pin', exact: true }).click();
});


test('positive quant production equations reach the drawer; recompute preserves zero risk for unknown equity', async ({page, request}) => {
  const response = await request.get('/api/liq/quant?sym=BTC&tf=15m&window=7d');
  expect(response.ok()).toBe(true);
  const quant = await response.json();
  expect(quant.sizing.equityUsd).toBe(0);
  expect(quant.sizing.recommendedRiskUsd).toBe(0);
  await openChart(page);
  await page.getByRole('navigation', {name:'Analytics panels'}).getByRole('button', {name:/^Quant/}).click();
  const drawer = page.getByRole('region', {name:'Analytics workspace'});
  await expect(drawer).toContainText(quant.regime.label);
  await expect(drawer).toContainText('Garman-Klass');
  await expect(drawer).toContainText('$0.00');
  const recompute = page.waitForResponse(r => r.url().includes('/api/liq/quant?') && r.ok());
  await drawer.getByRole('button', {name:'Recompute'}).click();
  expect((await (await recompute).json()).sizing.recommendedRiskUsd).toBe(0);
  await expect(drawer).not.toContainText('REGIME UNAVAILABLE');
});

test('local risk sizing handles long/short, wrong-side stops, invalid equity and persistence without claiming live authorization', async ({page}) => {
  await openChart(page);
  await selectFlow(page, '#sideTabRiskBtn');
  const risk = page.getByRole('region', {name:'Risk & portfolio layer'});
  await expect(risk).toContainText('NOT LIVE ACCOUNT');
  await risk.getByLabel('Sizing direction').selectOption('long');
  await risk.getByLabel('Entry', {exact:true}).fill('100');
  await risk.getByLabel('Stop', {exact:true}).fill('99');
  await risk.getByLabel('Target', {exact:true}).fill('110');
  await risk.getByLabel('Win prob', {exact:true}).fill('0.7');
  await expect(risk).toContainText('LOCAL CHECK PASSED');
  await risk.getByLabel('Stop', {exact:true}).fill('101');
  await expect(risk).toContainText('REJECTED');
  await risk.getByLabel('Sizing direction').selectOption('short');
  await risk.getByLabel('Target', {exact:true}).fill('90');
  await expect(risk).toContainText('LOCAL CHECK PASSED');
  await risk.getByLabel('Equity', {exact:true}).fill('0');
  await expect(risk).toContainText('REJECTED');
  await expect(risk).toContainText('LOCAL GUARD HALTED');
  await risk.getByLabel('Equity', {exact:true}).fill('10');
  await risk.getByLabel('Equity risk %', {exact:true}).fill('100');
  await risk.getByLabel('$ risk / trade', {exact:true}).fill('1000');
  await expect(risk).toContainText('$0.10 (1.00%)');
  await page.reload();
  await selectFlow(page, '#sideTabRiskBtn');
  await expect(page.getByRole('region', {name:'Risk & portfolio layer'}).getByLabel('Equity', {exact:true})).toHaveValue('10');
});

test('flow failures and partial source coverage remain visible rather than saying no activity; healthy retry clears status', async ({page}) => {
  await page.route('**/api/liq/icebergs?**', route => route.fulfill({status:502, contentType:'application/json', body:JSON.stringify({ok:false, available:false, error:'TEST: all iceberg sources offline', sourceHealth:{}})}));
  await openChart(page);
  await selectFlow(page, '#sideTabIceBtn');
  await expect(page.locator('.flow-api-warning')).toContainText('all iceberg sources offline');
  await expect(page.locator('#liveIceList')).toContainText('Iceberg scan unavailable');
  await page.unroute('**/api/liq/icebergs?**');
  await page.route('**/api/liq/icebergs?**', async route => {
    const response = await route.fetch(); const payload = await response.json();
    await route.fulfill({json:{...payload, degraded:true, reason:'Partial upstream coverage (1/4 requested sources responding)'}});
  });
  await page.locator('#iceThreshSel').selectOption('10000');
  await expect(page.locator('.flow-api-warning')).toContainText('Partial upstream coverage');
  await expect(page.locator('#liveIceList')).toContainText('RELOAD');
  await page.unroute('**/api/liq/icebergs?**');
  await page.locator('#iceThreshSel').selectOption('25000');
  await expect(page.locator('.flow-api-warning')).toHaveCount(0);
});

test('wall table filters, sorting, CSV export and confluence/tier controls act on populated chart levels', async ({page}, testInfo) => {
  await openChart(page);
  const nav = page.getByRole('navigation', {name:'Analytics panels'});
  await nav.getByRole('button', {name:/^Walls/}).click();
  const drawer = page.getByRole('region', {name:'Analytics workspace'});
  const table = drawer.locator('table:visible');
  await expect(table.locator('tbody tr')).not.toContainText(['No matching records.']);
  const originalCount = await table.locator('tbody tr').count();
  expect(originalCount).toBeGreaterThan(1);
  await drawer.getByPlaceholder('Price or reaction...').fill('TEST-NO-SUCH-PRICE');
  await expect(table).toContainText('No matching records.');
  await drawer.getByPlaceholder('Price or reaction...').fill('');
  await expect(table.locator('tbody tr')).toHaveCount(originalCount);
  await table.getByRole('columnheader', {name:'Price', exact:true}).click();
  const prices = await table.locator('tbody tr td:nth-child(3)').allTextContents();
  const numeric = prices.map(p => Number(p.replace(/[$,]/g,'')));
  expect(numeric.every(Number.isFinite)).toBe(true);
  // TanStack's numeric column defaults to descending on the first click.
  expect(numeric).toEqual([...numeric].sort((a,b)=>b-a));
  await table.getByRole('columnheader', {name:'Price', exact:true}).click();
  await expect.poll(async () => (await table.locator('tbody tr td:nth-child(3)').allTextContents()).map(p => Number(p.replace(/[$,]/g,''))))
    .toEqual([...numeric].sort((a,b)=>a-b));
  const download = page.waitForEvent('download');
  await drawer.getByRole('button', {name:'CSV', exact:true}).click();
  const csv = await download;
  expect(csv.suggestedFilename()).toBe('BTC_liq_walls.csv');
  await csv.saveAs(testInfo.outputPath('walls.csv'));
  const {readFile} = await import('node:fs/promises');
  const contents = await readFile(testInfo.outputPath('walls.csv'),'utf8');
  expect(contents.split('\n').length).toBe(originalCount+1);
  expect(contents).toContain('side,tier,price,peak_usd');
  await table.locator('tbody tr').first().click();
  await expect(page.getByRole('button', {name:'Clear Pin',exact:true})).toBeVisible();
  await page.getByRole('button', {name:'Clear Pin',exact:true}).click();
  await nav.getByRole('button', {name:'Conf & GEX',exact:true}).click();
  const conf = page.locator('#confPanel');
  await expect(conf).toContainText('Multi-TF Confluence Zones');
  await conf.locator('button').filter({hasText:/LONG|SHORT/}).first().click();
  await expect(page.getByRole('button', {name:'Clear Pin',exact:true})).toBeVisible();
  await conf.getByRole('button', {name:'Clear Pins',exact:true}).click();
  await expect(page.getByRole('button', {name:'Clear Pin',exact:true})).toHaveCount(0);
  const tierToggle = conf.getByRole('button', {name:'1H Tiers',exact:true});
  await tierToggle.click();
  await expect(tierToggle).toHaveAttribute('aria-pressed','true');
  await expect(page.getByRole('button', {name:'Clear Pin',exact:true})).toBeVisible();
  // Tier controls highlight companion-timeframe levels; they do not change the chart timeframe.
  await expect(page.locator('#tfGrp').getByRole('button',{name:'15m',exact:true})).toHaveAttribute('aria-pressed','true');
  await tierToggle.click();
  await expect(tierToggle).toHaveAttribute('aria-pressed','false');
  await expect(page.getByRole('button', {name:'Clear Pin',exact:true})).toHaveCount(0);
});


test('institutional panel shows evidence, partial BTC transfers and contract distinction without trade claims', async ({page}) => {
  await openChart(page);
  await selectFlow(page, '#sideTabInstitutionsBtn');
  const panel = page.getByRole('region', {name:'Institutional evidence and flows'});
  await expect(panel).toContainText('Transfers ≠ buys / sells');
  await expect(panel.getByTestId('institutional-attribution')).toHaveText('third party attributed');
  await expect(panel.getByTestId('institutional-snapshot')).toContainText('Confirmed address balance: 1.00000000 BTC');
  await expect(panel).toContainText('DETERMINISTIC BROWSER TEST FIXTURE');
  await expect(panel).toContainText('Buy / sell: unknown');
  await expect(panel).toContainText('11 confirmations');
  await expect(panel.getByRole('link', {name:/Arkham — original/})).toHaveAttribute('href', /arkm.com\/explorer\/address\/bc1q3s2/);
  await panel.getByLabel('Institutional address').selectOption('binance-btc-cold');
  await expect(panel.getByTestId('institutional-snapshot')).toContainText('Confirmed address balance: 2.00000000 BTC');
  await expect(panel.getByTestId('institutional-attribution')).toHaveText('issuer disclosed historical');
  await panel.getByLabel('Institutional address').selectOption('bitfinex-btc-cold');
  await expect(panel.getByRole('link', {name:/bitfinexcom\/pub — original/})).toHaveAttribute('href', /github.com\/bitfinexcom\/pub\/blob\/83d06/);
  await expect(panel.getByTestId('institutional-snapshot')).toContainText('2.00000000 BTC');
  let chainCalls = 0;
  page.on('request', r => { if (r.url().includes('/api/liq/institutional-flows')) chainCalls++; });
  await panel.getByLabel('Institutional address').selectOption('blackrock-buidl-ethereum');
  await expect(panel).toContainText('Reference only — token contract, not a treasury wallet');
  await expect(panel.getByTestId('institutional-snapshot')).toHaveCount(0);
  expect(chainCalls).toBe(0);
  await panel.getByText('Research gaps / excluded entities', {exact:true}).click();
  await expect(panel).toContainText('Tesla / SpaceX');
  await expect(panel).toContainText('public list');
});

test('institutional API outage never displays zero balance or previous selected wallet; refresh recovers', async ({page}) => {
  await openChart(page);
  await selectFlow(page, '#sideTabInstitutionsBtn');
  const panel = page.getByRole('region', {name:'Institutional evidence and flows'});
  await expect(panel.getByTestId('institutional-snapshot')).toBeVisible();
  await page.route('**/api/liq/institutional-flows?**', route => route.fulfill({status:502, contentType:'application/json', body:JSON.stringify({ok:false, available:false, error:'TEST chain provider offline', confirmedBalanceSats:null, events:null})}));
  await panel.getByLabel('Institutional address').selectOption('binance-btc-cold');
  await expect(panel.getByTestId('institutional-chain-status')).toContainText('TEST chain provider offline');
  await expect(panel.getByTestId('institutional-snapshot')).toHaveCount(0);
  await expect(panel).toContainText('Balance: unavailable · transfers: unavailable');
  await expect(panel).not.toContainText('1.00000000 BTC');
  await page.unroute('**/api/liq/institutional-flows?**');
  await panel.getByRole('button', {name:'Refresh', exact:true}).click();
  await expect(panel.getByTestId('institutional-snapshot')).toContainText('2.00000000 BTC');
  await expect(panel.getByTestId('institutional-chain-status')).not.toContainText('unavailable');
});
