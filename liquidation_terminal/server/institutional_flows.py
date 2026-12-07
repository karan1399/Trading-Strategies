"""Read-only, evidence-scoped Bitcoin address monitoring. Never infers trades.

Provider: mempool.space Esplora API. No keys, scraping, user-supplied URLs,
remote labels, private portfolios, or execution APIs. Success cached for 60s;
failed probes cooled for 15s; previous success remains explicitly stale.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
import re
import socket
import threading
import time
from urllib import request

from liquidation_terminal.server.cache import TTLCache

REGISTRY_PATH = Path(__file__).resolve().parents[1] / "research/institutional_registry.json"
API = "https://mempool.space/api"
ESPLORA_APIS = (
    API,
    "https://blockstream.info/api",
    "https://mempool.emzy.de/api",
)
MAX_MONEY = 21_000_000 * 100_000_000
_SUCCESS = TTLCache(max_items=8, wait_timeout_s=22)
_PROBES = TTLCache(max_items=8, wait_timeout_s=20)
_ORIG_INST_URLOPEN = request.urlopen
_BASE_LOCK = threading.Lock()
_BASE_COOLDOWN: dict[str, float] = {}


def registry() -> dict:
    return {"ok": True, **json.loads(REGISTRY_PATH.read_text())}


def _fast_open(url: str, timeout: float = 3.0) -> bytes:
    """Bounded Esplora HTTP fetch capping IPv4/multi-address connect retries so stalled mirrors fail fast."""
    from urllib.parse import urlparse
    import http.client
    import ssl

    parsed = urlparse(url)
    host = parsed.hostname or ""
    port = parsed.port or 443
    req_path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    if not infos:
        infos = socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
    sock = None
    last_exc: Exception | None = None
    for family, stype, proto, _, addr in infos[:2]:
        try:
            s = socket.socket(family, stype, proto)
            s.settimeout(timeout)
            s.connect(addr)
            sock = s
            break
        except Exception as exc:
            last_exc = exc
            try:
                s.close()
            except Exception:
                pass
    if sock is None:
        raise last_exc or OSError(f"Unable to connect to {host}")
    ctx = ssl.create_default_context()
    conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
    conn.sock = ctx.wrap_socket(sock, server_hostname=host)
    try:
        conn.request("GET", req_path, headers={"User-Agent": "TradingStrategies-ReadOnly/1.0", "Accept": "application/json", "Connection": "close"})
        resp = conn.getresponse()
        if resp.status >= 400:
            raise OSError(f"HTTP {resp.status} from {host}")
        raw = resp.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError("Chain response exceeds size limit")
        return raw
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _json(path: str):
    from liquidation_terminal.server.inhouse_liq_engine import _ORIG_ENG_URLOPEN, is_outbound_exchange_reachable
    if request.urlopen is _ORIG_ENG_URLOPEN and not is_outbound_exchange_reachable():
        raise OSError("Outbound chain API unreachable from container")
    last_err: Exception | None = None
    all_bases = (API, *[b for b in ESPLORA_APIS if b != API])
    now = time.time()
    if request.urlopen is not _ORIG_INST_URLOPEN:
        bases = list(all_bases)
    else:
        with _BASE_LOCK:
            ready = [b for b in all_bases if now >= _BASE_COOLDOWN.get(b, 0.0)]
            cooled = [b for b in all_bases if now < _BASE_COOLDOWN.get(b, 0.0)]
        bases = ready + cooled
    for base in bases:
        try:
            if request.urlopen is _ORIG_INST_URLOPEN:
                raw = _fast_open(base + path, timeout=3.0)
                return json.loads(raw)
            req = request.Request(
                base + path,
                headers={"User-Agent": "TradingStrategies-ReadOnly/1.0", "Accept": "application/json"},
            )
            with request.urlopen(req, timeout=5) as response:
                raw = response.read(2_000_001)
                if len(raw) > 2_000_000:
                    raise ValueError("Chain response exceeds size limit")
                return json.loads(raw)
        except Exception as err:
            if request.urlopen is _ORIG_INST_URLOPEN:
                with _BASE_LOCK:
                    _BASE_COOLDOWN[base] = time.time() + 180.0
            last_err = err
            continue
    assert last_err is not None
    raise last_err


def _integer(value, name: str, maximum: int = MAX_MONEY) -> int:
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError(f"Invalid chain integer: {name}")
    return value


def _stats(raw: dict, address: str) -> dict:
    if not isinstance(raw, dict) or raw.get("address") != address:
        raise ValueError("Address response mismatch")
    result = {}
    for key in ("chain_stats", "mempool_stats"):
        item = raw[key]
        funded = _integer(item["funded_txo_sum"], "funded_txo_sum", MAX_MONEY * 1_000_000)
        spent = _integer(item["spent_txo_sum"], "spent_txo_sum", MAX_MONEY * 1_000_000)
        balance = funded - spent
        if key == "chain_stats" and not 0 <= balance <= MAX_MONEY:
            raise ValueError("Invalid confirmed balance")
        if abs(balance) > MAX_MONEY:
            raise ValueError("Invalid mempool delta")
        result[key] = {"balanceSats": balance, "txCount": _integer(item["tx_count"], "tx_count")}
    return result


def _transaction(tx: dict, address: str, tip: int, now: int) -> dict:
    txid = tx["txid"]
    if not isinstance(txid, str) or not re.fullmatch(r"[0-9a-f]{64}", txid):
        raise ValueError("Invalid Bitcoin transaction ID")
    inputs, outputs = tx["vin"], tx["vout"]
    if not isinstance(inputs, list) or not inputs or not isinstance(outputs, list) or not outputs:
        raise ValueError("Invalid transaction inputs/outputs")
    incoming = outgoing = total_inputs = total_outputs = 0
    coinbase = len(inputs) == 1 and inputs[0].get("is_coinbase") is True
    for item in inputs:
        if coinbase:
            break
        prev = item["prevout"]
        value = _integer(prev["value"], "input value")
        total_inputs += value
        if prev.get("scriptpubkey_address") == address:
            outgoing += value
    for item in outputs:
        value = _integer(item["value"], "output value")
        total_outputs += value
        if item.get("scriptpubkey_address") == address:
            incoming += value
    if not (incoming or outgoing):
        raise ValueError("Provider returned unrelated transaction")
    fee = _integer(tx["fee"], "fee")
    if not coinbase and total_inputs - total_outputs != fee:
        raise ValueError("Transaction fee does not reconcile")
    if total_inputs > MAX_MONEY or total_outputs > MAX_MONEY:
        raise ValueError("Invalid transaction totals")
    status = tx["status"]
    if type(status.get("confirmed")) is not bool:
        raise ValueError("Missing confirmation status")
    height = stamp = None
    confirmations = 0
    if status["confirmed"]:
        height = _integer(status["block_height"], "block height", tip)
        stamp = _integer(status["block_time"], "block time", now + 7200)
        confirmations = tip - height + 1
    direction = "outflow" if outgoing else "inflow"
    if outgoing and outgoing != total_inputs:
        direction = "mixed-input-transfer"  # Other inputs defeat economic attribution.
    # A transaction spending only this address back to itself (minus fee).
    if outgoing and outgoing == total_inputs and incoming == total_outputs:
        direction = "self-transfer"
    net = incoming - outgoing  # Includes fees if watched UTXOs are spent.
    return {"txid": txid, "direction": direction, "netSats": net,
            "receivedSats": incoming, "spentSats": outgoing, "transactionFeeSats": fee,
            "feeAttributable": outgoing == total_inputs and not coinbase,
            "confirmed": status["confirmed"], "confirmations": confirmations,
            "blockHeight": height, "blockTime": stamp, "tradeInference": "unknown",
            "explorerUrl": f"https://mempool.space/tx/{txid}"}


def _snapshot(entry: dict) -> dict:
    address = entry["address"]
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            stat_job = pool.submit(_json, f"/address/{address}")
            tx_job = pool.submit(_json, f"/address/{address}/txs")
            tip_job = pool.submit(_json, "/blocks")
            raw, txs, blocks = stat_job.result(), tx_job.result(), tip_job.result()
    except Exception:
        from liquidation_terminal.server.inhouse_liq_engine import _ORIG_ENG_URLOPEN
        if request.urlopen is _ORIG_ENG_URLOPEN:
            from liquidation_terminal.server.client_bridge_cache import get_bridge_institutional_raw
            b_inst = get_bridge_institutional_raw(entry["id"])
            if b_inst:
                raw, txs, blocks = b_inst["address"], b_inst["txs"], b_inst["blocks"]
            else:
                raise
        else:
            raise
    now = int(time.time())
    stats = _stats(raw, address)
    if not isinstance(blocks, list) or not blocks:
        raise ValueError("Missing chain tip")
    tip = _integer(blocks[0]["height"], "tip height", 10_000_000)
    tip_time = _integer(blocks[0]["timestamp"], "tip timestamp", now + 7200)
    # Bitcoin can genuinely go >2h without a block: report degraded, not invented freshness.
    lagged = now - tip_time > 7200
    if not isinstance(txs, list) or len(txs) > 100:
        raise ValueError("Invalid address transaction list")
    if not txs and (stats["chain_stats"]["txCount"] or stats["mempool_stats"]["txCount"]):
        raise ValueError("Transaction history missing for non-empty address")
    events = [_transaction(tx, address, tip, now) for tx in txs]
    if len({e["txid"] for e in events}) != len(events):
        raise ValueError("Duplicate transactions returned")
    return {"ok": True, "available": True, "id": entry["id"], "address": address,
            "provider": "mempool.space / Esplora", "observedAt": now,
            "tipHeight": tip, "tipTime": tip_time, "degraded": lagged,
            "reason": "Chain tip older than two hours" if lagged else None,
            "confirmedBalanceSats": stats["chain_stats"]["balanceSats"],
            "mempoolDeltaSats": stats["mempool_stats"]["balanceSats"],
            "confirmedTxCount": stats["chain_stats"]["txCount"],
            "events": events, "historyComplete": False,
            "historyScope": "Provider-limited recent transactions (up to 25 confirmed plus mempool); not a time-window total. No pagination or persistent archive. Snapshot requests are not atomic; mempool/reorg changes may race.",
            "tradeInference": "unknown", "netIncludesFees": True}


def monitor(identifier: str) -> dict:
    entry = next((e for e in registry()["entries"] if e["id"] == identifier), None)
    if entry is None or not entry["monitor"] or entry["chain"] != "bitcoin":
        raise ValueError("Unknown or non-monitorable institutional address")

    def probe():
        try:
            return {"snapshot": _snapshot(entry)}
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}

    def build():
        result = _PROBES.get_or_build((identifier,), 15, probe)
        if "error" in result:
            raise RuntimeError(result["error"])
        return result["snapshot"]

    try:
        return deepcopy(_SUCCESS.get_or_build((identifier,), 60, build))
    except Exception as exc:
        return {"ok": False, "available": False, "id": identifier, "address": entry["address"],
                "provider": "mempool.space / Esplora", "attemptedAt": int(time.time()),
                "error": f"Chain data unavailable — {str(exc)[:350]}",
                "confirmedBalanceSats": None, "mempoolDeltaSats": None, "events": None,
                "tradeInference": "unknown"}
