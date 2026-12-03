// Commits login-results files back to the repo. Tries the Contents API first,
// then falls back to git add/commit/push. Captures diagnostics to a status file
// and stdout. Never fails the step outright so a fallback can still run.
import fs from "node:fs";
import path from "node:path";
import { execSync } from "node:child_process";

const REPO = "karan1399/Trading-Strategies";
const REF = "arena/25eac849-trading-strategies";
const DIR = path.join(process.cwd(), ".github", "scripts", "login-results");
const TOKEN = process.env.COMMIT_TOKEN || process.env.GITHUB_TOKEN;

const status = { api: { committed: [], failed: [] }, git: null, ts: new Date().toISOString() };

async function putFile(filePath) {
  const rel = path.relative(process.cwd(), filePath).split(path.sep).join("/");
  const content = fs.readFileSync(filePath);
  const url = `https://api.github.com/repos/${REPO}/contents/${rel}?ref=${REF}`;
  const res = await fetch(url, {
    method: "PUT",
    headers: {
      Authorization: `Bearer ${TOKEN}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ message: `browser-login results: ${path.basename(filePath)}`, content: content.toString("base64"), branch: REF }),
  });
  const text = await res.text();
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${text.slice(0, 200)}`);
}

function sh(cmd) {
  return execSync(cmd, { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] });
}

async function main() {
  const files = fs.existsSync(DIR) ? fs.readdirSync(DIR).filter((f) => fs.statSync(path.join(DIR, f)).isFile()) : [];

  // 1) API attempt
  for (const f of files) {
    try {
      await putFile(path.join(DIR, f));
      status.api.committed.push(f);
    } catch (e) {
      status.api.failed.push({ file: f, error: e.message });
    }
  }

  // 2) Git fallback for anything not committed via API
  const uncommitted = files.filter((f) => !status.api.committed.includes(f));
  if (uncommitted.length) {
    try {
      sh("git config user.name 'browser-login-bot'");
      sh("git config user.email 'bot@users.noreply.github.com'");
      sh("git add .github/scripts/login-results/");
      sh("git commit -m 'browser-login results'");
      sh(`git push "https://x-access-token:${TOKEN}@github.com/${REPO}.git" HEAD:refs/heads/${REF}`);
      status.git = { ok: true, pushed: uncommitted };
    } catch (e) {
      status.git = { ok: false, error: e.message };
    }
  } else {
    status.git = { ok: true, note: "nothing left for git" };
  }

  // Write status file (best effort, via API)
  try {
    const sf = path.join(DIR, "commit-status.json");
    fs.writeFileSync(sf, JSON.stringify(status, null, 2));
    await putFile(sf);
  } catch (e) {
    status.statusWriteFailed = e.message;
  }

  console.log(JSON.stringify(status, null, 2));
}

main().catch((e) => {
  console.error("FATAL:", e.message);
});
