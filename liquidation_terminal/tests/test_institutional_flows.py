"""Offline synthetic parser / HTTP boundary tests, NOT live wallet evidence."""
from copy import deepcopy
import time

import pytest

from liquidation_terminal.server import institutional_flows as flows
from liquidation_terminal.server.cache import TTLCache

ADDRESS = flows.registry()["entries"][0]["address"]
OTHER = "fixture-unwatched-address"


def tx(in_value=10000, out_value=9000, own_input=True, own_output=False, confirmed=True):
    return {"txid": "a" * 64, "fee": in_value - out_value,
            "vin": [{"prevout": {"value": in_value, "scriptpubkey_address": ADDRESS if own_input else OTHER}}],
            "vout": [{"value": out_value, "scriptpubkey_address": ADDRESS if own_output else OTHER}],
            "status": {"confirmed": confirmed, "block_height": 90, "block_time": 100}}


def stats():
    return {"address": ADDRESS,
            "chain_stats": {"funded_txo_sum": 10000, "spent_txo_sum": 3000, "tx_count": 1},
            "mempool_stats": {"funded_txo_sum": 100, "spent_txo_sum": 200, "tx_count": 1}}


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch):
    monkeypatch.setattr(flows, "_SUCCESS", TTLCache())
    monkeypatch.setattr(flows, "_PROBES", TTLCache())


def test_registry_provenance_and_scope():
    catalog = flows.registry()
    assert len(catalog["entries"]) == 4
    assert len({e["id"] for e in catalog["entries"]}) == 4
    for entry in catalog["entries"]:
        assert entry["address"] and entry["coverage"] and entry["evidence"]
        assert all(e["url"].startswith("https://") and e["claim"] and e["reviewedAt"] for e in entry["evidence"])
    assert catalog["entries"][0]["attribution"] == "third-party-attributed"
    assert "not BlackRock corporate treasury" in catalog["entries"][0]["role"]
    assert catalog["entries"][3]["monitor"] is False


@pytest.mark.parametrize("identifier", ["", "https://evil.test", "../../etc/passwd", "blackrock-buidl-ethereum", "tesla"])
def test_unknown_and_contract_ids_fail_before_network(monkeypatch, identifier):
    monkeypatch.setattr(flows, "_json", lambda path: pytest.fail("Must not fetch"))
    with pytest.raises(ValueError):
        flows.monitor(identifier)


def test_confirmed_balance_separate_from_negative_mempool_delta():
    parsed = flows._stats(stats(), ADDRESS)
    assert parsed["chain_stats"]["balanceSats"] == 7000
    assert parsed["mempool_stats"]["balanceSats"] == -100


@pytest.mark.parametrize("bad", [None, -1, 1.2, True, "100", float("nan"), float("inf")])
def test_invalid_chain_amounts_rejected(bad):
    sample = stats()
    sample["chain_stats"]["funded_txo_sum"] = bad
    with pytest.raises((ValueError, TypeError)):
        flows._stats(sample, ADDRESS)


def test_wrong_address_and_negative_confirmed_balance_rejected():
    with pytest.raises(ValueError):
        flows._stats(stats(), OTHER)
    sample = stats()
    sample["chain_stats"]["spent_txo_sum"] = 10001
    with pytest.raises(ValueError):
        flows._stats(sample, ADDRESS)


@pytest.mark.parametrize("own_input,own_output,direction,net", [(True, False, "outflow", -10000), (False, True, "inflow", 9000), (True, True, "self-transfer", -1000)])
def test_transfer_not_trade_and_fee_net(own_input, own_output, direction, net):
    event = flows._transaction(tx(own_input=own_input, own_output=own_output), ADDRESS, 100, 200)
    assert event["direction"] == direction and event["netSats"] == net
    assert event["tradeInference"] == "unknown" and event["confirmations"] == 11


def test_change_output_not_a_purchase():
    sample = tx()
    sample["vout"] = [{"value": 5000, "scriptpubkey_address": OTHER}, {"value": 4000, "scriptpubkey_address": ADDRESS}]
    event = flows._transaction(sample, ADDRESS, 100, 200)
    assert event["direction"] == "outflow" and event["netSats"] == -6000
    assert event["receivedSats"] == 4000 and event["tradeInference"] == "unknown"


