"""Integrity only: hashes do NOT certify the safety of upstream instructions."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

GRAVITAS_REPO = "https://github.com/udaysharmadev/Gravitas"


def test_all_requested_portable_skills_and_licenses_match_pinned_manifest():
    base = ROOT / ".agents/skills"
    manifest = json.loads((base / "terminal-research-install.json").read_text())
    skills = manifest["skills"]
    assert manifest["count"] == len(skills) == len({s["name"] for s in skills}) == 212
    expected = {
        "https://github.com/seb1n/awesome-ai-agent-skills": ("75865a5d037a4cdaa7f409a4ec14ab9b0292920b", 103),
        "https://github.com/LLMQuant/skills": ("1918237467c2dff4cc97a18ebc0892dfd46e8129", 18),
        "https://github.com/jakeschincariol/trader-skill": ("5189e79b9a480755a3733ac9713f5353981dbe18", 11),
        "https://github.com/tradermonty/claude-trading-skills": ("d8d8acb61ac4f17e9ca11a6a5cef6d1fee248cff", 78),
        # Operator-requested reliability runtime (2026-12-08): pinned by install
        # directive revision, not by an upstream commit SHA.
        GRAVITAS_REPO: ("installed-by-operator-request-2026-12-08", 2),
    }
    for url, (revision, count) in expected.items():
        subset = [s for s in skills if s["repository"] == url]
        assert len(subset) == count and all(s["revision"] == revision for s in subset)
    for skill in skills:
        package = base / skill["name"]
        assert not package.is_symlink()
        assert (package / "SKILL.md").is_file()
        if skill["repository"] == GRAVITAS_REPO:
            # Operator-directed install schema: `filesSha256` lists packaged
            # files (no per-file digests) and there is no UPSTREAM_LICENSE pin.
            assert skill["installMode"] in ("package+skill", "skill")
            for relative in skill["filesSha256"]:
                path = package / relative
                assert path.resolve().is_relative_to(package.resolve()) and not path.is_symlink()
                assert path.is_file(), str(path)
            continue
        assert skill["mode"] == "portable-reference-only" and skill["automaticExecution"] is False
        for relative, digest in skill["filesSha256"].items():
            path = package / relative
            assert path.resolve().is_relative_to(package.resolve()) and not path.is_symlink()
            assert hashlib.sha256(path.read_bytes()).hexdigest() == digest, str(path)
        assert hashlib.sha256((package / "UPSTREAM_LICENSE").read_bytes()).hexdigest() == skill["licenseSha256"]
