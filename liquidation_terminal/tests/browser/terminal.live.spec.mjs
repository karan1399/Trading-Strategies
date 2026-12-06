import { test, expect } from '@playwright/test';

// Read-only, non-fixture gate for the actual server. It never toggles execution,
// opens a wallet, or submits an order. This is necessary, not sufficient, for
// full operator-host acceptance; it cannot verify MT5 executions or audible output.
const query = 'sym=BTC&tf=15m&window=7d&model=1&mode=coin';
async function realData(request, path) {
  const response = await request.get(path, { timeout: 45_000 });
  const body = await response.text();
  expect(response.ok(), `${path}: HTTP ${response.status()} ${body.slice(0, 500)}`).toBe(true);
  expect(response.headers()['content-type']).toContain('application/json');
  const payload = JSON.parse(body);
  expect(payload.ok, body.slice(0, 500)).toBe(true);
  expect(payload.stale, 'cached upstream failures are not live acceptance').not.toBe(true);
  expect(payload.degraded, payload.reason || 'incomplete upstream coverage').not.toBe(true);
  expect(payload.available, payload.reason || 'unavailable source').not.toBe(false);
  expect(JSON.stringify(payload.sources || {})).not.toMatch(/TEST FIXTURE|DETERMINISTIC/i);
  return payload;
}

test('live chart and footprint render from real 3057 data on desktop and mobile', async ({ page, request }) => {
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.goto('/');
  const chart = await realData(request, `/api/liq/chart?${query}`);
  expect(chart.candles.length).toBeGreaterThan(20);
  expect(chart.lastPrice).toBeGreaterThan(0);
  const newest = chart.candles.at(-1).time;
  expect(newest).toBeGreaterThan(Date.now()/1000 - 30*60);
  await expect(page.locator('.chart-readout')).toContainText('Close');
  await expect(page.locator('.chart-empty')).toHaveCount(0);
  await expect.poll(() => page.locator('.chart-viewport canvas').evaluateAll(canvases => {
    let colored = 0;
    for (const canvas of canvases) {
      const ctx = canvas.getContext('2d');
      if (!ctx) continue;
      const pixels = ctx.getImageData(0,0,canvas.width,canvas.height).data;
      for (let i=0;i<pixels.length;i+=4) if (pixels[i+1]>130 && pixels[i]<70 && pixels[i+2]>80) colored++;
    }
    return colored;
  })).toBeGreaterThan(100);
  await page.getByRole('button', {name:'Footprint', exact:true}).click();
  const fp = await realData(request, `/api/liq/fp?${query}`);
  expect(Object.keys(fp.bars).length).toBeGreaterThan(0);
  await expect(page.locator('.footprint-ladder')).toContainText('POC');
  await page.setViewportSize({width:390,height:844});
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(errors).toEqual([]);
});

for (const tf of ['5m','15m','30m','1h','2h','4h','1d']) {
  test(`live chart timeframe ${tf} has correctly identified candle data`, async ({request}) => {
    const data = await realData(request, `/api/liq/chart?${query.replace('tf=15m',`tf=${tf}`)}`);
    expect(data.tf).toBe(tf);
    expect(data.candles.length).toBeGreaterThan(20);
    expect(data.sym).toBe('BTC');
  });
}

for (const endpoint of ['live','signals','confluence','tape','icebergs','dom','deep-trades','gex','sweep-timing','quant','whales','sweep-radar','bos-radar']) {
  test(`live ${endpoint} has usable upstream inputs, not an empty-success fallback`, async ({request}) => {
    const data = await realData(request, `/api/liq/${endpoint}?${query}&syms=BTC`);
    if (['tape','icebergs','dom','deep-trades','whales','sweep-radar','bos-radar'].includes(endpoint)) {
      expect(data.available).toBe(true);
      expect(Object.keys(data.sourceHealth).length).toBeGreaterThan(0);
    }
    if (endpoint === 'live') expect(data.lastPrice).toBeGreaterThan(0);
    if (endpoint === 'dom') {
      expect(data.bids.length).toBeGreaterThan(0);
      expect(data.asks.length).toBeGreaterThan(0);
      expect(data.bestBid).toBeLessThan(data.bestAsk);
    }
    if (endpoint === 'quant') {
      expect(data.spotPrice).toBeGreaterThan(0);
      expect(data.sizing.recommendedRiskUsd).toBeLessThanOrEqual(data.sizing.equityUsd*.01);
    }
  });
}

test('verification instance has execution controls disabled', async ({request}) => {
  const data = await realData(request, '/api/liq/live-engine');
  expect(String(data.mode || '')).not.toMatch(/TEST FIXTURE/i);
  expect(data.execution_control_available).toBe(false);
  expect(data.execution_enabled).not.toBe(true);
});


test('actual institutional registry separates third-party IBIT attribution from official BUIDL contract', async ({request}) => {
  const registry = await realData(request, '/api/liq/institutions');
  expect(registry.entries).toHaveLength(4);
  expect(registry.entries.find(e => e.id === 'blackrock-ibit-btc').attribution).toBe('third-party-attributed');
  expect(registry.entries.find(e => e.id === 'blackrock-buidl-ethereum').monitor).toBe(false);
});

for (const id of ['blackrock-ibit-btc', 'binance-btc-cold', 'bitfinex-btc-cold']) {
  test(`actual chain monitor ${id} returns fresh independently fetched Bitcoin data`, async ({request}) => {
    const data = await realData(request, `/api/liq/institutional-flows?id=${id}`);
    expect(data.available).toBe(true);
    expect(data.provider).toBe('mempool.space / Esplora');
    expect(data.id).toBe(id);
    expect(data.observedAt).toBeGreaterThan(Date.now() / 1000 - 120);
    expect(Number.isSafeInteger(data.confirmedBalanceSats)).toBe(true);
    expect(data.historyComplete).toBe(false);
    expect(data.tradeInference).toBe('unknown');
    expect(Array.isArray(data.events)).toBe(true);
  });
}

test('actual institutional panel renders evidence and either dated chain data or an explicit unavailable state', async ({page}) => {
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.goto('/');
  await page.locator('#sideTabInstitutionsBtn').click();
  const panel = page.getByRole('region', {name:'Institutional evidence and flows'});
  await expect(panel.getByTestId('institutional-attribution')).toContainText('third party attributed');
  await expect(panel).toContainText('Transfers ≠ buys / sells');
  await expect(panel.getByTestId('institutional-chain-status')).not.toContainText('Fetching', {timeout:30_000});
  const state = await panel.getByTestId('institutional-chain-status').innerText();
  if (state.includes('unavailable')) {
    await expect(panel).toContainText('Balance: unavailable · transfers: unavailable');
    await expect(panel.getByTestId('institutional-snapshot')).toHaveCount(0);
  } else {
    await expect(panel.getByTestId('institutional-snapshot')).toContainText('Observed');
  }
  await page.setViewportSize({width:390,height:844});
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(errors).toEqual([]);
});
