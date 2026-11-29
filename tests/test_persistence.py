"""Tests for the display-only persistence analysis layer."""

from __future__ import annotations

import json
import time
from datetime import date

import numpy as np
import pandas as pd
import pytest

from worldview.analysis.persistence import (
    Episode,
    acceleration,
    block_breadth,
    build_persistence_payload,
    conditional_outlook,
    detect_episodes,
    drawdowns,
    duration_rank,
    excess_rank,
    fixed_percentiles,
    raw_threshold_episodes,
    rolling_return,
    syndrome,
)
from worldview.models import (
    Cadence,
    Category,
    FieldDef,
    MarketEvent,
    Metric,
    PersistenceConfig,
    Polarity,
)


def ser(dates: list[str], vals: list[float]) -> pd.Series:
    return pd.Series(vals, index=pd.to_datetime(dates), dtype=float)


def ep(start: str, exit_: str | None, dur: int, area: float = 0.0, mid: str = "m",
       side: str = "high", n_obs: int = 1, peak: float = 95.0) -> Episode:
    s = date.fromisoformat(start)
    x = date.fromisoformat(exit_) if exit_ else None
    return Episode(mid, side, s, x or s, x, x is None, dur, n_obs, peak, area)


# ── fixed percentiles ─────────────────────────────────────────────────────────


def test_fixed_percentiles_min_max_and_ties():
    p = fixed_percentiles(ser(["2020-01-01", "2020-01-02", "2020-01-03", "2020-01-04"],
                              [5, 1, 5, 3]))
    assert p.iloc[1] == 0.0
    assert p.iloc[3] == pytest.approx(100 / 3)
    # tied max: average rank 3.5 -> (3.5-1)/3*100
    assert p.iloc[0] == p.iloc[2] == pytest.approx(2.5 / 3 * 100)


def test_fixed_percentiles_nan_and_short():
    s = ser(["2020-01-01", "2020-01-02", "2020-01-03"], [1, np.nan, 3])
    p = fixed_percentiles(s)
    assert list(p) == [0.0, 100.0]
    assert fixed_percentiles(ser(["2020-01-01"], [1])).empty


def test_fixed_percentile_does_not_self_normalise():
    s = ser([f"2020-01-{d:02d}" for d in range(1, 21)], [1] * 5 + [100] * 15)
    p = fixed_percentiles(s)
    assert p.iloc[-1] == p.iloc[6]  # constant level -> constant percentile


# ── hysteresis episodes ───────────────────────────────────────────────────────


def test_hysteresis_stays_inside_between_exit_and_enter():
    p = ser(["2020-01-01", "2020-01-05", "2020-01-10", "2020-01-20", "2020-02-01"],
            [50, 95, 85, 92, 70])
    eps = detect_episodes("x", p, "high", 90, 80)
    assert len(eps) == 1
    e = eps[0]
    assert e.start == date(2020, 1, 5) and e.end == date(2020, 1, 20)
    assert e.exit == date(2020, 2, 1) and not e.ongoing
    assert e.duration_days == 27 and e.n_obs == 3 and e.peak == 95
    # distance beyond enter: 5 for 5d, 0 (clamped) for 10d, 2 for 12d
    assert e.excess_area == pytest.approx(5 * 5 + 0 * 10 + 2 * 12)


def test_reentry_creates_new_episode():
    p = ser(["2020-01-01", "2020-01-02", "2020-01-03", "2020-01-04", "2020-01-05"],
            [95, 70, 95, 95, 50])
    eps = detect_episodes("x", p, "high", 90, 80)
    assert len(eps) == 2
    assert eps[0].exit == date(2020, 1, 2) and eps[0].duration_days == 1
    assert eps[1].start == date(2020, 1, 3) and eps[1].duration_days == 2


def test_ongoing_episode_last_obs_contributes_zero_days():
    p = ser(["2020-01-01", "2020-01-11", "2020-01-21"], [50, 100, 100])
    (e,) = detect_episodes("x", p, "high", 90, 80)
    assert e.ongoing and e.exit is None
    assert e.duration_days == 10 and e.end == date(2020, 1, 21)
    assert e.excess_area == pytest.approx(10 * 10)  # first obs 10 pts x 10d, last 0d


