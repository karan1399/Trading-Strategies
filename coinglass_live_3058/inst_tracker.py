"""Read-only Hyperliquid L1 Institutional & Protocol Vault Live Order/Position Tracker.

Honest scope boundary:
- CEX/CME/FX venues (Binance, CME, MT5) publish anonymous L2/L3 books only; named banks/hedge funds
  cannot be seen live by name (CFTC COT is weekly anonymous; SEC 13F is quarterly 45-day lag).
- Hyperliquid operates a fully on-chain CLOB where every wallet's positions, liquidation prices,
  and live resting limit/trigger orders are public via zero-key POST https://api.hyperliquid.xyz/info.
- Labels marked REPORTED_MM / REPORTED_FUND come from public on-chain attribution reports
  (NOT self-signed legal identity). Market makers typically hedge deltas off-chain on CEX/CME.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

HL_INFO_URL = "https://api.hyperliquid.xyz/info"
DEFAULT_CUSTOM_WALLETS = Path(__file__).resolve().parent / "data" / "runtime" / "inst_wallets.json"
DEFAULT_POLL_SEC = 60.0
DEFAULT_HTTP_TIMEOUT = 6.0

ANONYMITY_NOTICE = (
    "Binance / CME / FX order books are strictly anonymous — Wall Street banks (GS, JPM, Citadel, Jane Street) "
    "cannot be viewed live by name (CFTC COT is weekly anonymous; SEC 13F is quarterly with a 45-day lag). "
    "Rows below are live Hyperliquid public L1 orders/positions for publicly attributed wallets and protocol vaults. "
    "Market makers hedge off-chain, so directional perp exposure on Hyperliquid is not a pure standalone bet."
)

DEFAULT_WALLETS: tuple[dict[str, str], ...] = (
    {
        "name": "Wintermute",
        "address": "0xecb63caa47c7c4e77f60f1ce858cf28dc2b82b00",
        "tier": "REPORTED_MM",
        "source": "Public Hyperdash / Arkham / crypto.news attribution",
        "note": "Algorithmic market maker; likely hedged across Binance/CME/Deribit.",
    },
    {
        "name": "Abraxas Capital",
        "address": "0xb83de012dba672c76a7dbbbf3e459cb59d7d6e36",
        "tier": "REPORTED_FUND",
        "source": "Public Arkham / Nansen attribution",
        "note": "Historically ran market-neutral/short books on Hyperliquid; shows FLAT when unwound.",
    },
)
HLP_PARENT_VAULT = "0xdfc24b077bc1425ad1dea75bcb6f8158e10df303"


def _default_hl_post(payload: dict[str, Any], timeout: float = DEFAULT_HTTP_TIMEOUT) -> Any:
    req = urllib.request.Request(
        HL_INFO_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "cg3058-inst-tracker/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _safe_float(v: Any, default: float = 0.0) -> float:
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _norm_coin(coin: str) -> str:
    c = str(coin or "").upper().strip()
    if c.endswith("USDT") and len(c) > 4:
        c = c[:-4]
    elif c.endswith("USD") and len(c) > 3 and c not in ("XAUUSD", "XAGUSD"):
        c = c[:-3]
    return c


class HyperliquidInstTracker:
    """Thread-safe, fail-soft poller for publicly attributed Hyperliquid institutional wallets."""

    def __init__(
        self,
        *,
        custom_wallets_path: Path | None = None,
        post_fn: Callable[[dict[str, Any]], Any] | None = None,
        poll_sec: float = DEFAULT_POLL_SEC,
        max_hlp_children: int = 3,
    ) -> None:
        self._custom_path = custom_wallets_path if custom_wallets_path is not None else DEFAULT_CUSTOM_WALLETS
        self._post = post_fn or _default_hl_post
        self._poll_sec = max(15.0, float(poll_sec))
        self._max_hlp_children = max(0, int(max_hlp_children))
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._snapshot: dict[str, Any] = {
            "ok": False,
            "ready": False,
            "updated_utc": None,
            "updated_ts": 0,
            "wallets": [],
            "positions": [],
            "open_orders": [],
            "total_positions": 0,
            "total_open_orders": 0,
            "error": None,
            "anonymity_notice": ANONYMITY_NOTICE,
        }

    def _load_wallet_registry(self) -> list[dict[str, str]]:
        out = [dict(w) for w in DEFAULT_WALLETS]
        seen = {w["address"].lower() for w in out}
        if self._custom_path and self._custom_path.is_file():
            try:
                raw = json.loads(self._custom_path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    for item in raw:
                        if not isinstance(item, dict):
                            continue
                        addr = str(item.get("address") or "").strip().lower()
                        name = str(item.get("name") or "").strip()
                        if not (addr.startswith("0x") and len(addr) == 42 and name) or addr in seen:
                            continue
                        seen.add(addr)
                        out.append({
                            "name": name[:48],
                            "address": addr,
                            "tier": str(item.get("tier") or "CUSTOM")[:24],
                            "source": str(item.get("source") or "User inst_wallets.json")[:80],
                            "note": str(item.get("note") or "Custom user-tracked Hyperliquid address.")[:160],
                        })
            except Exception:
                pass
        return out

    def refresh_once(self) -> dict[str, Any]:
        wallets_cfg = self._load_wallet_registry()
        # Dynamically discover active HLP protocol strategy child vaults
        hlp_err: str | None = None
        if self._max_hlp_children > 0:
            try:
                vd = self._post({"type": "vaultDetails", "vaultAddress": HLP_PARENT_VAULT})
                rel = (vd or {}).get("relationship") or {}
                children = ((rel.get("data") or {}).get("childAddresses") or []) if isinstance(rel, dict) else []
                seen_a = {w["address"].lower() for w in wallets_cfg}
                added = 0
                for ch in children:
                    addr = str(ch or "").strip().lower()
                    if not (addr.startswith("0x") and len(addr) == 42) or addr in seen_a:
                        continue
                    # Probe quickly; keep only active non-empty strategy vaults up to max_hlp_children
                    wallets_cfg.append({
                        "name": f"HLP Strategy ({addr[:6]}…{addr[-4:]})",
                        "address": addr,
                        "tier": "PROTOCOL_VAULT",
                        "source": "Hyperliquid on-chain vaultDetails (HLP parent)",
                        "note": "Protocol market-making & liquidation-backstop child vault.",
                        "_probe_only_if_active": "1",
                    })
                    seen_a.add(addr)
                    added += 1
                    if added >= self._max_hlp_children + 2:
                        break
            except Exception as exc:
                hlp_err = f"HLP vault discovery: {type(exc).__name__}"

        wallet_rows: list[dict[str, Any]] = []
        all_pos: list[dict[str, Any]] = []
        all_ords: list[dict[str, Any]] = []
        errs: list[str] = [hlp_err] if hlp_err else []
        hlp_kept = 0

        for w in wallets_cfg:
            addr = w["address"]
            probe_flag = w.get("_probe_only_if_active") == "1"
            if probe_flag and hlp_kept >= self._max_hlp_children:
                continue
            try:
                st = self._post({"type": "clearinghouseState", "user": addr}) or {}
                ap = st.get("assetPositions") or []
                acct_val = _safe_float((st.get("marginSummary") or {}).get("accountValue"))
                if probe_flag and not ap:
                    continue
                if probe_flag:
                    hlp_kept += 1
                oo = self._post({"type": "frontendOpenOrders", "user": addr}) or []
                if not isinstance(oo, list):
                    oo = []

                pos_n = 0
                for item in ap:
                    pos = (item or {}).get("position") or {}
                    szi = _safe_float(pos.get("szi"))
                    if abs(szi) <= 1e-12:
                        continue
                    pos_n += 1
                    ent = _safe_float(pos.get("entryPx"))
                    notional = _safe_float(pos.get("positionValue"), abs(szi) * ent)
                    liq_raw = pos.get("liquidationPx")
                    liq_px = _safe_float(liq_raw, 0.0) if liq_raw not in (None, "") else None
                    lev_obj = pos.get("leverage") or {}
                    lev_v = _safe_float(lev_obj.get("value"), 0.0) if isinstance(lev_obj, dict) else 0.0
                    all_pos.append({
                        "entity": w["name"],
                        "tier": w["tier"],
                        "address": addr,
                        "coin": str(pos.get("coin") or "").upper(),
                        "side": "LONG" if szi > 0 else "SHORT",
                        "size": round(abs(szi), 6),
                        "notional_usd": round(abs(notional), 2),
                        "entry_px": round(ent, 6),
                        "liq_px": round(liq_px, 6) if liq_px and liq_px > 0 else None,
                        "upnl_usd": round(_safe_float(pos.get("unrealizedPnl")), 2),
                        "leverage": round(lev_v, 1) if lev_v > 0 else None,
                    })

                ord_n = 0
                for o in oo:
                    if not isinstance(o, dict):
                        continue
                    sz = _safe_float(o.get("sz"))
                    px = _safe_float(o.get("limitPx"))
                    if sz <= 0.0 or px <= 0.0:
                        continue
                    ord_n += 1
                    raw_side = str(o.get("side") or "").upper()
                    all_ords.append({
                        "entity": w["name"],
                        "tier": w["tier"],
                        "address": addr,
                        "coin": str(o.get("coin") or "").upper(),
                        "side": "BUY" if raw_side == "B" else ("SELL" if raw_side == "A" else raw_side),
                        "limit_px": round(px, 6),
                        "size": round(sz, 6),
                        "notional_usd": round(sz * px, 2),
                        "order_type": str(o.get("orderType") or "Limit"),
                        "reduce_only": bool(o.get("reduceOnly", False)),
                        "trigger_px": round(_safe_float(o.get("triggerPx")), 6) if o.get("triggerPx") else None,
                    })

                status = "ACTIVE" if (pos_n > 0 or ord_n > 0) else ("FLAT" if acct_val >= 0 else "UNKNOWN")
                wallet_rows.append({
                    "name": w["name"],
                    "address": addr,
                    "tier": w["tier"],
                    "source": w["source"],
                    "note": w["note"],
                    "status": status,
                    "account_value_usd": round(acct_val, 2),
                    "positions_count": pos_n,
                    "open_orders_count": ord_n,
                })
            except Exception as exc:
                errs.append(f"{w['name']}: {type(exc).__name__}")
                wallet_rows.append({
                    "name": w["name"],
                    "address": addr,
                    "tier": w["tier"],
                    "source": w["source"],
                    "note": w["note"],
                    "status": "ERROR",
                    "account_value_usd": None,
                    "positions_count": 0,
                    "open_orders_count": 0,
                    "error": type(exc).__name__,
                })

        all_pos.sort(key=lambda r: abs(float(r.get("notional_usd") or 0.0)), reverse=True)
        all_ords.sort(key=lambda r: float(r.get("notional_usd") or 0.0), reverse=True)
        now_i = int(time.time())
        snap = {
            "ok": bool(wallet_rows) and any(w["status"] != "ERROR" for w in wallet_rows),
            "ready": True,
            "updated_utc": datetime.fromtimestamp(now_i, tz=timezone.utc).isoformat(),
            "updated_ts": now_i,
            "wallets": wallet_rows,
            "positions": all_pos,
            "open_orders": all_ords,
            "total_positions": len(all_pos),
            "total_open_orders": len(all_ords),
            "error": "; ".join(errs) if errs else None,
            "anonymity_notice": ANONYMITY_NOTICE,
        }
        with self._lock:
            # Keep previous good snapshot if every wallet failed transiently
            if snap["ok"] or not self._snapshot.get("ready"):
                self._snapshot = snap
            else:
                self._snapshot["error"] = snap["error"]
            return dict(self._snapshot)

    def payload(self, *, coin: str = "", limit: int = 120) -> dict[str, Any]:
        c_norm = _norm_coin(coin)
        lim = max(10, min(500, int(limit or 120)))
        with self._lock:
            s = dict(self._snapshot)
            pos = list(s.get("positions") or [])
            ords = list(s.get("open_orders") or [])
        if c_norm:
            pos = [p for p in pos if _norm_coin(p.get("coin", "")) == c_norm]
            ords = [o for o in ords if _norm_coin(o.get("coin", "")) == c_norm]
        s["coin_filter"] = c_norm or None
        s["positions"] = pos[:lim]
        s["open_orders"] = ords[:lim]
        s["filtered_positions"] = len(pos)
        s["filtered_open_orders"] = len(ords)
        return s

    def request_refresh(self) -> None:
        self._wake.set()

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.refresh_once()
            except Exception:
                pass
            self._wake.wait(timeout=self._poll_sec)
            self._wake.clear()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_loop, name="hl-inst-tracker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
