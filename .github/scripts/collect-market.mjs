// .github/scripts/collect-market.mjs
// Captures REAL market data from Coinglass Legend + Hyperdash by intercepting
// every network response the app makes while we navigate its views. Saves raw
// payloads, a full endpoint log, and screenshots. Designed to always produce
// output (manifest + log) even if some views fail.

import { chromium } from 'playwright';
import fs from 'fs';
import path from 'path';

const OUT = path.resolve('.github/scripts/login-results/market');
const LOG = path.join(OUT, 'collect-log.json');

const slug = (s) => String(s).replace(/[^a-z0-9]+/gi, '_').replace(/^_+|_+$/g, '').slice(0, 60);
const safeName = (s) => (s || 'unknown').replace(/[^a-zA-Z0-9._-]+/g, '_').slice(0, 70);

const log = [];
const captured = {}; // name -> {source, url, status, contentType, bytes, file, text?}
let idx = 0;

async function record(source, url, res) {
  const ct = (res.headers()['content-type'] || '').toLowerCase();
  const isData = ct.includes('json') || ct.includes('text') || ct.includes('xml') || ct.includes('javascript');
  const skip = !isData || url.endsWith('.js') || url.endsWith('.css') || url.includes('.map');
  const entry = { source, url, status: res.status(), contentType: ct };
  log.push(entry);
  if (skip) return;
  // Capture JSON/text data responses
  try {
    let text;
    try { text = await res.text(); } catch { return; }
    if (!text || text.length < 20 || text.length > 400000) return;
    // Heuristic: only save if it looks like structured data
    const looksData = text.trim().startsWith('{') || text.trim().startsWith('[') ||
      /"(data|symbol|price|liquidation|position|order|wallet|address|volume)"\s*:/i.test(text);
    if (!looksData) return;
    const name = `${source}_${idx++}_${slug(url)}`;
    const file = path.join(OUT, source, `${name}.json`);
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, text);
    captured[name] = { source, url, status: res.status(), contentType: ct, bytes: text.length, file };
  } catch {}
}

async function nav(page, url, source, name) {
  console.log(`[${source}] -> ${url}`);
  try {
    await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 });
    await page.waitForTimeout(6000); // let data load
    // screenshot
    try {
      const f = path.join(OUT, source, `${safeName(name)}.png`);
      fs.mkdirSync(path.dirname(f), { recursive: true });
      await page.screenshot({ path: f, fullPage: false });
      log.push({ source, event: 'screenshot', name, file: f });
    } catch {}
  } catch (e) {
    log.push({ source, event: 'nav-error', url, error: String(e).slice(0, 200) });
  }
}

async function clickLabels(page, source, labels) {
  for (const label of labels) {
    try {
      const el = page.locator(`text=${label}`).first();
      if (await el.count() > 0) {
        await el.click({ timeout: 5000 }).catch(() => {});
        await page.waitForTimeout(4000);
        log.push({ source, event: 'click', label });
      }
    } catch {}
  }
}

async function saveAll() {
  fs.mkdirSync(OUT, { recursive: true });
  const manifest = {
    generatedAt: new Date().toISOString(),
    counts: Object.keys(captured).length,
    captured,
  };
  fs.writeFileSync(path.join(OUT, 'manifest.json'), JSON.stringify(manifest, null, 2));
  fs.writeFileSync(LOG, JSON.stringify({ log, counts: Object.keys(captured).length, at: new Date().toISOString() }, null, 2));
  console.log(`\n=== CAPTURED ${Object.keys(captured).length} payloads ===`);
  for (const [k, v] of Object.entries(captured)) console.log(`  ${k} [${v.status}] ${v.bytes}b  ${v.url.slice(0, 90)}`);
}