def test_low_side_and_monthly_spacing():
    p = ser(["2020-01-31", "2020-02-29", "2020-03-31", "2020-04-30", "2020-05-31"],
            [50, 5, 8, 30, 40])
    (e,) = detect_episodes("x", p, "low", 10, 20)
    assert e.start == date(2020, 2, 29) and e.exit == date(2020, 4, 30)
    assert e.duration_days == 61
    assert e.excess_area == pytest.approx(5 * 31 + 2 * 30)
    assert e.peak == 5


def test_detect_episodes_validation():
    p = ser(["2020-01-01", "2020-01-02"], [1, 2])
    with pytest.raises(ValueError):
        detect_episodes("x", p, "high", 90, 95)
    with pytest.raises(ValueError):
        detect_episodes("x", p, "low", 10, 5)
    with pytest.raises(ValueError):
        detect_episodes("x", p, "mid", 10, 5)


# ── raw threshold ─────────────────────────────────────────────────────────────


def test_raw_threshold_low_and_merge():
    s = ser(["2020-01-01", "2020-01-10", "2020-01-20", "2020-01-25", "2020-02-10",
             "2020-03-20", "2020-03-25"],
            [1, -1, -2, 0.5, -1, 1, 2])
    plain = raw_threshold_episodes("c", s, 0.0, "low")
    assert len(plain) == 2
    assert plain[0].peak == -2 and plain[0].duration_days == 15
    assert plain[0].excess_area == pytest.approx(1 * 10 + 2 * 5)
    merged = raw_threshold_episodes("c", s, 0.0, "low", merge_gap_days=20)
    assert len(merged) == 1
    m = merged[0]
    assert m.start == date(2020, 1, 10) and m.exit == date(2020, 3, 20)
    assert m.duration_days == 70 and m.n_obs == 3 and m.peak == -2
    assert m.excess_area == pytest.approx(10 + 10 + 1 * 39)  # 1*10+2*5 + 1*(Feb10->Mar20)
    # gap 5 -> not merged with 3-day gap? first gap is 5 days (Jan20->Jan25 exit)
    assert not m.ongoing


def test_raw_threshold_high_ongoing():
    s = ser(["2020-01-01", "2020-01-05", "2020-01-09"], [0.5, 1.2, 1.5])
    (e,) = raw_threshold_episodes("r", s, 1.0, "high")
    assert e.ongoing and e.peak == 1.5 and e.duration_days == 4


# ── ranks ─────────────────────────────────────────────────────────────────────


def test_ranks_ties_and_exclusions():
    hist = [
        ep("2010-01-01", "2010-01-11", 10, 100),
        ep("2012-01-01", "2012-01-21", 20, 200),
        ep("2014-01-01", "2014-01-21", 20, 300),
        ep("2016-01-01", None, 99, 999),                       # ongoing: excluded
        ep("2018-01-01", "2018-01-06", 5, 50, side="low"),     # other side
        ep("2018-01-01", "2018-01-06", 5, 50, mid="other"),    # other metric
    ]
    cur = ep("2020-01-01", None, 20, 250)
    r, n = duration_rank(cur, hist)
    assert n == 3 and r == pytest.approx((1 + 0.5 * 2) / 3 * 100)
    r2, n2 = excess_rank(cur, hist)
    assert n2 == 3 and r2 == pytest.approx(2 / 3 * 100)
    # current itself in history is excluded
    r3, n3 = duration_rank(cur, [*hist, cur])
    assert (r3, n3) == (r, n)
    assert duration_rank(cur, []) == (None, 0)


# ── conditional outlook ───────────────────────────────────────────────────────


