# Terminal review tooling — installed 2026-12-06

User-requested portable skills installed alongside (not replacing) the existing
repository skills. Repository authority and execution restrictions still win.
These third-party files are reference material, not changes to Arena's tool or
permission model.

| Project | Installed component | Source revision |
| --- | --- | --- |
| https://github.com/udaysharmadev/Gravitas | `gravitas/` portable skill; Python CLI 4.0.0 in the local `.venv` | `8e6181ccfdcb60381b8b236aa2e9dc05719b3f40` |
| https://github.com/multica-ai/andrej-karpathy-skills | `karpathy-guidelines/SKILL.md` | `2c606141936f1eeef17fa3043a72095b4765b9c2` |
| https://github.com/morluto/rea | `reverse-engineer-anything/` portable skill; `rea-agents@7.0.0` CLI | `ae5e3d42765e0ecb2505297d4b19880b77edc0c1` |

## Local runtime layout

Source checkouts and the isolated REA runtime live under ignored `.local/tools/`.
They are not application dependencies and are not committed. REA 7 requires a
newer Node than the application's local Node 22.22.3; it is invoked with an
isolated `node-linux-x64@26.14.0` binary. Application Node was not replaced.
Npm lifecycle scripts were disabled for this local tooling install. No native
reverse-engineering engines, agent configuration, or execution hooks were
installed. Arena has no supported native hook adapter for these projects;
usage here is via portable guidance and explicit CLI calls, not automatic
host-enforced completion gates or an attached MCP connection.

```sh
.venv/bin/gravitas doctor --root .
.venv/bin/gravitas validators --root . --depth targeted
.venv/bin/gravitas validator --session-dir .gravitas/sessions/terminal-e2e --validator-id VAL-001 --criterion-id AC-001 -- npm run terminal:build

.local/tools/rea-runtime/node_modules/node-linux-x64/bin/node \
  .local/tools/rea-runtime/node_modules/rea-agents/scripts/rea.mjs --help
```

For a fresh sandbox, clone the three source URLs above into `.local/tools/`,
check the listed revisions, and install Gravitas with
`python -m pip install ./.local/tools/Gravitas`. Recreate REA's isolated CLI with
`npm install --prefix .local/tools/rea-runtime --ignore-scripts node-linux-x64@26.14.0 rea-agents@7.0.0`.
Review updated source before installing newer releases. Don't run broad host
setup merely to make a doctor command green.

## Actual usage during this review

- Gravitas: doctor, validator discovery, planning/replanning records, and
  explicitly declared validator execution. Discovery returned some irrelevant
  root-app validators, so the terminal's actual build/test commands were used
  instead of blindly invoking discovered Jest/Vitest commands. A broad scout
  scan exceeded the command budget and was stopped; it is not audit evidence.
- Karpathy guidelines: read before continuing; use concrete failure reproducers,
  limit edits to demonstrated failures and tests, distinguish assumptions from
  observed results. This is guidance, not an executable package.
- REA: analyzed the UI artifact with selected `src/services/terminalApi.ts` and
  `src/services/wsManager.ts`, using `structure-only` analysis. It returned
  static request/response relationships and explicit unknowns; it did not
  execute the application or certify runtime behavior. Local evidence was
  saved under `.cache/terminal-review/rea-transport` (not committed).
- REA doctor reports missing optional native engines. Those are not needed for
  this JavaScript/HTTP investigation and were not installed.

Third-party skill source is retained except for adding available upstream
license files and normalizing two trailing-whitespace lines in Gravitas docs. The Karpathy repository provides MIT metadata in its
skill but has no standalone LICENSE file at the pinned revision.
