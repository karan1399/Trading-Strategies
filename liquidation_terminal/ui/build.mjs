import fs from "node:fs";
import path from "node:path";
import { execFileSync } from "node:child_process";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const uiDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(uiDir, "..", "..");
const require = createRequire(path.join(repoRoot, "package.json"));
const postcss = require("postcss");
const tailwindcss = require("@tailwindcss/postcss");
const { transform } = require("lightningcss");

const distDir = path.join(uiDir, "dist");
fs.mkdirSync(distDir, { recursive: true });

// 1. Compile Tailwind CSS v4 -> LightningCSS minified bundle
const cssInPath = path.join(uiDir, "input.css");
const cssIn = fs.readFileSync(cssInPath, "utf8");
const pcRes = await postcss([tailwindcss()]).process(cssIn, { from: cssInPath });
const lcRes = transform({
  filename: "app.css",
  code: Buffer.from(pcRes.css),
  minify: true,
});
fs.writeFileSync(path.join(distDir, "app.css"), lcRes.code);
console.log(`[build] CSS compiled -> dist/app.css (${lcRes.code.length} bytes)`);

// 2. Compile TypeScript -> dist/app.js
const tscPath = require.resolve("typescript/bin/tsc");
execFileSync(process.execPath, [tscPath, "-p", path.join(uiDir, "tsconfig.json")], {
  stdio: "inherit",
});
const jsBytes = fs.statSync(path.join(distDir, "app.js")).size;
console.log(`[build] TS compiled  -> dist/app.js (${jsBytes} bytes)`);