def test_mixed_inputs_do_not_allocate_entire_fee_to_watched_address():
    sample = tx()
    sample["vin"].append({"prevout": {"value": 5000, "scriptpubkey_address": OTHER}})
    sample["fee"] += 5000
    event = flows._transaction(sample, ADDRESS, 100, 200)
    assert event["feeAttributable"] is False
    assert event["direction"] == "mixed-input-transfer"


def test_unconfirmed_and_coinbase():
    sample = tx(confirmed=False)
    event = flows._transaction(sample, ADDRESS, 100, 200)
    assert event["confirmations"] == 0 and event["blockHeight"] is None and event["blockTime"] is None
    sample = tx(in_value=9000, own_output=True)
    sample["vin"] = [{"is_coinbase": True}]
    assert flows._transaction(sample, ADDRESS, 100, 200)["direction"] == "inflow"


@pytest.mark.parametrize("mutation", [
    lambda t: t.update(txid="not-a-txid"), lambda t: t.update(fee=3), lambda t: t.update(vin=[]),
    lambda t: t["vout"][0].update(value=-1), lambda t: t["status"].update(confirmed=None),
    lambda t: t["status"].update(block_height=101), lambda t: t["status"].update(block_time=10000),
])
def test_invalid_transaction_rejected(mutation):
    sample = tx()
    mutation(sample)
    with pytest.raises((ValueError, KeyError, TypeError)):
        flows._transaction(sample, ADDRESS, 100, 200)


def test_unrelated_transaction_rejected():
    with pytest.raises(ValueError):
        flows._transaction(tx(own_input=False, own_output=False), ADDRESS, 100, 200)


def install_provider(monkeypatch, transactions=None, stamp=None):
    calls = []
    def provider(path):
        calls.append(path)
        if path == "/blocks":
            return [{"height": 100, "timestamp": stamp if stamp is not None else int(time.time())}]
        if path.endswith("/txs"):
            return transactions if transactions is not None else [tx()]
        return stats()
    monkeypatch.setattr(flows, "_json", provider)
    return calls


def test_full_snapshot_caches_and_does_not_mutate(monkeypatch):
    calls = install_provider(monkeypatch)
    result = flows.monitor("blackrock-ibit-btc")
    assert result["ok"] and result["available"] and not result["historyComplete"]
    assert result["confirmedBalanceSats"] == 7000 and result["mempoolDeltaSats"] == -100
    result["events"].clear()
    second = flows.monitor("blackrock-ibit-btc")
    assert len(calls) == 3 and len(second["events"]) == 1


def test_unavailable_is_null_and_failure_cools_down(monkeypatch):
    calls = []
    def fail(path):
        calls.append(path)
        raise OSError("offline fixture")
    monkeypatch.setattr(flows, "_json", fail)
    result = flows.monitor("blackrock-ibit-btc")
    assert result["ok"] is False and result["available"] is False
    assert result["confirmedBalanceSats"] is None and result["events"] is None
    assert "offline fixture" in result["error"]
    assert flows.monitor("blackrock-ibit-btc")["available"] is False
    assert len(calls) == 3  # Three parallel requests once, not repeated per UI refresh.


def test_prior_success_retained_as_stale_then_recovers(monkeypatch):
    install_provider(monkeypatch)
    original = flows.monitor("blackrock-ibit-btc")
    key = ("blackrock-ibit-btc",)
    flows._SUCCESS._data[key] = (time.time() - 1000, original)
    flows._PROBES._data.clear()
    monkeypatch.setattr(flows, "_json", lambda _: (_ for _ in ()).throw(OSError("offline")))
    stale = flows.monitor(key[0])
    assert stale["stale"] and stale["observedAt"] == original["observedAt"]
    assert "stale" not in original and flows._SUCCESS._data[key][0] < time.time() - 900
    flows._PROBES._data.clear()
    install_provider(monkeypatch)
    assert not flows.monitor(key[0]).get("stale")


@pytest.mark.parametrize("history", [[], [tx(), tx()]])
def test_missing_history_or_duplicate_history_is_not_success(monkeypatch, history):
    install_provider(monkeypatch, history)
    assert flows.monitor("blackrock-ibit-btc")["ok"] is False


def test_lagged_tip_is_degraded(monkeypatch):
    install_provider(monkeypatch, stamp=int(time.time()) - 7500)
    result = flows.monitor("blackrock-ibit-btc")
    assert result["available"] and result["degraded"] and "two hours" in result["reason"]