def test_conditional_outlook_with_missing_horizon():
    ref = ser(["2010-01-01", "2010-06-01", "2011-01-01", "2020-01-01"],
              [100, 110, 150, 200])
    hist = [
        ep("2010-01-01", "2010-12-31", 364),
        ep("2005-01-01", "2005-01-11", 10),  # too short
    ]
    cur = ep("2019-01-01", None, 30)
    out = conditional_outlook(cur, hist, ref, (91, 182, 6000))
    assert out["n"] == 1
    row = out["rows"][0]
    assert row["reached_at"] == date(2010, 1, 31)
    assert row["remaining_days"] == 334
    # base = 2010-01-01 (100); +91d -> 2010-05-02 -> last obs 2010-01-01 => 0 return
    assert row["forward"][91] == pytest.approx(0.0)
    # +182d -> 2010-08-01 -> last obs 2010-06-01 (110)
    assert row["forward"][182] == pytest.approx(0.10)
    assert row["forward"][6000] is None
    assert out["forward"][6000] == {"median": None, "n": 0}
    assert out["median_remaining_days"] == 334


def test_conditional_outlook_empty():
    out = conditional_outlook(ep("2019-01-01", None, 30), [], ser(["2020-01-01"], [1.0]))
    assert out["n"] == 0 and out["median_remaining_days"] is None and out["rows"] == []


# ── drawdowns ─────────────────────────────────────────────────────────────────


def test_drawdowns_two_ongoing_and_ignored_dip():
    s = ser([f"2020-01-{d:02d}" for d in range(1, 15)],
            [100, 95, 100, 70, 80, 100, 105, 94, 100, 110, 80, 60, 70, 75])
    out = drawdowns(s, 0.10)
    # 100->95->100 (5% dip) ignored; 100 -> 70 -> recovers 100 on Jan 6 (-30%);
    # 105 -> 94 -> 100 (-10.5%, recovered only at 110 on Jan 10);
    # 110 -> 60 never recovers.
    assert len(out) == 3
    a, b, c = out
    assert (a.peak, a.trough, a.recovery) == (date(2020, 1, 3), date(2020, 1, 4), date(2020, 1, 6))
    assert a.depth == pytest.approx(-0.30) and a.bear
    assert (b.peak, b.trough, b.recovery) == (date(2020, 1, 7), date(2020, 1, 8), date(2020, 1, 10))
    assert b.depth == pytest.approx(94 / 105 - 1) and not b.bear
    assert (c.peak, c.trough, c.recovery) == (date(2020, 1, 10), date(2020, 1, 12), None)
    assert c.depth == pytest.approx(60 / 110 - 1) and c.bear


def test_drawdowns_starts_mid_decline():
    s = ser(["2020-01-01", "2020-01-02", "2020-01-03"], [100, 80, 100])
    (d,) = drawdowns(s)
    assert d.peak == date(2020, 1, 1) and d.recovery == date(2020, 1, 3)


# ── rolling return ────────────────────────────────────────────────────────────


def test_rolling_return_calendar_window():
    s = ser(["2020-01-01", "2020-01-08", "2020-01-20", "2020-02-01"], [100, 110, 120, 150])
    r = rolling_return(s, 10)
    assert np.isnan(r.iloc[0]) and np.isnan(r.iloc[1])
    # 2020-01-20 - 10d = 01-10 -> last obs on/before = 01-08 (110)
    assert r.iloc[2] == pytest.approx(120 / 110 - 1)
    # 2020-02-01 - 10d = 01-22 -> 01-20 (120)
    assert r.iloc[3] == pytest.approx(150 / 120 - 1)


# ── acceleration ──────────────────────────────────────────────────────────────


def _daily_series(fn, n=600) -> pd.Series:
    idx = pd.bdate_range("2015-01-01", periods=n)
    t = (idx - idx[0]).days.to_numpy() / 365.25
    rng = np.random.default_rng(0)
    return pd.Series(np.exp(fn(t) + rng.normal(0, 1e-4, n)), index=idx)


def test_acceleration_super_exponential_vs_exponential():
    sup = acceleration(_daily_series(lambda t: 0.5 * t * t))
    exp = acceleration(_daily_series(lambda t: 0.3 * t))
    assert (sup["curvature"] > 0.9).all()          # 2c = 1.0 per year^2
    assert sup["curvature"].iloc[-1] == pytest.approx(1.0, abs=0.05)
    assert sup["tstat"].iloc[-1] > 50
    assert abs(exp["curvature"]).max() < 0.05
    assert exp["slope"].iloc[-1] == pytest.approx(0.3, abs=0.02)
    assert sup["slope"].iloc[-1] > exp["slope"].iloc[-1]
    assert len(sup) == len(range(251, 600, 5)) + (1 if (599 - 251) % 5 else 0)


