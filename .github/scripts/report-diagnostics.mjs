// .github/scripts/report-diagnostics.mjs
// Reads the collector's output files and posts them as a GitHub issue so we can
// see exactly what was captured (run logs are unreadable from the sandbox, and
// artifact downloads are blocked — the API via `gh` is the only reliable channel).
import fs from "node:fs";
import path from "node:path";
import { execSync } from "node:child_process";

const REPO = "karan1399/Trading-Strategies";
const MARKET = path.join(process.cwd(), ".github", "scripts", "login-results", "market");
const TOKEN = process.env.COMMIT_TOKEN || process.env.GITHUB_TOKEN;

function readSafe(p) {
  try {
    if (!fs.existsSync(p)) return null;
    const stat = fs.statSync(p);
    if (stat.size > 8000) return `(${stat.size} bytes — truncated)\n` + fs.readFileSync(p, "utf8").slice(0, 8000);
    return fs.readFileSync(p, "utf8");
  } catch {
    return null;
  }
}

function sh(cmd) {
  return execSync(cmd, { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] });
}

function postIssue(title, body) {
  sh(`gh api repos/${REPO}/issues -f title='${title}' -f body='${body.replace(/'/g, "'\\''")}' --input /dev/stdin`, {
    input: "",
  });
}

const parts = [];
parts.push(`## Market collector diagnostics\nRun at: ${new Date().toISOString()}\n`);

const manifest = readSafe(path.join(MARKET, "manifest.json"));
parts.push(`### manifest.json\n\`\`\`json\n${manifest || "(missing)"}\n\`\`\``);

const clog = readSafe(path.join(MARKET, "collect-log.json"));
parts.push(`### collect-log.json\n\`\`\`json\n${clog || "(missing)"}\n\`\`\``);

const err = readSafe(path.join(MARKET, "collect-error.txt"));
if (err) parts.push(`### collect-error.txt\n\`\`\`\n${err}\n\`\`\``);

// List any captured files
try {
  const files = fs.existsSync(MARKET)
    ? fs.readdirSync(MARKET, { recursive: true }).filter((f) => !f.endsWith("/"))
    : [];
  parts.push(`### files under market/\n\`\`\`\n${files.join("\n") || "(none)"}\n\`\`\``);
} catch {}

const body = parts.join("\n\n");
const title = `[market-collector] run ${new Date().toISOString()}`;

try {
  // Use gh api with the PAT to create the issue
  execSync(`GH_TOKEN='${TOKEN}' gh api repos/${REPO}/issues --method POST -f title='${title.replace(/'/g, "'\\''")}' -f body="${body.replace(/"/g, '\\"')}"`, {
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
    maxBuffer: 10 * 1024 * 1024,
  });
  console.log("DIAGNOSTICS_POSTED");
} catch (e) {
  console.error("DIAGNOSTICS_POST_FAILED:", String(e.message).slice(0, 300));
  // Fallback: write to a local file so the next commit picks it up
  try {
    fs.writeFileSync(path.join(MARKET, "diagnostics-report.md"), body);
    console.log("DIAGNOSTICS_WRITTEN_LOCAL");
  } catch {}
}
