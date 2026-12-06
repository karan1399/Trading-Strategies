#!/usr/bin/env python3
"""Install pinned portable reference skills, without executing third-party code.

Sources must already be cloned under .local/tools. No hooks, providers, agents,
credentials or package dependencies are installed. Existing skills never change.
"""
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[2]
SOURCES = [
    ("awesome-ai-agent-skills", "https://github.com/seb1n/awesome-ai-agent-skills", "75865a5d037a4cdaa7f409a4ec14ab9b0292920b"),
    ("llmquant-skills", "https://github.com/LLMQuant/skills", "1918237467c2dff4cc97a18ebc0892dfd46e8129"),
]
APPLIED = {"skill-supply-chain-audit", "deep-research", "agent-evaluation",
           "llmquant-crypto", "llmquant-risk", "llmquant-strategies", "llmquant-etfs"}


def main():
    rows = []
    for folder, url, revision in SOURCES:
        source = ROOT / ".local/tools" / folder
        head = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
        if head != revision:
            raise SystemExit(f"Revision mismatch: {folder}")
        subprocess.run(["git", "-C", str(source), "diff", "--exit-code", "HEAD", "--"], check=True, stdout=subprocess.DEVNULL)
        for skill in sorted(source.rglob("SKILL.md")):
            if ".git" in skill.parts:
                continue
            name = re.search(r"(?m)^name:\s*([^\n]+)", skill.read_text()).group(1).strip().strip('"\'')
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
                raise SystemExit(f"Unsafe skill name: {name}")
            destination = ROOT / ".agents/skills" / name
            files = sorted(p for p in skill.parent.rglob("*") if p.is_file())
            if any(p.is_symlink() for p in skill.parent.rglob("*")):
                raise SystemExit(f"Symlink not permitted in {name}")
            hashes = {str(p.relative_to(skill.parent)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
            if destination.exists():
                if any(not (destination / path).is_file() or hashlib.sha256((destination / path).read_bytes()).hexdigest() != digest
                       for path, digest in hashes.items()):
                    raise SystemExit(f"Refusing to overwrite changed/existing skill: {name}")
            else:
                shutil.copytree(skill.parent, destination)
            shutil.copyfile(source / "LICENSE", destination / "UPSTREAM_LICENSE")
            rows.append({"name": name, "repository": url, "revision": revision,
                         "sourcePath": str(skill.parent.relative_to(source)), "filesSha256": hashes,
                         "licenseSha256": hashlib.sha256((source / "LICENSE").read_bytes()).hexdigest(),
                         "mode": "portable-reference-only", "automaticExecution": False,
                         "terminalUse": "selected-guidance" if name in APPLIED else "installed-not-applied-to-this-change"})
    if len(rows) != 121 or len({r["name"] for r in rows}) != 121:
        raise SystemExit("Expected exactly 121 distinct requested skills")
    manifest = {"installedAt": "2026-12-06", "count": len(rows), "skills": rows,
                "limits": ["No native Arena registration or automatic enforcement", "No LLMQuant Data provider connection",
                           "Scripts were copied as source, not executed", "Installation is not a security certification",
                           "Guidance cannot override repository authority or grant trading permissions"]}
    (ROOT / ".agents/skills/terminal-research-install.json").write_text(json.dumps(manifest, indent=2) + "\n")
    catalog = ["# Requested research skills — complete installation catalog", "",
               "All 121 requested skill packages are installed as portable reference material.",
               "`selected-guidance` means relevant guidance consulted, not a connected service or executed workflow.",
               "The other skills are installed but not applied to this trading-terminal change.",
               "No bundled scripts executed. No native hooks, MCP servers, credentials or trading permissions installed.",
               "No blanket security audit/certification. Repository authority always wins.", "",
               "| Skill | Source path | Terminal use |", "| --- | --- | --- |"]
    for row in rows:
        catalog.append(f"| [{row['name']}]({row['name']}/SKILL.md) | {row['repository']}/tree/{row['revision']}/{row['sourcePath']} | {row['terminalUse']} |")
    (ROOT / ".agents/skills/TERMINAL_RESEARCH_CATALOG.md").write_text("\n".join(catalog) + "\n")
    print(f"Installed and hashed {len(rows)} portable skills; no bundled code executed.")


if __name__ == "__main__":
    main()
