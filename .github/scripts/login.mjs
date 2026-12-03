// Browser login scenario run on a GitHub Actions runner (full internet access).
// Reads credentials from env, performs both logins with real Chromium via
// Playwright, and writes a results JSON for the workflow to commit back.
import { chromium } from "playwright";
import fs from "node:fs";
import path from "node:path";

const HD_URL = process.env.HD_URL || "";
const CC_EMAIL = process.env.CC_EMAIL || "";
const CC_PASS = process.env.CC_PASS || "";

const OUT_DIR = path.join(process.cwd(), ".github", "scripts", "login-results");
fs.mkdirSync(OUT_DIR, { recursive: true });

const results = { hyperdash: {}, coinglass: {}, meta: {} };

function mask(s) {
  if (!s) return "";
  return s.length <= 4 ? "***" : s.slice(0, 2) + "***" + s.slice(-2);
}

async function captureContextState(context, page) {
  const cookies = await context.cookies();
  let localStorage = {};
  try {
    localStorage = await page.evaluate(() => {
      const o = {};
      for (let i = 0; i < localStorage.length; i++) {
        const k = localStorage.key(i);
        o[k] = localStorage.getItem(k);
      }
      return o;
    });
  } catch {}
  return { cookies, localStorage };
}

async function main() {
  const browser = await chromium.launch({ headless: true });

  // ---------------- Hyperdash magic-link ----------------
  try {
    const ctx = await browser.newContext({ ignoreHTTPSErrors: true });
    const page = await ctx.newPage();
    const resp = await page.goto(HD_URL, { waitUntil: "domcontentloaded", timeout: 45000 });
    await page.waitForTimeout(4000);
    const state = await captureContextState(ctx, page);
    results.hyperdash = {
      ok: true,
      verifyHttpStatus: resp?.status() ?? null,
      finalUrl: page.url(),
      title: await page.title().catch(() => null),
      cookies: state.cookies.map((c) => ({ name: c.name, value: c.value, domain: c.domain, expires: c.expires })),
      localStorage: state.localStorage,
      bodySnippet: (await page.textContent("body").catch(() => ""))?.slice(0, 300) ?? null,
    };
    await page.screenshot({ path: path.join(OUT_DIR, "hyperdash.png"), fullPage: false }).catch(() => {});
    await ctx.close();
  } catch (e) {
    results.hyperdash = { ok: false, error: e.message };
  }

  // ---------------- Coinglass legend ----------------
  try {
    const ctx = await browser.newContext({ ignoreHTTPSErrors: true, viewport: { width: 1440, height: 900 } });
    const page = await ctx.newPage();
    const errors = [];
    page.on("console", (m) => { if (m.type() === "error") errors.push(m.text().slice(0, 200)); });

    await page.goto("https://legend.coinglass.com/", { waitUntil: "domcontentloaded", timeout: 60000 });
    await page.waitForTimeout(5000);

    // Locate the login form with fallback selectors
    const emailLoc = page
      .locator('input[type="email"], input[name*="email" i], input[id*="email" i], input[autocomplete="email"]')
      .first();
    const passLoc = page
      .locator('input[type="password"], input[name*="password" i], input[id*="password" i]')
      .first();

    let filled = false;
    if (await emailLoc.count()) {
      await emailLoc.fill(CC_EMAIL);
      await passLoc.fill(CC_PASS);
      filled = true;
      // Submit: try submit button, then Enter on password field
      const submit = page.locator('button[type="submit"], button:has-text("Log in"), button:has-text("Login"), button:has-text("登录")').first();
      if (await submit.count().catch(() => 0)) {
        await submit.click().catch(() => {});
      } else {
        await passLoc.press("Enter");
      }
    }

    // Wait for outcome: navigation or auth-ish change
    await page.waitForTimeout(8000);
    const state = await captureContextState(ctx, page);
    const bodyText = (await page.textContent("body").catch(() => "")) ?? "";

    results.coinglass = {
      ok: true,
      filled,
      finalUrl: page.url(),
      title: await page.title().catch(() => null),
      cookies: state.cookies.map((c) => ({ name: c.name, value: c.value, domain: c.domain, expires: c.expires })),
      localStorageKeys: Object.keys(state.localStorage),
      localStorage: state.localStorage,
      bodySnippet: bodyText.slice(0, 500),
      consoleErrors: errors.slice(0, 5),
    };
    await page.screenshot({ path: path.join(OUT_DIR, "coinglass.png"), fullPage: false }).catch(() => {});
    await ctx.close();
  } catch (e) {
    results.coinglass = { ok: false, error: e.message };
  }

  await browser.close();

  results.meta = {
    email: mask(CC_EMAIL),
    password: mask(CC_PASS),
    ts: new Date().toISOString(),
  };

  fs.writeFileSync(path.join(OUT_DIR, "result.json"), JSON.stringify(results, null, 2));
  // Non-sensitive summary for the (public) workflow log
  console.log(JSON.stringify({
    hyperdash: { ok: results.hyperdash.ok, finalUrl: results.hyperdash.finalUrl, title: results.hyperdash.title, cookies: (results.hyperdash.cookies || []).length },
    coinglass: { ok: results.coinglass.ok, filled: results.coinglass.filled, finalUrl: results.coinglass.finalUrl, title: results.coinglass.title, cookies: (results.coinglass.cookies || []).length, lsKeys: results.coinglass.localStorageKeys },
  }, null, 2));
}

main().catch((e) => {
  console.error("FATAL:", e.message);
  process.exit(1);
});
