"""Shared reader, validator, and toggle state mutator for `data/macro_narrative.json`."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import threading
from typing import Any, Mapping

REPO_ROOT = Path(__file__).resolve().parents[2]
MACRO_NARRATIVE_PATH = REPO_ROOT / "data" / "macro_narrative.json"
VALID_NARRATIVES = frozenset(("SHORT", "LONG", "MIXED"))

# The narrative cron runs every 4h; 6+ consecutive missed evaluations (26h) mean the
# LONG/SHORT/MIXED gate is operating on stale macro data and must fail closed.
NARRATIVE_STALE_TTL_SEC = 26 * 3600

_CACHE_LOCK = threading.Lock()
_WRITE_LOCK = threading.Lock()
_CACHE_STATE: dict[str, Any] = {"key": None, "data": None}


def invalidate_macro_narrative_cache() -> None:
    """Clear the cached macro_narrative.json snapshot so the next read loads from disk."""
    with _CACHE_LOCK:
        _CACHE_STATE["key"] = None
        _CACHE_STATE["data"] = None


def clean_narrative_symbol(sym: str) -> str:
    clean = str(sym or "").strip().upper()
    if not clean:
        return ""
    if "." in clean:
        clean = re.sub(r"\.[A-Z]+$", "", clean)
    if clean.endswith("USDT") and len(clean) > 4:
        clean = clean[:-4]
    return clean


def load_macro_narrative(path: Path | None = None) -> dict[str, Any]:
    """Load `data/macro_narrative.json` with `(mtime_ns, size, ino)` invalidation & race-safe read."""
    target = Path(path) if path is not None else MACRO_NARRATIVE_PATH
    try:
        st = target.stat()
        cache_key = (str(target), int(st.st_mtime_ns), int(st.st_size), int(getattr(st, "st_ino", 0)))
    except OSError:
        return {"ok": False, "file_present": False, "mode": "LEGACY_EMA", "skip_mixed": True, "allow_sqz": True, "assets": {}}

    with _CACHE_LOCK:
        if _CACHE_STATE["key"] == cache_key and isinstance(_CACHE_STATE["data"], dict):
            return _CACHE_STATE["data"]

    last_exc: Exception | None = None
    for _attempt in range(2):
        try:
            raw_text = target.read_text(encoding="utf-8")
            st_after = target.stat()
            cache_key = (str(target), int(st_after.st_mtime_ns), int(st_after.st_size), int(getattr(st_after, "st_ino", 0)))
            raw = json.loads(raw_text)
            if not isinstance(raw, dict):
                raise ValueError("macro_narrative.json must be a JSON object")
            assets_in = raw.get("assets") or {}
            assets_norm: dict[str, dict[str, Any]] = {}
            if isinstance(assets_in, dict):
                for k, v in assets_in.items():
                    sk = clean_narrative_symbol(k)
                    if not sk or not isinstance(v, Mapping):
                        continue
                    nav = str(v.get("narrative") or "MIXED").strip().upper()
                    if nav not in VALID_NARRATIVES:
                        nav = "MIXED"
                    enabled = bool(v.get("enabled", True))
                    assets_norm[sk] = {
                        **dict(v),
                        "narrative": nav,
                        "enabled": enabled,
                        "tradeable": bool(enabled and nav in ("SHORT", "LONG") and v.get("tradeable", True)),
                        "reason": str(v.get("reason") or ""),
                    }
            out = {
                **raw,
                "ok": True,
                "file_present": True,
                "mode": str(raw.get("mode") or "NARRATIVE_JSON_Z2_BOS_ONLY"),
                "skip_mixed": bool(raw.get("skip_mixed", True)),
                "allow_sqz": bool(raw.get("allow_sqz", False)),
                "disabled_assets": sorted(k for k, v in assets_norm.items() if not v.get("enabled", True)),
                "assets": assets_norm,
            }
            last_exc = None
            break
        except Exception as exc:
            last_exc = exc
    if last_exc is not None:
        out = {
            "ok": False,
            "file_present": True,
            "error": str(last_exc),
            "mode": "NARRATIVE_FAIL_CLOSED",
            "skip_mixed": True,
            "allow_sqz": False,
            "assets": {},
        }

    with _CACHE_LOCK:
        _CACHE_STATE["key"] = cache_key
        _CACHE_STATE["data"] = out
    return out


def narrative_age_sec(
    cfg: Mapping[str, Any] | None = None,
    path: Path | None = None,
    *,
    now_ts: float | None = None,
) -> float | None:
    """Seconds since the cron last evaluated narratives (`last_check_utc` heartbeat).

    Falls back to the file mtime when the heartbeat field is absent. Returns None when
    the age cannot be established (missing/unreadable file, unparsable heartbeat).
    """
    now = datetime.now(timezone.utc).timestamp() if now_ts is None else float(now_ts)
    c = cfg if cfg is not None else load_macro_narrative(path)
    if not isinstance(c, Mapping) or not c.get("ok"):
        return None
    raw = c.get("last_check_utc")
    if raw:
        try:
            dt = datetime.fromisoformat(str(raw))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age = now - dt.timestamp()
            if math.isfinite(age):
                return max(0.0, age)
        except (TypeError, ValueError):
            pass
    target = Path(path) if path is not None else MACRO_NARRATIVE_PATH
    try:
        return max(0.0, now - target.stat().st_mtime)
    except OSError:
        return None


def is_narrative_json_mode(cfg: Mapping[str, Any] | None = None, path: Path | None = None) -> bool:
    c = cfg if cfg is not None else load_macro_narrative(path)
    return bool(c.get("ok") and c.get("mode") == "NARRATIVE_JSON_Z2_BOS_ONLY" and isinstance(c.get("assets"), Mapping) and len(c.get("assets") or {}) > 0)


def get_asset_narrative(sym: str, cfg: Mapping[str, Any] | None = None, path: Path | None = None) -> dict[str, Any]:
    c = cfg if cfg is not None else load_macro_narrative(path)
    sym_u = clean_narrative_symbol(sym)
    narr_only = is_narrative_json_mode(c)
    allow_sqz = bool(c.get("allow_sqz", False)) if narr_only else True
    assets = c.get("assets") or {}
    entry = assets.get(sym_u) if isinstance(assets, Mapping) else None
    if not isinstance(entry, Mapping):
        return {
            "sym": sym_u,
            "narrativeOnly": narr_only,
            "narrative": "NONE",
            "enabled": True,
            "tradeable": False if narr_only else True,
            "allowedSides": () if narr_only else ("short", "long"),
            "allowSqz": allow_sqz,
            "reason": "Not listed in macro_narrative.json" if narr_only else "",
        }
    enabled = bool(entry.get("enabled", True))
    nav = str(entry.get("narrative") or "MIXED").strip().upper()
    if nav not in VALID_NARRATIVES:
        nav = "MIXED"
    entry_tradeable = entry.get("tradeable")
    explicit_block = entry_tradeable is False
    if not enabled or explicit_block:
        sides: tuple[str, ...] = ()
        tradeable = False
    elif nav == "SHORT":
        sides = ("short",)
        tradeable = True
    elif nav == "LONG":
        sides = ("long",)
        tradeable = True
    else:
        sides = ()
        tradeable = False
    return {
        "sym": sym_u,
        "narrativeOnly": narr_only,
        "narrative": nav,
        "enabled": enabled,
        "tradeable": tradeable,
        "allowedSides": sides,
        "allowSqz": allow_sqz,
        "reason": str(entry.get("reason") or ""),
    }


def narrative_all_symbols(cfg: Mapping[str, Any] | None = None, path: Path | None = None) -> tuple[str, ...]:
    c = cfg if cfg is not None else load_macro_narrative(path)
    assets = c.get("assets") or {}
    return tuple(str(k) for k in assets.keys()) if isinstance(assets, Mapping) else ()


def narrative_allowed_pairs(cfg: Mapping[str, Any] | None = None, path: Path | None = None) -> frozenset[tuple[str, str]]:
    c = cfg if cfg is not None else load_macro_narrative(path)
    assets = c.get("assets") or {}
    if not isinstance(assets, Mapping):
        return frozenset()
    pairs: set[tuple[str, str]] = set()
    for sym, entry in assets.items():
        if not isinstance(entry, Mapping):
            continue
        if not bool(entry.get("enabled", True)) or entry.get("tradeable") is False:
            continue
        nav = str(entry.get("narrative") or "MIXED").strip().upper()
        if nav == "SHORT":
            pairs.add((clean_narrative_symbol(sym), "short"))
        elif nav == "LONG":
            pairs.add((clean_narrative_symbol(sym), "long"))
    return frozenset(pairs)


def set_asset_enabled(sym: str, enabled: bool, path: Path | None = None) -> dict[str, Any]:
    """Persist per-asset Liq Z>2 + BOS enable/disable switch atomically in `macro_narrative.json`."""
    sk = clean_narrative_symbol(sym)
    if not sk:
        raise ValueError("Invalid symbol for Liq BOS toggle")
    target = Path(path) if path is not None else MACRO_NARRATIVE_PATH
    now_utc = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    en = bool(enabled)

    with _WRITE_LOCK:
        if target.exists():
            raw = json.loads(target.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("macro_narrative.json must be a JSON object")
        else:
            raw = {
                "version": 1,
                "mode": "NARRATIVE_JSON_Z2_BOS_ONLY",
                "skip_mixed": True,
                "allow_sqz": False,
                "assets": {},
            }
        assets_raw = raw.setdefault("assets", {})
        if not isinstance(assets_raw, dict):
            assets_raw = {}
            raw["assets"] = assets_raw

        existing_key = next((k for k in assets_raw.keys() if clean_narrative_symbol(k) == sk), None)
        if existing_key is not None and isinstance(assets_raw.get(existing_key), dict):
            entry = dict(assets_raw[existing_key])
            nav = str(entry.get("narrative") or "MIXED").strip().upper()
            if nav not in VALID_NARRATIVES:
                nav = "MIXED"
            entry["narrative"] = nav
            entry["enabled"] = en
            entry["tradeable"] = bool(en and nav in ("SHORT", "LONG"))
            entry["toggle_updated_at_utc"] = now_utc
            assets_raw[existing_key] = entry
        else:
            assets_raw[sk] = {
                "narrative": "MIXED",
                "tradeable": False,
                "enabled": en,
                "reason": "Toggled ON in UI (MIXED pending macro narrative)" if en else "Disabled for Liq BOS via UI toggle",
                "updated_at_utc": now_utc,
                "toggle_updated_at_utc": now_utc,
            }
        raw["updated_at_utc"] = now_utc
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, target)

    invalidate_macro_narrative_cache()
    return load_macro_narrative(target)
