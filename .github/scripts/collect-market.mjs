// Market data collector — runs on a GitHub Actions runner (full internet).
// Logs into Coinglass Legend + Hyperdash, intercepts the REAL network JSON
// payloads (liquidation heatmaps, footprint, orderflow, prices, wallet/on-chain
// data), navigates multiple views/assets, and saves everything for analysis.
// No fabrication: only captured data is written.
import { chromium } from "playwright";
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";

const HD_URL = process.env.HD_URL || "";
const CC_EMAIL = process.env.CC_EMAIL || "";
const CC_PASS = process.env.CC_PASS || "";

const OUT = path.join(process.cwd(), ".github", "scripts", "login-results", "market");
fs.mkdirSync(path.join(OUT, "coinglass"), { recursive: true });
fs.mkdirSync(path.join(OUT, "hyperdash"), { recursive: true });

const manifest = { coinglass: { captured: [], views: [] }, hyperdash: { captured: [], views: [] }, ts: new Date().toISOString() };

// ---- network interceptor: save unique JSON payloads ----
function makeInterceptor(bucket, manifestBucket) {
  const seen = new Set();
  return (page, label) => {
    page.on("response", async (response) => {
      try {
        const ct = (response.headers()["content-type"] || "").toLowerCase();
        const url = response.url();
        if (!ct.includes("json")) return;
        if (!/coinglass|hyperdash|legend|api/.test(url)) return;
        const body = await response.text();
        if (!body || body.length < 20) return;
        const hash = crypto.createHash("sha1").update(url + "|" + body.slice(0, 5000)).digest("hex").slice(0, 12);
        if (seen.has(hash)) return;
        seen.add(hash);
        const safe = label + "-" + hash;
        fs.writeFileSync(path.join(OUT, bucket, safe + ".json"), body);
        manifestBucket.captured.push({ label, url: url.slice(0, 160), file: safe + ".json", bytes: body.length });
      } catch {}
    });
  };
}

async function shot(page, name) {
  try { await page.screenshot({ path: path.join(OUT, name + ".png"), fullPage: false }); } catch {}
}

async function main() {
  const browser = await chromium.launch({ headless: true });

  // ================= COINGLASS LEGEND =================
  try {
    const intercept = makeInterceptor("coinglass", manifest.coinglass);
    const ctx = await browser.newContext({ ignoreHTTPSErrors: true, viewport: { width: 1600, height: 1000 } });
    const page = await ctx.newPage();
    intercept(page, "cc");

    // login
    await page.goto("https://www.coinglass.com/login?act=legend", { waitUntil: "domcontentloaded", timeout: 60000 });
    await page.waitForTimeout(4000);
    const emailLoc = page.locator('input[type="email"], input[name*="email" i], input[id*="email" i]').first();
    const passLoc = page.locator('input[type="password"], input[name*="password" i]').first();
    if (await emailLoc.count()) {
      await emailLoc.fill(CC_EMAIL);
      await passLoc.fill(CC_PASS);
      const submit = page.locator('button[type="submit"], button:has-text("Log in"), button:has-text("Login"), button:has-text("登录")').first();
      if (await submit.count().catch(() => 0)) await submit.click().catch(() => {});
      else await passLoc.press("Enter");
    }
    await page.waitForTimeout(8000);

    // legend app + multi-view navigation to trigger data fetches
    const views = [
      ["legend-root", "https://legend.coinglass.com/"],
      ["legend-chart", "https://legend.coinglass.com/chart"],
      ["legend-liquidation", "https://legend.coinglass.com/liquidation"],
      ["legend-footprint", "https://legend.coinglass.com/footprint"],
      ["legend-orderflow", "https://legend.coinglass.com/orderflow"],
    ];
    for (const [name, url] of views) {
      try {
        await page.goto(url, { waitUntil: "domcontentloaded", timeout: 40000 });
        await page.waitForTimeout(4500);
        manifest.coinglass.views.push({ name, url, ok: true, title: await page.title().catch(() => null) });
        await shot(page, "cc-" + name);
        // try clicking nav items to expand data
        for (const txt of ["Liquidation", "Footprint", "Order Flow", "Orderflow", "Heatmap", "Markets", "Assets"]) {
          const el = page.locator(`text=${txt}`).first();
          if (await el.count().catch(() => 0)) { try { await el.click({ timeout: 1500 }); await page.waitForTimeout(2500); } catch {} }
        }
        await shot(page, "cc-" + name + "-after");
      } catch (e) {
        manifest.coinglass.views.push({ name, url, ok: false, error: e.message.slice(0, 120) });
      }
    }
    await ctx.close();
  } catch (e) {
    manifest.coinglass.error = e.message;
  }

  // ================= HYPERDASH (wallets / on-chain) =================
  try {
    const intercept = makeInterceptor("hyperdash", manifest.hyperdash);
    const ctx = await browser.newContext({ ignoreHTTPSErrors: true, viewport: { width: 1600, height: 1000 } });
    const page = await ctx.newPage();
    intercept(page, "hd");
    await page.goto(HD_URL, { waitUntil: "domcontentloaded", timeout: 45000 });
    await page.waitForTimeout(6000);
    manifest.hyperdash.views.push({ name: "hyperdash-terminal", url: page.url(), ok: true, title: await page.title().catch(() => null) });
    await shot(page, "hd-terminal");
    // try to surface wallet / on-chain / whale views
    for (const txt of ["Wallet", "Wallets", "On-chain", "On Chain", "Whale", "Tracker", "Address", "Flow", "Swaps"]) {
      const el = page.locator(`text=${txt}`).first();
      if (await el.count().catch(() => 0)) { try { await el.click({ timeout: 1500 }); await page.waitForTimeout(3000); await shot(page, "hd-" + txt.replace(/\s/g, "-")); } catch {} }
    }
    await ctx.close();
  } catch (e) {
    manifest.hyperdash.error = e.message;
  }

  await browser.close();
  fs.writeFileSync(path.join(OUT, "manifest.json"), JSON.stringify(manifest, null, 2));
  console.log(JSON.stringify({
    coinglass: { views: manifest.coinglass.views.length, captured: manifest.coinglass.captured.length, error: manifest.coinglass.error },
    hyperdash: { views: manifest.hyperdash.views.length, captured: manifest.hyperdash.captured.length, error: manifest.hyperdash.error },
  }, null, 2));
}

main().catch((e) => { console.error("FATAL:", e.message); process.exit(1); });