def test_acceleration_short_or_nonpositive():
    assert acceleration(_daily_series(lambda t: t, n=100)).empty
    s = _daily_series(lambda t: t)
    s.iloc[300] = -1.0
    a = acceleration(s)
    assert a.index.max() <= s.index[-1]
    assert not any((a.index >= s.index[300]) & (a.index < s.index[300 + 252]))


# ── syndrome / breadth ────────────────────────────────────────────────────────


def test_syndrome_counts():
    f = pd.DataFrame(
        {"overvalued": [90, 85, np.nan, 10], "overbought": [95, 50, 99, 20],
         "overbullish": [80, 81, np.nan, np.nan]},
        index=pd.date_range("2020-01-01", periods=4),
    )
    out = syndrome(f, 80.0)
    assert list(out["count"]) == [3, 2, 1, 0]
    assert list(out["available"]) == [3, 3, 1, 2]
    assert out["overbullish"].tolist() == [True, True, False, False]
    assert out["overvalued"].dtype == bool


def test_block_breadth():
    o = pd.DataFrame({"a": [80, 10, np.nan], "b": [76, 90, np.nan], "c": [np.nan, 75, np.nan]},
                     index=pd.date_range("2020-01-01", periods=3))
    out = block_breadth(o, 75.0)
    assert out["share"].iloc[0] == 1.0 and out["n"].iloc[0] == 2
    assert out["share"].iloc[1] == pytest.approx(2 / 3)
    assert np.isnan(out["share"].iloc[2]) and out["n"].iloc[2] == 0


# ── payload ───────────────────────────────────────────────────────────────────


def _metric(mid, cat=Category.SENTIMENT, pol=Polarity.GREEDY, cad=Cadence.DAILY, **kw):
    return Metric(id=mid, category=cat, field="overall", source="x", source_ref=mid,
                  polarity=pol, cadence=cad, notes=kw.pop("notes", f"{mid} label. extra"), **kw)


