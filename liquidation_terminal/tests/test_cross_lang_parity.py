"""Cross-language (Python <-> TypeScript) parity gates for the Z2 engine.

The committed golden fixture `fixtures/cross_lang_parity_z2.json` carries the
deterministic history SPEC (both harnesses regenerate the identical 700-bar
long/short liquidation histories from it), the 4 liq-Z mode cases with expected
z values derived from the PYTHON reference implementations, and the
gap-through-SL bracket cases. Any drift in either language's scoring/bracket
maths fails its harness here with zero tolerated field divergences.
"""
from __future__ import annotations

import json
from pathlib import Path

from liquidation_terminal.engine.liq_z2_tracker import evaluate_bar_bracket_progression
from liquidation_terminal.engine.z2_scores import posmed_log1p_z, win90_log1p_z

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "cross_lang_parity_z2.json"
STATUS_MAP = {"SL_HIT": "SL", "SUDO_TP_HIT": "SUDO_TP", "FULL_TP_HIT": "TP", "": "RUNNING"}


def _load() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _history(spec: dict) -> list[float]:
    """Regenerate the deterministic history: base + (i % cycleLen) * cycleStep, plus spikeAdd when i % spikeEvery == spikeOffset."""
    n = int(spec["n"])
    base = float(spec["base"])
    cycle_len = int(spec["cycleLen"])
    cycle_step = float(spec["cycleStep"])
    spike_every = int(spec["spikeEvery"])
    spike_offset = int(spec["spikeOffset"])
    spike_add = float(spec["spikeAdd"])
    return [
        base + (i % cycle_len) * cycle_step + (spike_add if i % spike_every == spike_offset else 0.0)
        for i in range(n)
    ]


def _python_mode_z(mode: str, hist_l: list[float], hist_s: list[float], cur_l: float, cur_s: float) -> tuple[float, float]:
    if mode == "w96_win90":
        return win90_log1p_z(hist_l, cur_l), win90_log1p_z(hist_s, cur_s)
    if mode == "dual_unwin":
        zl = max(posmed_log1p_z(hist_l, cur_l, win=288), posmed_log1p_z(hist_l, cur_l, win=672))
        zs = max(posmed_log1p_z(hist_s, cur_s, win=288), posmed_log1p_z(hist_s, cur_s, win=672))
        return zl, zs
    win = 288 if mode == "w288_unwin" else 672
    return posmed_log1p_z(hist_l, cur_l, win=win), posmed_log1p_z(hist_s, cur_s, win=win)


def test_cross_lang_parity_all_four_liq_z_modes_match_python_reference() -> None:
    fx = _load()
    hl = _history(fx["history_spec"]["long"])
    hs = _history(fx["history_spec"]["short"])
    assert len(hl) == len(hs) == 700
    assert hl[0] == 2200.0 and hl[37] == 2760.0 and hs[5] == 3350.0 and hs[46] == 3590.0
    divergences: list[str] = []
    for case in fx["liq_z_cases"]:
        n = int(case["nHist"])
        zl, zs = _python_mode_z(case["mode"], hl[:n], hs[:n], float(case["currentLong"]), float(case["currentShort"]))
        if round(zl, 10) != case["expected"]["zLong"]:
            divergences.append(f"{case['mode']}.zLong: python={round(zl, 10)} fixture={case['expected']['zLong']}")
        if round(zs, 10) != case["expected"]["zShort"]:
            divergences.append(f"{case['mode']}.zShort: python={round(zs, 10)} fixture={case['expected']['zShort']}")
    assert divergences == [], "Python liq-Z mode divergences:\n" + "\n".join(divergences)


def test_cross_lang_parity_gap_through_sl_bracket_matches_python_reference() -> None:
    fx = _load()
    divergences: list[str] = []
    for case in fx["gap_through_sl"]:
        res = evaluate_bar_bracket_progression(
            side=case["side"],
            entry_px=float(case["entry"]),
            sl_px=float(case["sl"]),
            tp_px=float(case["tp"]),
            candles=case["bars"],
            start_after_bar_ts=int(case["confirmBarAt"]),
            now_ts=int(case["cutoff"]),
            sudo_tp_r=1.25,
        )
        got = {
            "tradeStatus": STATUS_MAP[str(res.get("exit_reason") or "")],
            "exitPrice": round(float(res["exit_price"]), 10) if res.get("exit_price") is not None else None,
            "realizedR": round(float(res["realized_r"]), 10) if res.get("realized_r") is not None else None,
            "maxR": round(float(res["max_r"]), 10),
            "maeR": round(float(res["mae_r"]), 10),
            "sudoTpHit": bool(res["sudo_tp_hit"]),
        }
        for field, expected in case["expected"].items():
            if got[field] != expected:
                divergences.append(f"{case['name']}.{field}: python={got[field]!r} fixture={expected!r}")
    assert divergences == [], "Python gap-through-SL divergences:\n" + "\n".join(divergences)
