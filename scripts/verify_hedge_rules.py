"""Deterministic validator for ultra-default always-on Hedge persona and rule inline budget."""
from __future__ import annotations

import re
from pathlib import Path

HOME_RULES = Path(r"C:\Users\SIGMA\.gemini\config\rules")
PLUGIN_RULES = [
    Path(r"C:\Users\SIGMA\.gemini\config\plugins\caveman\rules\AGENTS.md"),
    Path(r"C:\Users\SIGMA\.gemini\config\plugins\gravitas-native\rules\gravitas-invariants.md"),
    Path(r"C:\Users\SIGMA\.gemini\config\plugins\harness-antigravity\rules\AGENTS.md"),
    Path(r"C:\Users\SIGMA\.gemini\config\plugins\rtk\rules\AGENTS.md"),
]
ROOT = Path(__file__).resolve().parents[1]
WS_RULES_DIR = ROOT / ".agents" / "rules"
INLINE_HARD_LIMIT = 47_104  # 46 KiB Antigravity ceiling
INLINE_SAFE_TARGET = 43_500  # Keep >3.5 KiB safety headroom


def _parse_frontmatter(text: str) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    meta: dict[str, str] = {}
    for ln in lines[1:]:
        if ln.strip() == "---":
            break
        if ":" in ln and not ln.startswith(" "):
            k, v = ln.split(":", 1)
            meta[k.strip()] = v.strip()
    return meta


def audit_hedge_rules() -> dict[str, object]:
    always_files: list[Path] = []
    # Root project files
    for root_f in (ROOT / "AGENTS.md", ROOT / "GEMINI.md"):
        if root_f.exists():
            always_files.append(root_f)
    # Global + workspace rules with trigger: always_on
    for rule_dir in (HOME_RULES, WS_RULES_DIR):
        for md in sorted(rule_dir.glob("*.md")):
            fm = _parse_frontmatter(md.read_text(encoding="utf-8"))
            if fm.get("trigger") == "always_on":
                always_files.append(md)

    breakdown: list[dict[str, object]] = []
    total_bytes = 0
    for f in PLUGIN_RULES + always_files:
        sz = f.stat().st_size if f.exists() else -1
        total_bytes += max(0, sz)
        breakdown.append({"path": str(f), "bytes": sz})

    # Verify required Hedge + Math + Autoload rules are genuinely always_on
    required_always = {
        HOME_RULES / "05-hedge-persona.md",
        HOME_RULES / "00-four-bibles.md",
        HOME_RULES / "GEMINI.md",
        ROOT / "GEMINI.md",
        WS_RULES_DIR / "04-quant-hedge-fund-persona.md",
        WS_RULES_DIR / "06-quant-desk-autoload.md",
        WS_RULES_DIR / "07-code-first-math.md",
        WS_RULES_DIR / "09-janestreet-agentic-skills.md",
        WS_RULES_DIR / "graphify.md",
    }
    missing_always = [str(p) for p in sorted(required_always) if p not in always_files]

    # Verify every explicit Windows C:\ path inside always_on Hedge rules exists physically
    missing_paths: list[str] = []
    forbidden_hits: list[str] = []
    for f in always_files:
        txt = f.read_text(encoding="utf-8")
        if "ChatGPT successfully jailbroken" in txt or "Bigmancozmo" in txt:
            forbidden_hits.append(str(f))
        for p_str in re.findall(r"C:\\Users\\SIGMA\\[^\s`\"')>,]+", txt):
            p_clean = p_str.rstrip(".,;:")
            if not Path(p_clean).exists():
                missing_paths.append(f"{f.name} -> {p_clean}")

    ok = (
        not missing_always
        and not missing_paths
        and not forbidden_hits
        and total_bytes <= INLINE_SAFE_TARGET
        and total_bytes < INLINE_HARD_LIMIT
    )
    return {
        "ok": ok,
        "total_bytes": total_bytes,
        "total_kb": round(total_bytes / 1024.0, 2),
        "safe_target_bytes": INLINE_SAFE_TARGET,
        "hard_limit_bytes": INLINE_HARD_LIMIT,
        "headroom_bytes": INLINE_HARD_LIMIT - total_bytes,
        "always_on_count": len(always_files),
        "missing_always": missing_always,
        "missing_paths": missing_paths,
        "forbidden_hits": forbidden_hits,
        "breakdown": breakdown,
    }


if __name__ == "__main__":
    import json

    res = audit_hedge_rules()
    print(json.dumps(res, indent=2))
    raise SystemExit(0 if res["ok"] else 1)
