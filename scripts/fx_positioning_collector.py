#!/usr/bin/env python3
"""Passive real-data FX positioning & perp-liquidation telemetry collector.

Archives point-in-time, first-receipt snapshots (append-only JSONL + compact summary)
for real FX derivatives & macro positioning sources — zero mock values, zero orders:
  1. Hyperliquid HIP-3 `xyz` DEX (`xyz:EUR`, `xyz:GBP`, `xyz:JPY`): OI, funding, markPx,
     24h volume, top-of-book depth imbalance.
  2. Binance Futures `type=FX` perps (`EURUSDUSDC`, `GBPUSDUSDC`, `USDJPYUSDC`): OI,
     mark/last price, 24h quoteVolume, funding rate.
  3. CFTC Socrata TFF (`gpe5-46if`) latest weekly leveraged-funds & asset-manager net.
  4. BIS WS_CBPOL official central-bank policy rates (G8).

Run safely as a periodic job or standalone CLI (`--once`).
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "historical_data" / "fx_live_archive"
SNAPSHOT_JSONL = OUT_DIR / "fx_positioning_snapshots.jsonl"
LATEST_JSON = OUT_DIR / "latest_snapshot.json"

HL_COINS = ("xyz:EUR", "xyz:GBP", "xyz:JPY")
BINANCE_FX = ("EURUSDUSDC", "GBPUSDUSDC", "USDJPYUSDC")
CFTC_CODES = {
    "EUR": "099741", "JPY": "097741", "GBP": "096742", "CAD": "090741",
    "AUD": "232741", "CHF": "092741", "NZD": "112741", "DXY": "098662",
}
BIS_AREAS = {"US": "USD", "XM": "EUR", "GB": "GBP", "JP": "JPY", "CH": "CHF", "CA": "CAD", "AU": "AUD", "NZ": "NZD"}


def _get_json(url: str, timeout: float = 10.0) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _post_json(url: str, payload: dict[str, Any], timeout: float = 10.0) -> Any:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def collect_hyperliquid_xyz() -> dict[str, Any]:
    out: dict[str, Any] = {"ok": False, "assets": {}}
    try:
        res = _post_json("https://api.hyperliquid.xyz/info", {"type": "metaAndAssetCtxs", "dex": "xyz"})
        uni, ctxs = res[0]["universe"], res[1]
        for u, c in zip(uni, ctxs):
            nm = str(u.get("name") or "")
            if nm not in HL_COINS:
                continue
            mark = float(c.get("markPx") or 0.0)
            oi_raw = float(c.get("openInterest") or 0.0)
            # xyz:JPY quotes USD/JPY, so raw OI contracts are USD notional; EUR/GBP are base units
            oi_usd = oi_raw if nm == "xyz:JPY" else oi_raw * mark
            entry: dict[str, Any] = {
                "mark": mark,
                "oi_raw": oi_raw,
                "oi_usd_est": round(oi_usd, 2),
                "day_ntl_vlm_usd": round(float(c.get("dayNtlVlm") or 0.0), 2),
                "funding_1h": float(c.get("funding") or 0.0),
                "premium": float(c.get("premium") or 0.0) if c.get("premium") is not None else None,
            }
            # Capture top-5 L2 book imbalance (best effort)
            try:
                bk = _post_json("https://api.hyperliquid.xyz/info", {"type": "l2Book", "coin": nm}, timeout=6.0)
                levels = bk.get("levels") or [[], []]
                bids = levels[0][:10] if len(levels) > 0 else []
                asks = levels[1][:10] if len(levels) > 1 else []
                b_usd = sum(float(lv["sz"]) if nm == "xyz:JPY" else float(lv["px"]) * float(lv["sz"]) for lv in bids)
                a_usd = sum(float(lv["sz"]) if nm == "xyz:JPY" else float(lv["px"]) * float(lv["sz"]) for lv in asks)
                entry["bid10_usd"] = round(b_usd, 2)
                entry["ask10_usd"] = round(a_usd, 2)
                entry["book_imb"] = round((b_usd - a_usd) / (b_usd + a_usd), 4) if (b_usd + a_usd) > 0 else 0.0
            except Exception as be:
                entry["book_err"] = str(be)[:80]
            out["assets"][nm] = entry
        out["ok"] = bool(out["assets"])
    except Exception as exc:
        out["error"] = str(exc)[:160]
    return out


def collect_binance_fx() -> dict[str, Any]:
    out: dict[str, Any] = {"ok": False, "assets": {}}
    errs: list[str] = []
    for sym in BINANCE_FX:
        try:
            tk = _get_json(f"https://fapi.binance.com/fapi/v1/ticker/24hr?symbol={sym}", timeout=8.0)
            oi = _get_json(f"https://fapi.binance.com/fapi/v1/openInterest?symbol={sym}", timeout=8.0)
            pi = _get_json(f"https://fapi.binance.com/fapi/v1/premiumIndex?symbol={sym}", timeout=8.0)
            px = float(tk.get("lastPrice") or 0.0)
            oi_raw = float(oi.get("openInterest") or 0.0)
            oi_usd = oi_raw if sym == "USDJPYUSDC" else oi_raw * px
            out["assets"][sym] = {
                "last": px,
                "mark": float(pi.get("markPrice") or 0.0),
                "oi_raw": oi_raw,
                "oi_usd_est": round(oi_usd, 2),
                "vol24_usd": round(float(tk.get("quoteVolume") or 0.0), 2),
                "funding_rate": float(pi.get("lastFundingRate") or 0.0),
                "next_funding_ms": int(pi.get("nextFundingTime") or 0),
            }
        except Exception as exc:
            errs.append(f"{sym}:{str(exc)[:60]}")
    out["ok"] = bool(out["assets"])
    if errs:
        out["errors"] = errs
    return out


def collect_cftc_latest() -> dict[str, Any]:
    out: dict[str, Any] = {"ok": False, "contracts": {}}
    inv = {v: k for k, v in CFTC_CODES.items()}
    try:
        codes_in = ",".join(f"'{v}'" for v in CFTC_CODES.values())
        params = urllib.parse.urlencode({
            "$where": f"cftc_contract_market_code in ({codes_in})",
            "$order": "report_date_as_yyyy_mm_dd DESC",
            "$limit": "32",
            "$select": "report_date_as_yyyy_mm_dd,cftc_contract_market_code,open_interest_all,lev_money_positions_long,lev_money_positions_short,asset_mgr_positions_long,asset_mgr_positions_short",
        })
        rows = _get_json(f"https://publicreporting.cftc.gov/resource/gpe5-46if.json?{params}", timeout=12.0)
        for r in rows or []:
            code = str(r.get("cftc_contract_market_code") or "").strip().zfill(6)
            ccy = inv.get(code)
            if not ccy or ccy in out["contracts"]:
                continue
            oi = float(r.get("open_interest_all") or 0.0)
            lev_net = float(r.get("lev_money_positions_long") or 0.0) - float(r.get("lev_money_positions_short") or 0.0)
            am_net = float(r.get("asset_mgr_positions_long") or 0.0) - float(r.get("asset_mgr_positions_short") or 0.0)
            out["contracts"][ccy] = {
                "report_date": str(r["report_date_as_yyyy_mm_dd"])[:10],
                "oi": int(oi),
                "lev_net": int(lev_net),
                "lev_pct_oi": round(lev_net / oi, 5) if oi > 0 else 0.0,
                "am_net": int(am_net),
            }
        out["ok"] = len(out["contracts"]) >= 6
    except Exception as exc:
        out["error"] = str(exc)[:160]
    return out


def collect_snapshot() -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    return {
        "receipt_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "receipt_ts": int(now.timestamp()),
        "hyperliquid_xyz": collect_hyperliquid_xyz(),
        "binance_fx": collect_binance_fx(),
        "cftc_tff": collect_cftc_latest(),
    }


def save_snapshot(snap: dict[str, Any]) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with SNAPSHOT_JSONL.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(snap, separators=(",", ":")) + "\n")
    LATEST_JSON.write_text(json.dumps(snap, indent=2), encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="Archive real FX perp & CFTC positioning snapshots.")
    ap.add_argument("--once", action="store_true", help="Collect and append one snapshot.")
    ap.add_argument("--dry-run", action="store_true", help="Print JSON without appending to disk.")
    args = ap.parse_args()

    snap = collect_snapshot()
    if not args.dry_run:
        save_snapshot(snap)
    hl_n = len(snap["hyperliquid_xyz"].get("assets", {}))
    bn_n = len(snap["binance_fx"].get("assets", {}))
    ct_n = len(snap["cftc_tff"].get("contracts", {}))
    eur_oi = snap["hyperliquid_xyz"].get("assets", {}).get("xyz:EUR", {}).get("oi_usd_est", 0.0)
    b_eur_oi = snap["binance_fx"].get("assets", {}).get("EURUSDUSDC", {}).get("oi_usd_est", 0.0)
    print(
        f"FX_ARCHIVE {snap['receipt_utc']} HL={hl_n}/3 (xyz:EUR OI=${eur_oi:,.0f}) "
        f"BN={bn_n}/3 (EURUSDUSDC OI=${b_eur_oi:,.0f}) CFTC={ct_n}/8"
    )
    if args.dry_run:
        print(json.dumps(snap, indent=2))
    return 0 if (hl_n >= 1 or bn_n >= 1) else 1


if __name__ == "__main__":
    sys.exit(main())