async function main() {
  fs.rmSync(OUT, { recursive: true, force: true });
  let browser;
  try {
    browser = await chromium.launch({
      args: ['--no-sandbox', '--disable-setuid-sandbox', '--ignore-certificate-errors'],
    });
  } catch (e) {
    log.push({ event: 'launch-error', error: String(e).slice(0, 500) });
    await saveAll();
    console.error('LAUNCH FAILED:', String(e));
    process.exit(0); // always let commit step run
  }
  try {
  // ---------- Coinglass Legend ----------

  // ---------- Coinglass Legend ----------
  let ccOk = false;
  {
    const ctx = await browser.newContext({
      userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36',
      viewport: { width: 1440, height: 900 },
    });
    const page = ctx.newPage();
    page.on('response', (r) => record('coinglass', r.url(), r));

    console.log('[coinglass] logging in...');
    try {
      await page.goto('https://www.coinglass.com/login?act=legend', { waitUntil: 'domcontentloaded', timeout: 40000 });
      await page.waitForTimeout(3000);
      await page.fill('input[type=email], input[name=email], input[placeholder*="mail" i]', process.env.CC_EMAIL, { timeout: 15000 });
      await page.fill('input[type=password]', process.env.CC_PASS, { timeout: 15000 });
      await Promise.all([
        page.waitForLoadState('domcontentloaded', { timeout: 25000 }).catch(() => {}),
        page.click('button[type=submit], button:has-text("Log in"), button:has-text("Login"), button:has-text("Sign in")').catch(() => {}),
      ]);
      await page.waitForTimeout(6000);
      // Login may redirect to legend; if not, navigate there
      await page.goto('https://legend.coinglass.com/', { waitUntil: 'domcontentloaded', timeout: 40000 }).catch(() => {});
      await page.waitForTimeout(6000);
      ccOk = page.url().includes('coinglass');
      console.log(`[coinglass] logged in: ${ccOk}, url=${page.url()}`);
      log.push({ source: 'coinglass', event: 'login', ok: ccOk, url: page.url() });

      // ---- Navigate Legend views ----
      const views = [
        ['/chart', 'chart-home'],
        ['/', 'legend-root'],
        ['/liquidation', 'liquidation'],
        ['/footprint', 'footprint'],
        ['/orderflow', 'orderflow'],
      ];
      for (const [u, n] of views) {
        await nav(page, `https://legend.coinglass.com${u}`, 'coinglass', n);
      }
      // Try to trigger symbol/period switches
      await clickLabels(page, 'coinglass', ['BTC', 'ETH', 'SOL', '1H', '4H', '1D', 'Liquidation', 'Heatmap', 'Order', 'Footprint']);
      // Re-navigate liquidation to catch fresh payloads
      await nav(page, 'https://legend.coinglass.com/liquidation', 'coinglass', 'liquidation-2');
      await nav(page, 'https://legend.coinglass.com/footprint', 'coinglass', 'footprint-2');

      await page.screenshot({ path: path.join(OUT, 'coinglass', 'final.png') }).catch(() => {});
    } catch (e) {
      log.push({ source: 'coinglass', event: 'error', error: String(e).slice(0, 300) });
      console.log('[coinglass] error:', String(e).slice(0, 200));
    }
    await ctx.close();
  }

  // ---------- Hyperdash ----------
  let hdOk = false;
  {
    const ctx = await browser.newContext({
      userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36',
      viewport: { width: 1440, height: 900 },
    });
    const page = ctx.newPage();
    page.on('response', (r) => record('hyperdash', r.url(), r));

    console.log('[hyperdash] opening magic link...');
    try {
      await page.goto(process.env.HD_URL || '', { waitUntil: 'domcontentloaded', timeout: 40000 });
      await page.waitForTimeout(8000);
      hdOk = page.url().includes('hyperdash');
      console.log(`[hyperdash] logged in: ${hdOk}, url=${page.url()}`);
      log.push({ source: 'hyperdash', event: 'login', ok: hdOk, url: page.url() });

      const views = [
        ['https://hyperdash.com/?view=terminal', 'terminal'],
        ['https://hyperdash.com/', 'home'],
      ];
      for (const [u, n] of views) await nav(page, u, 'hyperdash', n);
      await clickLabels(page, 'hyperdash', ['Wallets', 'On-chain', 'Whale', 'Flow', 'Terminal', 'Portfolio', 'Address']);
      await page.screenshot({ path: path.join(OUT, 'hyperdash', 'final.png') }).catch(() => {});
    } catch (e) {
      log.push({ source: 'hyperdash', event: 'error', error: String(e).slice(0, 300) });
      console.log('[hyperdash] error:', String(e).slice(0, 200));
    }
    await ctx.close();
  }

  await browser.close();

  // Always save what we have
  try { await saveAll(); } catch (e) { log.push({ event: 'save-error', error: String(e).slice(0, 500) }); }
  console.log(`\nDONE. coinglass=${ccOk} hyperdash=${hdOk} captured=${Object.keys(captured).length}`);
  // Exit 0 even if nothing captured — we still want results committed
  process.exit(0);
  } catch (e) {
    const msg = String(e && e.stack ? e.stack : e).slice(0, 1000);
    log.push({ event: 'fatal-error', error: msg });
    try { fs.writeFileSync(path.join(OUT, 'collect-error.txt'), msg); } catch {}
    console.error('COLLECTOR FATAL:', msg);
    try { await saveAll(); } catch {}
    process.exit(0); // never fail the step — let commit run so we can see the log
  }
}

main().catch((e) => {
  const msg = String(e).slice(0, 1000);
  console.error('FATAL', msg);
  try { fs.mkdirSync(OUT, { recursive: true }); fs.writeFileSync(path.join(OUT, 'collect-error.txt'), msg); } catch {}
  process.exit(0);
});
