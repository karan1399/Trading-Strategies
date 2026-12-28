#!/usr/bin/env python3
"""Sync immutable completed-1D Naked Liq Rays into `scripts/coinglass_legend_1d_naked_lines.js`.

Why this exists:
  CoinGlass Legend only loads ~20-41 days of history on 30m/15m/5m charts and
  dynamically appends older bars as you zoom out, shifting rolling Rank%/Z pools
  and causing 1D rays to appear/disappear on zoom or TF switches.

  Embedding `PINNED_1D` (computed from full >=60d history in `research/_hf_cache_407.pkl`
  plus live Binance completed UTC 1D close breach checks) guarantees 100% FIXED,
  zoom-invariant 1D rays on every intraday timeframe (5m/15m/30m/1h/4h) while still
  detecting live intraday breaks (IB-R/IB-S) and any newer post-sync 1D closes.
"""
from __future__ import annotations

import concurrent.futures
import datetime
import json
import pickle
import sys
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from coinglass_live_3058.ray_tracker import (
    MIN_WARMUP_DAYS,
    calc_rank_pct,
    posmed_z,
    MIN_RANK_PCT,
    MIN_LIQ_Z,
    MIN_DOM_RATIO,
    LOOKBACK_DAYS,
    MIN_AGE_DAYS,
)

CACHE_PATH = REPO_ROOT / "research" / "_hf_cache_407.pkl"
TARGET_JS = REPO_ROOT / "scripts" / "coinglass_legend_1d_naked_lines.js"
START_MARK = "// <PINNED_1D_START>"
END_MARK = "// <PINNED_1D_END>"

# Always prioritize all active CFT / BF32 / Majors assets
MUST_INCLUDE = {
    "BTC", "ETH", "BNB", "SOL", "XRP", "ADA", "DOGE", "TRX", "LTC", "LINK", "AVAX",
    "DOT", "NEAR", "UNI", "ATOM", "XLM", "ETC", "FIL", "ICP", "HBAR", "APT", "ARB",
    "OP", "SUI", "SEI", "INJ", "TIA", "VET", "ALGO", "AAVE", "TON", "BCH", "STX",
    "PEPE", "SHIB", "TAO", "WIF", "ONDO", "FET", "RENDER", "JUP", "PENGU", "TRUMP",
    "BZ", "CL", "NATGAS", "XAG", "XAU", "XPD", "XPT",
}