def _synthetic():
    rng = np.random.default_rng(1)
    idx = pd.bdate_range("2012-01-01", "2024-12-31")
    n = len(idx)
    series = {
        "sp500_close": pd.Series(100 * np.exp(np.cumsum(rng.normal(3e-4, 0.01, n))), index=idx),
        "vix": pd.Series(20 + 8 * np.sin(np.arange(n) / 150) + rng.normal(0, 2, n), index=idx),
        "hy": pd.Series(5 + 2 * np.sin(np.arange(n) / 300) + rng.normal(0, .3, n), index=idx),
        "us_2s10s": pd.Series(np.sin(np.arange(n) / 400) * 1.2, index=idx),
        "shiller_cape_us": pd.Series(np.linspace(15, 38, n), index=idx).resample("MS").last(),
        "aaii_bull_bear_spread": pd.Series(rng.normal(0, 15, n // 5),
                                           index=idx[::5][: n // 5]),
        "empty": pd.Series(dtype=float, index=pd.DatetimeIndex([])),
    }
    metrics = [
        _metric("sp500_close", Category.VALUATION, Polarity.EXPENSIVE),
        _metric("vix", flag_high_pct=85, max_age_days=7),
        _metric("hy", Category.MACRO, Polarity.STRESSED),
        _metric("us_2s10s", Category.MACRO, Polarity.HEALTHY),
        _metric("shiller_cape_us", Category.VALUATION, Polarity.EXPENSIVE, Cadence.MONTHLY),
        _metric("aaii_bull_bear_spread", cad=Cadence.WEEKLY),
        _metric("empty"),
        _metric("skipme"),
    ]
    fields = {"overall": FieldDef(id="overall", label="Overall",
                                  valuation=["sp500_close", "shiller_cape_us"],
                                  sentiment=["vix", "aaii_bull_bear_spread", "hy"],
                                  macro_risk=["hy", "us_2s10s"])}
    cfg = PersistenceConfig(
        yoy_return=("sp500_close",), exclude=("skipme",),
        runup_series=("sp500_close",), acceleration_series=("sp500_close",),
        curve_series=("us_2s10s", "missing"), drawdown_series=("sp500_close",),
        runup_threshold=0.3,
    )
    return series, metrics, fields, cfg


def test_payload_structure_json_safe_and_pure():
    series, metrics, fields, cfg = _synthetic()
    calls: list[str] = []

    def load(mid: str) -> pd.Series:
        calls.append(mid)
        return series.get(mid, pd.Series(dtype=float, index=pd.DatetimeIndex([])))

    events = [MarketEvent("gfc", "GFC", "crisis", date(2008, 1, 1), date(2009, 3, 1), "us", "n"),
              MarketEvent("x", "X", "event", date(2020, 3, 16))]
    t0 = time.perf_counter()
    payload = build_persistence_payload(load, metrics, fields, cfg, events)
    assert time.perf_counter() - t0 < 5
    json.dumps(payload, allow_nan=False)

    assert set(payload) == {"asof", "reference", "method", "metrics", "heatmap",
                            "curve_inversion", "syndrome", "acceleration", "run_ups",
                            "breadth", "drawdowns", "events"}
    assert payload["asof"] == "2024-12-31"
    assert payload["reference"]["id"] == "sp500_close"
    ids = [m["id"] for m in payload["metrics"]]
    assert "skipme" not in ids and "empty" not in ids and "vix" in ids
    vix = next(m for m in payload["metrics"] if m["id"] == "vix")
    assert vix["enter_high"] == 85 and vix["exit_high"] == 75 and vix["label"] == "vix label"
    assert vix["enter_low"] == 10 and vix["exit_low"] == 20
    assert len(vix["dates"]) == len(vix["pct"]) and vix["transform"] == "level"
    sp = next(m for m in payload["metrics"] if m["id"] == "sp500_close")
    assert sp["transform"] == "yoy_return"
    assert {e["side"] for e in vix["episodes"]} <= {"high", "low"}
    cur = [m["current"] for m in payload["metrics"] if m["current"]]
    for c in cur:
        assert {"duration_rank", "excess_rank", "outlook"} <= set(c)
        assert set(c["outlook"]["forward"]) == {"91", "182", "365"}
    # heatmap ordering: valuation rows before sentiment before macro
    cats = [r["category"] for r in payload["heatmap"]["rows"]]
    order = ["valuation", "sentiment", "breadth", "macro", "geo", "energy"]
    assert cats == sorted(cats, key=order.index)
    assert all(len(r["z"]) == len(payload["heatmap"]["dates"]) for r in payload["heatmap"]["rows"])
    assert [c["id"] for c in payload["curve_inversion"]] == ["us_2s10s"]
    assert payload["curve_inversion"][0]["episodes"]
    assert payload["syndrome"] is not None and payload["syndrome"]["current"]["count"] in range(4)
    assert len(payload["syndrome"]["dates"]) == len(payload["syndrome"]["count"])
    assert payload["acceleration"][0]["id"] == "sp500_close"
    assert payload["run_ups"][0]["id"] == "sp500_close"
    assert {(b["field"], b["block"]) for b in payload["breadth"]} == {
        ("overall", "valuation"), ("overall", "sentiment"), ("overall", "macro_risk")}
    assert payload["drawdowns"][0]["items"]
    assert [e["id"] for e in payload["events"]] == ["gfc", "x"]
    assert payload["events"][1]["end"] is None
    # only load_series is ever called, with metric/config ids
    allowed = {m.id for m in metrics} | {"sp500_close", "shiller_cape_us", "aaii_bull_bear_spread",
                                         "us_2s10s", "missing"}
    assert set(calls) <= allowed
    assert len(calls) == len(set(calls))  # each id loaded once


def test_payload_empty_inputs():
    payload = build_persistence_payload(
        lambda _m: pd.Series(dtype=float, index=pd.DatetimeIndex([])),
        [_metric("vix")], {}, PersistenceConfig(), [])
    json.dumps(payload, allow_nan=False)
    assert payload["asof"] is None and payload["metrics"] == [] and payload["syndrome"] is None
