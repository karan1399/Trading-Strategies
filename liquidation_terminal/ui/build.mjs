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
const { minify } = require("next/dist/compiled/terser");
const webpackPkg = require("next/dist/compiled/webpack/webpack");
const webpack = webpackPkg.webpack || webpackPkg.default || webpackPkg;

const distDir = path.join(uiDir, "dist");
const tmpDir = path.join(uiDir, ".build-tmp");
const bundleDir = path.join(tmpDir, "bundle");
fs.mkdirSync(distDir, { recursive: true });
fs.rmSync(tmpDir, { recursive: true, force: true });

// 1. Compile Tailwind CSS v4 -> LightningCSS minified bundle
const cssInPath = path.join(uiDir, "input.css");
const cssIn = fs.readFileSync(cssInPath, "utf8");
const pcRes = await postcss([tailwindcss({ base: uiDir })]).process(cssIn, { from: cssInPath });
const lcRes = transform({
  filename: "app.css",
  code: Buffer.from(pcRes.css),
  minify: true,
});
// 2. Compile TypeScript / React 19 TSX -> .build-tmp/
const tscPath = require.resolve("typescript/bin/tsc");
execFileSync(process.execPath, [tscPath, "-p", path.join(uiDir, "tsconfig.json")], {
  stdio: "inherit",
});

// 3. Bundle React 19 + Zustand 5 + Lucide + TanStack + Framer Motion + cmdk via Webpack -> dist/app.js
await new Promise((resolve, reject) => {
  const compiler = webpack({
    mode: "production",
    entry: path.join(tmpDir, "main.js"),
    output: {
      path: bundleDir,
      filename: "app.js",
    },
    resolve: {
      modules: [path.join(repoRoot, "node_modules"), "node_modules"],
      extensions: [".js", ".mjs", ".json"],
    },
    optimization: {
      minimize: false,
      nodeEnv: "production",
    },
    devtool: false,
    performance: { hints: false },
  });
  compiler.run((err, stats) => {
    compiler.close((closeErr) => {
      const buildError = err || closeErr || (stats?.hasErrors() ? new Error(stats.toString("errors-only")) : null);
      if (buildError) reject(buildError);
      else resolve();
    });
  });
});

const stagedJs = path.join(bundleDir, "app.js");
const stagedCss = path.join(bundleDir, "app.css");
const minimized = await minify(fs.readFileSync(stagedJs, "utf8"), {
  format: { comments: /^!|@license|@preserve/ },
});
if (!minimized.code) throw new Error("The terminal bundle is empty");
fs.writeFileSync(stagedJs, minimized.code);
fs.writeFileSync(stagedCss, lcRes.code);
fs.renameSync(stagedJs, path.join(distDir, "app.js"));
fs.renameSync(stagedCss, path.join(distDir, "app.css"));
fs.rmSync(tmpDir, { recursive: true, force: true });
const jsBytes = fs.statSync(path.join(distDir, "app.js")).size;
console.log(`[build] CSS compiled -> dist/app.css (${lcRes.code.length} bytes)`);
console.log(`[build] TSX+Webpack compiled and minified -> dist/app.js (${jsBytes} bytes)`);
