"""Shared reader, validator, and toggle state mutator for `data/macro_narrative.json`."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import threading
from typing import Any, Mapping

from liquidation_terminal.file_lock import exclusive_file_lock

REPO_ROOT = Path(__file__).resolve().parents[2]
MACRO_NARRATIVE_PATH = REPO_ROOT / "data" / "macro_narrative.json"
VALID_NARRATIVES = frozenset(("SHORT", "LONG", "MIXED"))

# The narrative cron runs every 4h; 6+ consecutive missed evaluations (26h) mean the
# LONG/SHORT/MIXED gate is operating on stale macro data and must fail closed.
NARRATIVE_STALE_TTL_SEC = 26 * 3600

# Terminal CFD/index/commodity aliases that inherit an ETF/primary narrative when not overridden directly.
_NARRATIVE_ALIASES: dict[str, str] = {
    "SPX": "SPY",
    "SP500": "SPY",
    "SPX500": "SPY",
    "NDX": "QQQ",
    "NDX100": "QQQ",
    "NAS100": "QQQ",
    "US2000": "IWM",
    "DJ30": "US30",
    "GER40": "GER30",
    "GAUUSD": "XAU",
    "GOOG": "GOOGL",
}

_CACHE_LOCK = threading.Lock()
_WRITE_LOCK = threading.Lock()
_CACHE_STATE: dict[str, Any] = {"key": None, "data": None}


@contextmanager
def narrative_write_lock(path: Path):
    """Serialize the terminal and cron read/modify/replace transactions."""
    with _WRITE_LOCK, exclusive_file_lock(path.with_name(f".{path.name}.lock")):
        yield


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
            markov_bidir_raw = bool(raw.get("markov_bidir", False))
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
                        "tradeable": bool(enabled and (nav in ("SHORT", "LONG") or markov_bidir_raw) and (v.get("tradeable", True) is not False)),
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
            if math.isfinite(age) and age >= -300.0:
                return max(0.0, age)
            return None
        except (TypeError, ValueError):
            return None
    target = Path(path) if path is not None else MACRO_NARRATIVE_PATH
    try:
        return max(0.0, now - target.stat().st_mtime)
    except OSError:
        return None


def is_narrative_json_mode(cfg: Mapping[str, Any] | None = None, path: Path | None = None) -> bool:
    c = cfg if cfg is not None else load_macro_narrative(path)
    return bool(c.get("ok") and c.get("mode") == "NARRATIVE_JSON_Z2_BOS_ONLY" and isinstance(c.get("assets"), Mapping) and len(c.get("assets") or {}) > 0)


def _asset_evidence_expired(entry: Mapping[str, Any], now: float) -> bool:
    until = entry.get("evidence_valid_until")
    if until is not None and (
        not isinstance(until, (int, float)) or isinstance(until, bool) or not math.isfinite(until) or until <= now
    ):
        return True
    stamp = entry.get("last_evaluated_utc")
    if stamp is None:
        return False  # Legacy manual configurations have only the file-level heartbeat.
    try:
        observed = datetime.fromisoformat(str(stamp))
        return observed.tzinfo is None or not (-300 <= now - observed.timestamp() <= NARRATIVE_STALE_TTL_SEC)
    except (ValueError, OverflowError, OSError):
        return True


def get_asset_narrative(
    sym: str,
    cfg: Mapping[str, Any] | None = None,
    path: Path | None = None,
    *,
    enforce_fresh: bool = False,
) -> dict[str, Any]:
    c = cfg if cfg is not None else load_macro_narrative(path)
    sym_u = clean_narrative_symbol(sym)
    mode_s = str(c.get("mode") or "")
    fail_closed_cfg = (
        mode_s == "NARRATIVE_FAIL_CLOSED"
        or (bool(c.get("file_present")) and not bool(c.get("ok")))
        or (mode_s == "NARRATIVE_JSON_Z2_BOS_ONLY" and not isinstance(c.get("assets"), Mapping))
        or (mode_s == "NARRATIVE_JSON_Z2_BOS_ONLY" and len(c.get("assets") or {}) == 0)
    )
    age_s = narrative_age_sec(c, path) if c.get("ok") else None
    macro_st = c.get("macro_state") if isinstance(c.get("macro_state"), Mapping) else {}
    qf_st = macro_st.get("quotes_freshness") if isinstance(macro_st.get("quotes_freshness"), Mapping) else {}
    narr_stale = bool(age_s is None or age_s > NARRATIVE_STALE_TTL_SEC or qf_st.get("stale", False))
    if fail_closed_cfg or (enforce_fresh and c.get("file_present") and narr_stale):
        return {
            "sym": sym_u,
            "narrativeOnly": True,
            "narrative": "NONE",
            "enabled": True,
            "tradeable": False,
            "allowedSides": (),
            "allowSqz": False,
            "markovBidir": False,
            "narrativeAgeSec": age_s,
            "narrativeStale": narr_stale,
            "reason": str(c.get("error") or ("NARRATIVE_STALE" if narr_stale else "NARRATIVE_FAIL_CLOSED")),
        }

    narr_only = is_narrative_json_mode(c)
    markov_bidir = bool(c.get("markov_bidir", False)) if narr_only else False
    allow_sqz = bool(c.get("allow_sqz", False)) if narr_only else True
    assets = c.get("assets") or {}
    entry = assets.get(sym_u) if isinstance(assets, Mapping) else None
    resolved_from = sym_u
    if not isinstance(entry, Mapping) and sym_u in _NARRATIVE_ALIASES and isinstance(assets, Mapping):
        alias_key = _NARRATIVE_ALIASES[sym_u]
        entry = assets.get(alias_key)
        if isinstance(entry, Mapping):
            resolved_from = alias_key
    if not isinstance(entry, Mapping):
        return {
            "sym": sym_u,
            "narrativeOnly": narr_only,
            "narrative": "NONE",
            "enabled": True,
            "tradeable": False if narr_only else True,
            "allowedSides": () if narr_only else ("short", "long"),
            "allowSqz": allow_sqz,
            "markovBidir": markov_bidir,
            "narrativeAgeSec": age_s,
            "narrativeStale": narr_stale,
            "reason": "Not listed in macro_narrative.json" if narr_only else "",
        }
    enabled = bool(entry.get("enabled", True))
    nav = str(entry.get("narrative") or "MIXED").strip().upper()
    if nav not in VALID_NARRATIVES:
        nav = "MIXED"
    markov_bidir = bool(c.get("markov_bidir", False)) if narr_only else False
    entry_tradeable = entry.get("tradeable")
    now_epoch = datetime.now(timezone.utc).timestamp()
    evidence_stale = _asset_evidence_expired(entry, now_epoch)
    explicit_block = (entry_tradeable is False) or evidence_stale
    event_blackout = bool(entry.get("event_blackout", False))
    event_blackout_reason = str(entry.get("event_blackout_reason") or "")
    upcoming_evs = macro_st.get("upcoming_events") if isinstance(macro_st.get("upcoming_events"), list) else None
    if upcoming_evs:
        try:
            from liquidation_terminal.engine.narrative_v2 import check_event_blackout

            event_blackout, event_blackout_reason = check_event_blackout(upcoming_evs, now_epoch)
        except Exception:
            pass
    policy = str(c.get("narrative_policy") or ("shadow" if markov_bidir else "veto")).lower().strip()
    if policy not in ("shadow", "tilt", "veto"):
        policy = "shadow"
    if not enabled or explicit_block or event_blackout:
        sides: tuple[str, ...] = ()
        tradeable = False
    elif policy == "shadow" and markov_bidir:
        sides = ("short",)
        tradeable = True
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
        "resolvedFrom": resolved_from,
        "narrativeOnly": narr_only,
        "narrativeVersion": "v2" if ("score" in entry or str(c.get("version") or "").endswith("v2")) else "v1",
        "narrativePolicy": policy,
        "narrative": nav,
        "narrativeScore": entry.get("score"),
        "confidence": entry.get("confidence"),
        "conflict": entry.get("conflict"),
        "sSlow": entry.get("s_slow"),
        "sEvent": entry.get("s_event"),
        "sFast": entry.get("s_fast"),
        "layerHealth": dict(entry.get("layer_health") or {}),
        "flashReversal": bool(entry.get("flash_reversal", False)),
        "eventBlackout": event_blackout,
        "eventBlackoutReason": event_blackout_reason,
        "enabled": enabled,
        "tradeable": tradeable,
        "allowedSides": sides,
        "allowSqz": allow_sqz,
        "markovBidir": markov_bidir,
        "narrativeAgeSec": age_s,
        "narrativeStale": narr_stale or evidence_stale,
        "reason": (
            f"Event blackout: {event_blackout_reason or 'Tier-1 release'}"
            if event_blackout
            else ("Asset narrative evidence expired" if evidence_stale else str(entry.get("reason") or ""))
        ),
    }


def narrative_all_symbols(cfg: Mapping[str, Any] | None = None, path: Path | None = None) -> tuple[str, ...]:
    c = cfg if cfg is not None else load_macro_narrative(path)
    assets = c.get("assets") or {}
    return tuple(str(k) for k in assets.keys()) if isinstance(assets, Mapping) else ()


def narrative_enabled_symbols(
    cfg: Mapping[str, Any] | None = None,
    path: Path | None = None,
    *,
    blocked_classes: frozenset[str] = frozenset(),
) -> frozenset[str] | None:
    """Return canonical uppercase symbols with `enabled=True` when JSON narrative mode is active."""
    c = cfg if cfg is not None else load_macro_narrative(path)
    if not is_narrative_json_mode(c):
        return None
    assets = c.get("assets") or {}
    out: set[str] = set()
    cls_fn = None
    if blocked_classes:
        try:
            from liquidation_terminal.engine.z2_live_executor import _symbol_asset_class
            cls_fn = _symbol_asset_class
        except Exception:
            cls_fn = None
    for k, entry in assets.items():
        if not isinstance(entry, Mapping) or not bool(entry.get("enabled", True)):
            continue
        sk = clean_narrative_symbol(k)
        if not sk:
            continue
        if cls_fn is not None and cls_fn(sk) in blocked_classes:
            continue
        out.add(sk)
    return frozenset(out)


def narrative_allowed_pairs(cfg: Mapping[str, Any] | None = None, path: Path | None = None) -> frozenset[tuple[str, str]]:
    c = cfg if cfg is not None else load_macro_narrative(path)
    assets = c.get("assets") or {}
    if not isinstance(assets, Mapping):
        return frozenset()
    markov_bidir = bool(c.get("markov_bidir", False)) if is_narrative_json_mode(c) else False
    policy = str(c.get("narrative_policy") or ("shadow" if markov_bidir else "veto")).lower().strip()
    macro_st = c.get("macro_state") if isinstance(c.get("macro_state"), Mapping) else {}
    upcoming_evs = macro_st.get("upcoming_events") if isinstance(macro_st.get("upcoming_events"), list) else None
    pairs: set[tuple[str, str]] = set()
    now = datetime.now(timezone.utc).timestamp()
    dyn_blackout = False
    dyn_checked = False
    if upcoming_evs:
        try:
            from liquidation_terminal.engine.narrative_v2 import check_event_blackout

            dyn_blackout, _ = check_event_blackout(upcoming_evs, now)
            dyn_checked = True
        except Exception:
            dyn_checked = False
    if dyn_blackout:
        return frozenset()
    for sym, entry in assets.items():
        if not isinstance(entry, Mapping):
            continue
        ev_blk = False if dyn_checked else bool(entry.get("event_blackout", False))
        if (
            not bool(entry.get("enabled", True))
            or (entry.get("tradeable") is False)
            or ev_blk
            or _asset_evidence_expired(entry, now)
        ):
            continue
        sk = clean_narrative_symbol(sym)
        if policy == "shadow" and markov_bidir:
            pairs.add((sk, "short"))
            continue
        if markov_bidir:
            pairs.add((sk, "short"))
            continue
        nav = str(entry.get("narrative") or "MIXED").strip().upper()
        if nav == "SHORT":
            pairs.add((sk, "short"))
        elif nav == "LONG":
            pairs.add((sk, "long"))
    return frozenset(pairs)


def set_asset_enabled(sym: str, enabled: bool, path: Path | None = None) -> dict[str, Any]:
    """Persist per-asset Liq Z>2 + BOS enable/disable switch atomically in `macro_narrative.json`."""
    sk = clean_narrative_symbol(sym)
    if not sk:
        raise ValueError("Invalid symbol for Liq BOS toggle")
    target = Path(path) if path is not None else MACRO_NARRATIVE_PATH
    now_utc = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    en = bool(enabled)

    with narrative_write_lock(target):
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
            entry["tradeable"] = bool(en and (nav in ("SHORT", "LONG") or bool(raw.get("markov_bidir", False))))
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
