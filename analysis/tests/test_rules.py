"""Setups, flags, the rules engine and ranking on synthetic charts, using the real YAML."""
from datetime import date

import numpy as np
import pandas as pd
import pytest
import yaml

from config import settings
from criteria.schema import Criteria, load as load_criteria
from pipeline import _rank, funnel, latest_session
from technicals import setups
from technicals.metrics import build_context, compute_metrics
from technicals.rules import evaluate
from tests.conftest import trend_series

CRITERIA, _ = load_criteria(settings.criteria_file)


def _today(df: pd.DataFrame) -> date:
    """The Saturday after the last bar, so the last week counts as complete."""
    last = df.index[-1].date()
    return last + pd.Timedelta(days=(5 - last.weekday()) % 7 or 7)


def _flat_bench(index) -> pd.DataFrame:
    return pd.DataFrame({"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 0}, index=index)


def _ctx(df):
    return build_context(df, _flat_bench(df.index), _today(df))


def breakout_chart() -> pd.DataFrame:
    """Uptrend for ~210 days, a ~60-day base capped near 150, then a breakout week on 3× volume."""
    up = trend_series(n=210, start=80, daily_pct=0.3, noise=0.3)
    scale = 145 / up["close"].iloc[-1]
    up[["open", "high", "low", "close"]] *= scale
    idx = pd.bdate_range(up.index[-1] + pd.Timedelta(days=1), periods=60)
    t = np.arange(60)
    base_close = 146 + 3 * np.sin(t / 3)          # oscillates 143–149, highs ~150
    base = pd.DataFrame({"open": np.r_[up["close"].iloc[-1], base_close[:-1]], "close": base_close}, index=idx)
    base["high"] = base[["open", "close"]].max(axis=1) + 1
    base["low"] = base[["open", "close"]].min(axis=1) - 1
    base["volume"] = 200_000
    bidx = pd.bdate_range(idx[-1] + pd.Timedelta(days=1), periods=5)
    closes = np.array([151, 154, 156, 157, 158.0])
    brk = pd.DataFrame({"open": np.r_[base_close[-1], closes[:-1]], "close": closes,
                        "high": closes + 0.5, "low": np.r_[base_close[-1], closes[:-1]] - 0.5,
                        "volume": 600_000}, index=bidx)
    return pd.concat([up, base, brk])[["open", "high", "low", "close", "volume"]]


def test_yaml_loads_and_every_rule_explains_itself():
    rules = CRITERIA.tradability + CRITERIA.trend + CRITERIA.setups.rules + CRITERIA.flags
    assert all(len(r.why) > 40 for r in rules)


def test_unknown_setup_or_pattern_is_rejected():
    raw = yaml.safe_load(settings.criteria_file.read_text())
    raw["setups"]["rules"][0]["id"] = "moon_shot"
    with pytest.raises(ValueError, match="Unknown setup"):
        Criteria.model_validate(raw)
    raw = yaml.safe_load(settings.criteria_file.read_text())
    raw["flags"][2]["params"]["reversal_patterns"] = ["dragon"]
    with pytest.raises(ValueError, match="unknown pattern"):
        Criteria.model_validate(raw)


def test_strong_uptrend_fails_the_reversal_context():
    """Near its highs, a stock has nothing to reverse: `corrected` fails."""
    df = trend_series(n=300, start=100, daily_pct=0.25, noise=0.4, volume=1_000_000)  # ~₹10+ Cr/day
    ctx = _ctx(df)
    ev = evaluate(CRITERIA, ctx, compute_metrics(ctx))
    gates = {r["id"]: r["status"] for r in ev.rules if r["layer"] in ("tradability", "trend")}
    assert gates["liquidity"] == "PASS" and gates["corrected"] == "FAIL", gates
    assert ev.failed_at == "trend"


def test_downtrend_is_rejected_at_trend_with_reasons():
    df = trend_series(n=300, start=300, daily_pct=-0.2, noise=0.4, volume=1_000_000)
    ctx = _ctx(df)
    ev = evaluate(CRITERIA, ctx, compute_metrics(ctx))
    assert ev.failed_at == "trend" and not ev.passed
    failed = [r for r in ev.rules if r["status"] == "FAIL"]
    assert any(r["id"] == "rs_turning" for r in failed)
    assert all("needs" in r["note"] for r in failed)


def test_short_history_is_na_and_never_passes():
    df = trend_series(n=120, start=100, daily_pct=0.3)
    ctx = _ctx(df)
    ev = evaluate(CRITERIA, ctx, compute_metrics(ctx))
    statuses = {r["id"]: r["status"] for r in ev.rules}
    assert statuses["history"] == "FAIL"
    assert statuses["corrected"] == "NA"
    assert ev.failed_at == "tradability"


def test_breakout_fires_on_volume_and_not_without_it():
    df = breakout_chart()
    sig = setups.breakout(_ctx(df), within_weeks=2, volume_multiple=1.5)
    assert sig.fired, sig.note
    quiet = df.copy()
    quiet["volume"] = 200_000
    assert not setups.breakout(_ctx(quiet), within_weeks=2, volume_multiple=1.5).fired


def test_accumulation_needs_volume_and_strong_close():
    df = breakout_chart()
    assert setups.accumulation(_ctx(df), volume_multiple=2.0).fired
    weak = df.copy()
    week_low = float(weak["low"].iloc[-5:].min())
    # Friday reverses: the week still closes up (above last week's close) but near its low.
    weak.iloc[-1, weak.columns.get_loc("close")] = week_low + 0.5
    weak.iloc[-1, weak.columns.get_loc("low")] = week_low
    assert not setups.accumulation(_ctx(weak), volume_multiple=2.0, min_close_position=0.5).fired


def test_overextended_flag():
    df = trend_series(n=300, start=100, daily_pct=0.8, noise=0.2)  # parabolic
    assert setups.overextended(_ctx(df), max_pct_above_sma50=25, max_rsi=80).fired


def test_gap_down_flag_only_when_unfilled():
    df = trend_series(n=260, start=100, daily_pct=0.1, noise=0.2)
    gapped = df.copy()
    i = len(df) - 5
    gapped.iloc[i:] = gapped.iloc[i:] * [0.9, 0.9, 0.9, 0.9, 1]  # 10% gap down that never recovers
    assert setups.gap_down(_ctx(gapped), min_gap_pct=5, within_days=10).fired
    assert not setups.gap_down(_ctx(df), min_gap_pct=5, within_days=10).fired


def test_rank_percentiles_and_funnel():
    class Ev:
        def __init__(self, fired):
            self.setups_fired, self.warns = fired, []
    rows = [{"failed_at": None, "metrics": {"rs_1m_vs_benchmark_pct": 30, "w_rsi14": 60}, "_ev": Ev(["breakout"])},
            {"failed_at": "trend", "metrics": {"rs_1m_vs_benchmark_pct": -10, "w_rsi14": 40}, "_ev": Ev([])},
            {"failed_at": "data", "metrics": {}, "_ev": None}]
    _rank(CRITERIA, rows)
    assert rows[0]["metrics"]["rs_percentile"] == 100.0 and rows[1]["metrics"]["rs_percentile"] == 0.0
    assert rows[0]["score"] == 2 + 4 + 1   # one setup, top RS, healthy weekly RSI
    assert funnel(rows) == {"universe": 3, "with_data": 2, "tradability": 2, "trend": 1, "setup": 1, "passed": 1}


def test_latest_session_skips_weekend():
    assert latest_session(date(2026, 10, 25)) == date(2026, 10, 23)  # Sunday -> Friday
    assert latest_session(date(2026, 10, 21)) == date(2026, 10, 21)


def _pullback_chart(from_above: bool) -> pd.DataFrame:
    """~250 bars ending in a 50-day-average touch, a quiet 5-day drift and a bullish engulfing bar.

    from_above=True: an uptrend dips down to the 50-day average (support).
    from_above=False: a downtrend rallies up to it and the engulfing bar closes below it.
    """
    df = trend_series(n=250, start=100, daily_pct=0.2 if from_above else -0.2, noise=0.2, volume=1_000_000)
    ma = float(df["close"].iloc[-60:-10].mean())  # roughly where the 50-day average sits
    tail = []
    level = ma * (1.01 if from_above else 0.97)
    for k in range(5):  # quiet drift towards the average
        tail.append((level + 0.5, level + 0.8, level - 0.2, level, 400_000))
    lo = ma * (1.0 if from_above else 0.96)
    tail.append((level, level + 0.1, lo, level - 0.6, 400_000))                 # bearish bar
    tail.append((level - 0.8, level + 1.2 if from_above else level - 0.1, level - 0.9,
                 level + 1.0 if from_above else level - 0.2, 900_000))          # bullish engulfing
    idx = pd.bdate_range(df.index[-1] + pd.Timedelta(days=1), periods=len(tail))
    extra = pd.DataFrame(tail, columns=["open", "high", "low", "close", "volume"], index=idx)
    return pd.concat([df, extra])


def test_pullback_needs_a_dip_from_above_not_a_rally_into_resistance():
    below = _pullback_chart(from_above=False)
    assert not setups.pullback_support(_ctx(below), tolerance_pct=5).fired


def _base_chart(depth_pct: float = 8.0, pp_volume: int = 900_000, last_close_pct: float = -1.0) -> pd.DataFrame:
    """Uptrend, a 30-day base `depth_pct` deep under a pivot of 150, then a 5-day trigger window.

    The base has down days on 500k volume. The last day is an up day closing
    `last_close_pct`% from the pivot on `pp_volume`.
    """
    up = trend_series(n=220, start=80, daily_pct=0.3, noise=0.3, volume=400_000)
    up[["open", "high", "low", "close"]] *= 145 / up["close"].iloc[-1]
    pivot, low = 150.0, 150.0 / (1 + depth_pct / 100)
    mid, amp = (pivot + low) / 2, (pivot - low) / 2 - 0.6
    t = np.arange(30)
    closes = mid + amp * np.sin(t / 2.5)
    opens = np.r_[up["close"].iloc[-1], closes[:-1]]
    base = pd.DataFrame({"open": opens, "close": closes}, index=pd.bdate_range(up.index[-1] + pd.Timedelta(days=1), periods=30))
    base["high"] = base[["open", "close"]].max(axis=1) + 0.5
    base["low"] = base[["open", "close"]].min(axis=1) - 0.5
    base.iloc[-1, base.columns.get_loc("high")] = pivot
    base["volume"] = np.where(base["close"] < base["open"], 500_000, 300_000)
    last = pivot * (1 + last_close_pct / 100)
    quiet = [last - 2.5, last - 2.2, last - 2.6, last - 2.3]
    rows = [(c + 0.2, c + 0.6, c - 0.6, c, 300_000) for c in quiet]
    rows.append((quiet[-1], last + 0.2, quiet[-1] - 0.2, last, pp_volume))
    idx = pd.bdate_range(base.index[-1] + pd.Timedelta(days=1), periods=5)
    trig = pd.DataFrame(rows, columns=["open", "high", "low", "close", "volume"], index=idx)
    return pd.concat([up, base, trig])[["open", "high", "low", "close", "volume"]]


def test_pocket_pivot_fires_near_a_shallow_base():
    sig = setups.base_pocket_pivot(_ctx(_base_chart()))
    assert sig.fired, sig.note
    assert sig.details["volume_x"] > 1 and sig.details["pivot"] == 150.0


def test_pocket_pivot_needs_volume_above_the_down_days():
    sig = setups.base_pocket_pivot(_ctx(_base_chart(pp_volume=450_000)))
    assert not sig.fired, sig.note


def test_pocket_pivot_rejects_deep_bases_and_extended_prices():
    assert not setups.base_pocket_pivot(_ctx(_base_chart(depth_pct=25))).fired
    extended = setups.base_pocket_pivot(_ctx(_base_chart(last_close_pct=10)))
    assert not extended.fired and "Not near the pivot" in extended.note


def test_required_setup_must_fire_even_if_others_do():
    raw = yaml.safe_load(settings.criteria_file.read_text())
    for gate in raw["tradability"] + raw["trend"]:   # look at layer C only
        gate["enabled"] = False
    ctx = _ctx(breakout_chart())   # breakout and accumulation fire, but no double bottom
    metrics = compute_metrics(ctx)
    ev = evaluate(Criteria.model_validate(raw), ctx, metrics)
    assert "breakout" in ev.setups_fired and "double_bottom_reversal" not in ev.setups_fired
    assert ev.failed_at == "setup"
    raw["setups"]["required"] = []                   # old behaviour: any one setup passes
    assert evaluate(Criteria.model_validate(raw), ctx, metrics).failed_at is None


def test_required_setup_must_be_an_enabled_rule():
    raw = yaml.safe_load(settings.criteria_file.read_text())
    raw["setups"]["required"] = ["breakout", "moon_shot"]
    with pytest.raises(ValueError, match="not enabled"):
        Criteria.model_validate(raw)


def _double_bottom_chart(prior_high: float = 140.0, l2: float = 101.0, l2_volume: int = 400_000,
                         right_rise: float = 0.25, volume: int = 1_000_000) -> pd.DataFrame:
    """130 quiet days at `prior_high`, a 60-day decline to L1 = 100 on climax volume, a rally to
    ~112 (the neckline), a quiet drift back to `l2` and a 20-day right side climbing `right_rise`
    per day: up days on heavy volume, every third day a small down day on light volume.

    Volume around L2 is `l2_volume` (vs 2.5M around L1). Daily turnover is ₹10+ Cr.
    """
    closes = np.r_[np.full(130, prior_high), np.linspace(prior_high, 100, 61)[1:],
                   np.linspace(100, 112, 21)[1:], np.linspace(112, l2, 21)[1:],
                   [l2 + right_rise * (i + 1) - (0.6 if i % 3 == 2 else 0) for i in range(20)]]
    vols = np.r_[np.full(130, volume), np.full(60, volume), np.full(20, volume), np.full(20, 0.8 * volume),
                 [0.5 * volume if i % 3 == 2 else 2 * volume for i in range(20)]].astype(float)
    l1_pos, l2_pos = 189, 229
    vols[l1_pos - 2:l1_pos + 3] = 2.5 * volume
    vols[l2_pos - 2:l2_pos + 3] = l2_volume
    opens = np.r_[closes[0], closes[:-1]]
    idx = pd.bdate_range("2025-01-06", periods=len(closes))
    return pd.DataFrame({"open": opens, "high": np.maximum(opens, closes) * 1.005,
                         "low": np.minimum(opens, closes) * 0.995, "close": closes, "volume": vols}, index=idx)


def test_double_bottom_fires_near_the_lows_with_volume_returning():
    sig = setups.double_bottom_reversal(_ctx(_double_bottom_chart()))
    assert sig.fired, sig.note
    d = sig.details
    assert d["bottom_volume_x"] < 1 and d["up_down_volume"] >= 1.3 and d["volume_expansion"] >= 1.2
    assert d["pocket_pivot_day"] and d["pct_from_neckline"] < 0 and d["stop"] == d["l2"]


def test_double_bottom_passes_every_layer():
    ctx = _ctx(_double_bottom_chart())
    ev = evaluate(CRITERIA, ctx, compute_metrics(ctx))
    assert ev.passed, [(r["id"], r["status"], r["note"]) for r in ev.rules if r["status"] in ("FAIL", "NA")]


def test_double_bottom_needs_a_lighter_second_bottom():
    sig = setups.double_bottom_reversal(_ctx(_double_bottom_chart(l2_volume=3_000_000)))
    assert not sig.fired and "2nd bottom volume" in sig.note


def test_double_bottom_rejects_a_stock_that_already_ran():
    sig = setups.double_bottom_reversal(_ctx(_double_bottom_chart(right_rise=1.0)))
    assert not sig.fired and "too far from the base" in sig.note


def test_double_bottom_needs_a_prior_decline_and_a_held_low():
    assert not setups.double_bottom_reversal(_ctx(_double_bottom_chart(prior_high=105))).fired
    broken = setups.double_bottom_reversal(_ctx(_double_bottom_chart(l2=92)))
    assert not broken.fired and "No double bottom" in broken.note