def _fetch_binance_closed_1d(sym: str) -> list[tuple[int, float, float, float]]:
    now_utc = int(datetime.datetime.now(tz=datetime.timezone.utc).timestamp())
    today_dk = now_utc - (now_utc % 86400)
    url = f"https://fapi.binance.com/fapi/v1/klines?symbol={sym}USDT&interval=1d&limit=10"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=6) as resp:
        rows = json.loads(resp.read().decode("utf-8"))
    out: list[tuple[int, float, float, float]] = []
    for k in rows:
        dk = int(int(k[0]) // 1000)
        if dk < today_dk:
            out.append((dk, float(k[2]), float(k[3]), float(k[4])))
    return out


def build_pinned_map(max_assets: int = 160) -> tuple[int, dict[str, Any]]:
    raw_d = pickle.load(open(CACHE_PATH, "rb"))["c4"]
    scored: list[tuple[str, float, dict[str, Any]]] = []
    for sym, v in raw_d.items():
        if not (isinstance(v, dict) and "ts" in v and len(v["ts"]) >= 60):
            continue
        qv24 = float(np.nanmedian(v["qvol24"][-24:])) if "qvol24" in v else 0.0
        prio = (1e15 if sym.upper() in MUST_INCLUDE else 0.0) + (qv24 if np.isfinite(qv24) else 0.0)
        scored.append((sym.upper(), prio, v))
    scored.sort(key=lambda x: -x[1])
    chosen = scored[:max_assets]

    now_utc = int(datetime.datetime.now(tz=datetime.timezone.utc).timestamp())
    today_dk = now_utc - (now_utc % 86400)
    pinned_as_of = today_dk - 86400  # latest completed UTC day

    built: dict[str, Any] = {}
    for sym, _prio, v in chosen:
        ts = v["ts"]
        dk_arr = (ts.astype(np.int64) // 86400) * 86400
        dm: dict[int, list[Any]] = {}
        for i in range(len(ts)):
            dk = int(dk_arr[i])
            r = dm.get(dk)
            if r is None:
                dm[dk] = [float(v["hi"][i]), float(v["lo"][i]), float(v["cl"][i]), max(0.0, float(v["llq"][i])), max(0.0, float(v["slq"][i])), 1]
            else:
                if v["hi"][i] > r[0]: r[0] = float(v["hi"][i])
                if v["lo"][i] < r[1]: r[1] = float(v["lo"][i])
                r[2] = float(v["cl"][i])
                r[3] += max(0.0, float(v["llq"][i]))
                r[4] += max(0.0, float(v["slq"][i]))
                r[5] += 1
        dks = sorted(k for k, r in dm.items() if r[5] >= 5 and k < today_dk)
        if len(dks) < MIN_WARMUP_DAYS + 2:
            continue

        dk_a = np.array(dks, dtype=np.int64)
        hi_a = np.array([dm[k][0] for k in dks], dtype=np.float64)
        lo_a = np.array([dm[k][1] for k in dks], dtype=np.float64)
        cl_a = np.array([dm[k][2] for k in dks], dtype=np.float64)
        raw_l = np.nan_to_num(np.array([dm[k][3] for k in dks], dtype=np.float64), nan=0.0)
        raw_s = np.nan_to_num(np.array([dm[k][4] for k in dks], dtype=np.float64), nan=0.0)
        y_l = np.log1p(np.maximum(0.0, raw_l))
        y_s = np.log1p(np.maximum(0.0, raw_s))

        res_lvls: list[dict[str, Any]] = []
        sup_lvls: list[dict[str, Any]] = []
        flip_res: list[dict[str, Any]] = []
        flip_sup: list[dict[str, Any]] = []

        for i in range(len(dks)):
            dk_i = int(dk_a[i])
            h_i, l_i, c_i = float(hi_a[i]), float(lo_a[i]), float(cl_a[i])
            flip_sup = [f for f in flip_sup if (i - f["brkIdx"]) <= 10 and c_i >= f["lvl"]]
            flip_res = [f for f in flip_res if (i - f["brkIdx"]) <= 10 and c_i <= f["lvl"]]

            nxt_r = []
            for o in res_lvls:
                if c_i <= o["lvl"]:
                    if h_i >= o["lvl"]:
                        o["tested"] = True
                    nxt_r.append(o)
                else:
                    flip_sup.append({"lvl": o["lvl"], "dk": dk_i, "brkIdx": i, "day": o["day"], "tested": False})
            res_lvls = nxt_r

            nxt_s = []
            for o in sup_lvls:
                if c_i >= o["lvl"]:
                    if l_i <= o["lvl"]:
                        o["tested"] = True
                    nxt_s.append(o)
                else:
                    flip_res.append({"lvl": o["lvl"], "dk": dk_i, "brkIdx": i, "day": o["day"], "tested": False})
            sup_lvls = nxt_s

            if (today_dk - dk_i) < MIN_AGE_DAYS * 86400:
                continue
            d_str = datetime.datetime.fromtimestamp(dk_i, tz=datetime.timezone.utc).strftime("%m-%d")
            if raw_l[i] > 0 and raw_l[i] >= raw_s[i] * MIN_DOM_RATIO:
                rk_l = calc_rank_pct(y_l, i, LOOKBACK_DAYS, MIN_WARMUP_DAYS)
                z_l = posmed_z(raw_l, i, LOOKBACK_DAYS, MIN_WARMUP_DAYS)
                if (np.isfinite(rk_l) and rk_l >= MIN_RANK_PCT) or (np.isfinite(z_l) and z_l >= MIN_LIQ_Z):
                    res_lvls.append({"lvl": h_i, "dk": dk_i, "day": d_str, "tested": False})
            if raw_s[i] > 0 and raw_s[i] >= raw_l[i] * MIN_DOM_RATIO:
                rk_s = calc_rank_pct(y_s, i, LOOKBACK_DAYS, MIN_WARMUP_DAYS)
                z_s = posmed_z(raw_s, i, LOOKBACK_DAYS, MIN_WARMUP_DAYS)
                if (np.isfinite(rk_s) and rk_s >= MIN_RANK_PCT) or (np.isfinite(z_s) and z_s >= MIN_LIQ_Z):
                    sup_lvls.append({"lvl": l_i, "dk": dk_i, "day": d_str, "tested": False})

        built[sym] = {
            "last_dk": int(dk_a[-1]),
            "last_cl": float(cl_a[-1]),
            "last_idx": len(dks) - 1,
            "res": res_lvls,
            "sup": sup_lvls,
            "fres": flip_res,
            "fsup": flip_sup,
        }

    # Live Binance UTC 1D close breach check for post-cache days
    crypto_syms = [s for s in built.keys() if s not in {"BZ", "CL", "NATGAS", "XAG", "XAU", "XPD", "XPT"}]

    def _work(s: str):
        try:
            return s, _fetch_binance_closed_1d(s)
        except Exception:
            return s, None

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        for s, rows in ex.map(_work, crypto_syms):
            if not rows:
                continue
            ent = built[s]
            ldk = ent["last_dk"]
            post = [r for r in rows if r[0] > ldk]
            if not post:
                continue
            for step_idx, (dk1, h1, l1, c1) in enumerate(sorted(post), start=ent["last_idx"] + 1):
                ent["last_cl"] = c1
                ent["last_dk"] = dk1
                ent["fres"] = [f for f in ent["fres"] if (step_idx - f["brkIdx"]) <= 10 and c1 <= f["lvl"]]
                ent["fsup"] = [f for f in ent["fsup"] if (step_idx - f["brkIdx"]) <= 10 and c1 >= f["lvl"]]
                nr = []
                for o in ent["res"]:
                    if c1 <= o["lvl"]:
                        if h1 >= o["lvl"]: o["tested"] = True
                        nr.append(o)
                    else:
                        ent["fsup"].append({"lvl": o["lvl"], "dk": dk1, "brkIdx": step_idx, "day": o["day"], "tested": False})
                ent["res"] = nr
                ns = []
                for o in ent["sup"]:
                    if c1 >= o["lvl"]:
                        if l1 <= o["lvl"]: o["tested"] = True
                        ns.append(o)
                    else:
                        ent["fres"].append({"lvl": o["lvl"], "dk": dk1, "brkIdx": step_idx, "day": o["day"], "tested": False})
                ent["sup"] = ns
            if dk1 > pinned_as_of:
                pinned_as_of = dk1

    # Serialize ultra-compact per-symbol entries (keep nearest 6 R, 6 S, 3 FR, 3 FS)
    out: dict[str, Any] = {}
    for sym, ent in sorted(built.items()):
        cl_ref = ent["last_cl"]
        res_s = sorted(ent["res"], key=lambda o: abs(o["lvl"] - cl_ref))[:6]
        sup_s = sorted(ent["sup"], key=lambda o: abs(o["lvl"] - cl_ref))[:6]
        fr_s = sorted(ent["fres"], key=lambda o: abs(o["lvl"] - cl_ref))[:3]
        fs_s = sorted(ent["fsup"], key=lambda o: abs(o["lvl"] - cl_ref))[:3]
        out[sym] = {
            "c": round(cl_ref, 6),
            "r": [[round(o["lvl"], 6), o["dk"], o["day"], int(o["tested"])] for o in res_s],
            "s": [[round(o["lvl"], 6), o["dk"], o["day"], int(o["tested"])] for o in sup_s],
            "fr": [[round(o["lvl"], 6), o["dk"], o["day"]] for o in fr_s],
            "fs": [[round(o["lvl"], 6), o["dk"], o["day"]] for o in fs_s],
        }
    return pinned_as_of, out


def main() -> None:
    as_of_dk, pinned = build_pinned_map(max_assets=120)
    block = (
        f"{START_MARK}\n"
        f"const PINNED_AS_OF_DAY = {as_of_dk}\n"
        f"const PINNED_1D = {json.dumps(pinned, separators=(',', ':'))}\n"
        f"{END_MARK}"
    )
    txt = TARGET_JS.read_text(encoding="utf-8")
    if START_MARK not in txt or END_MARK not in txt:
        raise SystemExit(f"Markers {START_MARK} / {END_MARK} not found in {TARGET_JS}")
    pre = txt.split(START_MARK)[0]
    post = txt.split(END_MARK)[1]
    TARGET_JS.write_text(pre + block + post, encoding="utf-8")
    print(f"Synced {len(pinned)} symbols (as_of={datetime.datetime.fromtimestamp(as_of_dk, tz=datetime.timezone.utc).strftime('%Y-%m-%d')}) -> total JS bytes={TARGET_JS.stat().st_size}")


if __name__ == "__main__":
    main()
