// Commits login-results files back to the repo via the GitHub Contents API.
// Avoids git config/ownership issues on the runner. Always writes a
// commit-status.json (via the same API) so failures are readable via the API.
import fs from "node:fs";
import path from "node:path";

const REPO = "karan1399/Trading-Strategies";
const REF = "arena/25eac849-trading-strategies";
const DIR = path.join(process.cwd(), ".github", "scripts", "login-results");
const TOKEN = process.env.GITHUB_TOKEN;

const status = { attempted: [], committed: [], failed: [], ts: new Date().toISOString() };

async function putFile(filePath, message) {
  const rel = path.relative(process.cwd(), filePath).split(path.sep).join("/");
  const content = fs.readFileSync(filePath);
  const body = {
    message,
    content: content.toString("base64"),
    branch: REF,
  };
  const url = `https://api.github.com/repos/${REPO}/contents/${rel}?ref=${REF}`;
  const res = await fetch(url, {
    method: "PUT",
    headers: {
      Authorization: `Bearer ${TOKEN}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "Content-Type": "application/json",
    },
    body: JSON.stringify(body),
  });
  const text = await res.text();
  if (!res.ok) {
    throw new Error(`HTTP ${res.status}: ${text.slice(0, 300)}`);
  }
  return JSON.parse(text);
}

async function main() {
  if (!fs.existsSync(DIR)) {
    status.note = "no results directory";
  } else {
    for (const f of fs.readdirSync(DIR)) {
      const fp = path.join(DIR, f);
      if (!fs.statSync(fp).isFile()) continue;
      status.attempted.push(f);
      try {
        await putFile(fp, `browser-login results: ${f}`);
        status.committed.push(f);
      } catch (e) {
        status.failed.push({ file: f, error: e.message });
      }
    }
  }
  // Always try to record status (best effort)
  try {
    const statusFile = path.join(DIR, "commit-status.json");
    fs.writeFileSync(statusFile, JSON.stringify(status, null, 2));
    await putFile(statusFile, "browser-login commit status");
  } catch (e) {
    status.statusWriteFailed = e.message;
    console.error("STATUS WRITE FAILED:", e.message);
  }
  console.log(JSON.stringify(status, null, 2));
  if (status.failed.length) process.exit(1);
}

main().catch((e) => {
  console.error("FATAL:", e.message);
  process.exit(1);
});
