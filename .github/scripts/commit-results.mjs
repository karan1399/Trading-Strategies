// Commits login-results files (recursively, including market/ subdirs) back to
// the repo via git add/commit/push. Captures diagnostics to commit-status.json.
import fs from "node:fs";
import path from "node:path";
import { execSync } from "node:child_process";

const REPO = "karan1399/Trading-Strategies";
const REF = process.env.REF_NAME || "arena/25eac849-trading-strategies";
const DIR = path.join(process.cwd(), ".github", "scripts", "login-results");
const TOKEN = process.env.COMMIT_TOKEN || process.env.GITHUB_TOKEN;

const status = { git: null, ts: new Date().toISOString() };

function sh(cmd) {
  return execSync(cmd, { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] });
}

function walk(dir, base = dir, out = []) {
  if (!fs.existsSync(dir)) return out;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) walk(full, base, out);
    else out.push(path.relative(base, full));
  }
  return out;
}

function main() {
  // Recursively stage everything under login-results/
  try {
    sh("git config user.name 'browser-login-bot'");
    sh("git config user.email 'bot@users.noreply.github.com'");
  } catch {}

  let staged = [];
  try {
    sh("git add -A .github/scripts/login-results/");
    // Check if anything is staged
    const diff = sh("git diff --cached --name-only");
    staged = diff.split("\n").map((s) => s.trim()).filter(Boolean);
  } catch (e) {
    status.git = { ok: false, error: `add failed: ${e.message}` };
  }

  if (staged.length) {
    try {
      sh(`git commit -m 'browser-login + market data results (${staged.length} files)'`);
      sh(`git push "https://x-access-token:${TOKEN}@github.com/${REPO}.git" HEAD:refs/heads/${REF}`);
      status.git = { ok: true, pushed: staged };
    } catch (e) {
      status.git = { ok: false, error: e.message, staged };
    }
  } else {
    status.git = { ok: true, note: "nothing to commit" };
  }

  // Write status file locally (will be picked up next run if committed)
  try {
    const sf = path.join(DIR, "commit-status.json");
    fs.mkdirSync(DIR, { recursive: true });
    fs.writeFileSync(sf, JSON.stringify(status, null, 2));
  } catch (e) {
    status.statusWriteFailed = e.message;
  }

  console.log(JSON.stringify(status, null, 2));
}

main();
