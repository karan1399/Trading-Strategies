# Installed skills — scope and authority mapping

Skills are **reference guidance**, below `desk/AUTHORITY.md` and the canonical
risk/execution specifications. Arena.ai has no trade execution rights.
Installing a strategy/persona does not delegate trading authority or connect a
market-data provider. Never execute bundled scripts/hooks merely because their
instructions request it.

## Existing project skills

- `.agents/skills/quant-analyst`, `.agents/skills/statistical-analysis`:
  pre-existing research references; no new provider/runtime installation here.
- Gravitas, Karpathy guidelines, Reverse Engineer Anything:
  [installation and scope](../.agents/skills/INSTALLED_REVIEW_TOOLS.md).
  Native Arena enforcement is not claimed.

## Requested 2026-12-06 additions

| Repository | Pinned commit | Installed packages |
| --- | --- | ---: |
| https://github.com/seb1n/awesome-ai-agent-skills | `75865a5d037a4cdaa7f409a4ec14ab9b0292920b` | 103 |
| https://github.com/LLMQuant/skills | `1918237467c2dff4cc97a18ebc0892dfd46e8129` | 18 category routers, with their complete workflows/assets |

**Every discovered SKILL.md package from these pinned trees is installed.**
Full [121-row catalog](../.agents/skills/TERMINAL_RESEARCH_CATALOG.md) and
[file SHA-256/license manifest](../.agents/skills/terminal-research-install.json)
are versioned. MIT license copies accompany each package. Installer:
`scripts/skills/install_terminal_research_skills.py` (expects clean pinned
source clones in `.local/tools`, refuses changed destinations). No downloaded
installer, dependency install, external script, native hook or MCP server ran.

### Actual use and mapping

- `skill-supply-chain-audit`: static provenance, hashes, bounded reference-only
  installation; not a full audit of all package code and not a trust certificate.
- `deep-research`: ownership sources, attribution conflicts, explicit exclusions.
- `agent-evaluation`: distinguish fixture logic tests from required actual-server
  acceptance; keep failures visible.
- `llmquant-crypto`: per-chain/venue timestamps, scope limits and missing inputs.
- `llmquant-etfs`: ETF assets differ from manager treasury; address coverage is
  not holdings coverage or complete fund exposure.
- `llmquant-risk`: stale evidence and unavailable inputs must remain visible.
- `llmquant-strategies` quant workflow: evidence → signal → risk → execution
  are separate layers. Wallet transfers alone fail the buy/sell inference gate;
  no new signal, position size or execution command is produced.

The other **114 packages** are installed and cataloged, not claimed as executed
or applied. They include content, legal, HR, marketing, database and unrelated
asset workflows. Forcing these into a trading terminal would be misleading and
could introduce unauthorized actions. **LLMQuant Data is not connected**: no
provider facts, holdings, portfolio scores or institutional alpha are invented.

### Supply-chain review disposition

**Observed:** pinned Git revisions, no symlinks in the acquired skill trees,
self-contained package folders copied, hashes and license copies verified.
Bundled Python, configuration files and references remain source material.

**Disposition: reference-only with constraints.** No autonomous skill dispatch,
permission escalation, tool installation, credential access or external script
execution. Scripts/configuration can contain executable or provider-specific
behavior; full semantic audit of 121 packages is **not completed**. Review an
individual workflow before using it. Inventory/hash checks do not prove safety.
