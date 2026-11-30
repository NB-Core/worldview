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
    # (1*10 + 2*5) from the first episode + 1*39 (Feb 10 -> Mar 20) from the second
    assert m.excess_area == pytest.approx(10 + 10 + 1 * 39)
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
    ref = ser(["2010-01-31", "2010-05-02", "2010-08-01", "2011-01-01", "2020-01-01"],
              [100, 100, 110, 150, 200])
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
    # base = 2010-01-31 (100); +91d -> 2010-05-02 (100) => 0 return
    assert row["forward"][91] == pytest.approx(0.0)
    # +182d -> 2010-08-01 (110)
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


# ── review follow-ups ─────────────────────────────────────────────────────────


def test_rolling_return_stale_base_is_nan():
    s = ser(["2000-01-01", "2020-01-01"], [100, 200])
    assert rolling_return(s, 365).isna().all()
    s2 = ser(["2019-01-01", "2020-01-01"], [100, 200])
    assert rolling_return(s2, 365).iloc[1] == pytest.approx(1.0)
    # base 20 days older than the window target is stale with the default guard
    s3 = ser(["2018-12-12", "2020-01-01"], [100, 200])
    assert np.isnan(rolling_return(s3, 365).iloc[1])
    assert rolling_return(s3, 365, max_gap_days=30).iloc[1] == pytest.approx(1.0)


def test_outlook_stale_reference_lookup_is_missing():
    ref = ser(["2010-01-01", "2012-01-01"], [100, 150])
    hist = [ep("2010-01-01", "2010-12-31", 364)]
    out = conditional_outlook(ep("2019-01-01", None, 30), hist, ref, (91,))
    # reached_at 2010-01-31: latest reference obs (2010-01-01) is 30 days old -> missing
    assert out["rows"][0]["forward"][91] is None


def test_merge_three_boundary_and_ongoing():
    # episodes: Jan1-Jan2 (exit Jan3), Jan13-Jan14 (exit Jan15), Jan25-Jan26 (exit Jan27),
    # then Mar1 ongoing. Gaps: 10, 10, 33 days.
    s = ser(["2020-01-01", "2020-01-02", "2020-01-03", "2020-01-13", "2020-01-14",
             "2020-01-15", "2020-01-25", "2020-01-26", "2020-01-27", "2020-03-01",
             "2020-03-05"],
            [-1, -3, 1, -2, -2, 1, -1, -1, 1, -4, -5])
    assert len(raw_threshold_episodes("c", s, 0, "low", 9)) == 4
    m10 = raw_threshold_episodes("c", s, 0, "low", 10)       # gap == merge gap merges
    assert len(m10) == 2
    assert m10[0].start == date(2020, 1, 1) and m10[0].exit == date(2020, 1, 27)
    assert m10[0].n_obs == 6 and m10[0].peak == -3 and m10[0].duration_days == 26
    m40 = raw_threshold_episodes("c", s, 0, "low", 40)       # merge with ongoing last
    assert len(m40) == 1 and m40[0].ongoing and m40[0].exit is None
    assert m40[0].end == date(2020, 3, 5) and m40[0].duration_days == 64
    assert m40[0].peak == -5 and m40[0].n_obs == 8


def test_drawdown_depth_boundaries():
    exact = ser(["2020-01-01", "2020-01-02", "2020-01-03"], [100, 90, 100])
    assert len(drawdowns(exact, 0.10)) == 1                   # depth == -min_depth kept
    assert drawdowns(exact, 0.11) == []
    bear = ser(["2020-01-01", "2020-01-02", "2020-01-03"], [100, 80, 100])
    (d,) = drawdowns(bear, 0.10)
    assert d.bear                                             # exactly -0.20 is a bear
    near = ser(["2020-01-01", "2020-01-02", "2020-01-03"], [100, 80.5, 100])
    assert not drawdowns(near, 0.10)[0].bear


def test_outlook_median_over_three_comparables():
    ref = ser(["2010-01-01", "2012-01-01", "2014-01-01", "2015-01-01", "2016-01-01"],
              [100, 100, 100, 100, 100])
    # make the series dense enough that lookups are never stale
    days = pd.date_range("2010-01-01", "2016-12-31", freq="D")
    ref = pd.Series(np.linspace(100, 200, len(days)), index=days)
    hist = [
        ep("2010-01-01", "2010-03-01", 59),   # remaining 59-20 = 39
        ep("2012-01-01", "2012-04-01", 91),   # remaining 71
        ep("2014-01-01", "2014-07-01", 181),  # remaining 161
        ep("2013-01-01", "2013-01-05", 4),    # too short
    ]
    out = conditional_outlook(ep("2019-01-01", None, 20), hist, ref, (91,))
    assert out["n"] == 3
    assert out["median_remaining_days"] == 71
    assert out["forward"][91]["n"] == 3
    got = sorted(r["forward"][91] for r in out["rows"])
    assert out["forward"][91]["median"] == pytest.approx(got[1])


def _md(**kw):
    return _metric("m1", **kw)


def _dense(n=1500, seed=3):
    idx = pd.bdate_range("2015-01-01", periods=n)
    rng = np.random.default_rng(seed)
    return pd.Series(np.cumsum(rng.normal(0, 1, n)), index=idx)


def _flat_payload(metrics, series, fields=None, cfg=None):
    return build_persistence_payload(lambda mid: series.get(mid, pd.Series(dtype=float)),
                                     metrics, fields or {}, cfg or PersistenceConfig(), [])


def test_per_metric_flag_thresholds_and_skips():
    s = _dense()
    ms = [_md(flag_high_pct=95.0, flag_low_pct=0.0 + 5.0),
          _metric("m2", flag_high_pct=5.0, flag_low_pct=10.0),     # enter_high <= enter_low
          _metric("m3", flag_high_pct=8.0),                        # exit 8-10 <= 0
          _metric("m4", flag_low_pct=95.0)]                        # exit 105 >= 100
    series = {m.id: s for m in ms}
    p = _flat_payload(ms, series)
    by = {m["id"]: m for m in p["metrics"]}
    assert by["m1"]["enter_high"] == 95.0 and by["m1"]["exit_high"] == 85.0
    assert by["m1"]["enter_low"] == 5.0 and by["m1"]["exit_low"] == 15.0
    assert by["m2"]["episodes"] == []
    assert {e["side"] for e in by["m3"]["episodes"]} <= {"low"}
    assert {e["side"] for e in by["m4"]["episodes"]} <= {"high"}
    notes = " ".join(p["method"]["notes"])
    assert "m2" in notes and "m3" in notes and "m4" in notes
    json.dumps(p, allow_nan=False)


def test_breadth_orientation_flips_cheap_and_fearful():
    n = 400
    idx = pd.bdate_range("2018-01-01", periods=n)
    up = pd.Series(np.arange(n, dtype=float), index=idx)          # ends at percentile 100
    ms = [
        _metric("exp", Category.VALUATION, Polarity.EXPENSIVE),
        _metric("chp", Category.VALUATION, Polarity.CHEAP),
        _metric("grd", Category.SENTIMENT, Polarity.GREEDY),
        _metric("fea", Category.SENTIMENT, Polarity.FEARFUL),
    ]
    fields = {"f": FieldDef(id="f", label="F", valuation=["exp", "chp"],
                            sentiment=["grd", "fea"])}
    p = _flat_payload(ms, {m.id: up for m in ms}, fields)
    by = {b["block"]: b for b in p["breadth"]}
    # every raw percentile ends at 100: oriented -> expensive/greedy 100, cheap/fearful 0
    assert by["valuation"]["share"][-1] == pytest.approx(0.5)
    assert by["sentiment"]["share"][-1] == pytest.approx(0.5)
    assert by["valuation"]["n"][-1] == 2


def test_breadth_episodes_use_hysteresis_and_share_units():
    n = 300
    idx = pd.bdate_range("2018-01-01", periods=n)
    ms = [_metric("a", Category.VALUATION, Polarity.EXPENSIVE),
          _metric("b", Category.VALUATION, Polarity.EXPENSIVE)]
    s = pd.Series(np.arange(n, dtype=float), index=idx)
    fields = {"f": FieldDef(id="f", label="F", valuation=["a", "b"])}
    cfg = PersistenceConfig(breadth_threshold=75.0, breadth_share=0.5)
    p = _flat_payload(ms, {"a": s, "b": s}, fields, cfg)
    (b,) = p["breadth"]
    assert b["episodes"] and b["current"] is not None and b["current"]["ongoing"]
    assert b["current"]["peak"] == pytest.approx(1.0)


def test_last_date_stale_and_rounding():
    n = 300
    idx = pd.bdate_range("2018-01-01", periods=n)
    fresh = pd.Series(np.random.default_rng(0).normal(size=n), index=idx)
    old = fresh.iloc[:200]
    ms = [_metric("fresh"), _metric("old")]
    p = _flat_payload(ms, {"fresh": fresh, "old": old})
    by = {m["id"]: m for m in p["metrics"]}
    assert by["fresh"]["last_date"] == idx[-1].date().isoformat() and not by["fresh"]["stale"]
    assert by["old"]["stale"] and p["asof"] == idx[-1].date().isoformat()
    assert all(round(v, 1) == v for v in by["fresh"]["pct"])


def test_curve_days_since_last_end_uses_exit():
    idx = pd.date_range("2020-01-01", periods=60, freq="D")
    vals = np.ones(60)
    vals[5:10] = -1.0           # inverted Jan 6..Jan 10, exit Jan 11
    s = pd.Series(vals, index=idx)
    cfg = PersistenceConfig(curve_series=("c",))
    p = build_persistence_payload(lambda mid: s, [], {}, cfg, [])
    cur = p["curve_inversion"][0]["current"]
    assert not cur["inverted"]
    assert cur["days_since_last_end"] == (idx[-1].date() - date(2020, 1, 11)).days


def test_breadth_episodes_merge_and_min_duration():
    # Two metrics; oriented share is 1.0 when both are at the top, 0 when both low.
    # Pattern (daily): 40d high, 5d low, 40d high, 30d low, 5d high (short), 30d low, 20d high (ongoing)
    segs = [(40, 1), (5, 0), (40, 1), (30, 0), (5, 1), (30, 0), (20, 1)]
    level = np.concatenate([np.full(n, v, dtype=float) for n, v in segs])
    idx = pd.date_range("2020-01-01", periods=len(level), freq="D")
    base = pd.Series(level, index=idx)
    ms = [_metric("a", Category.VALUATION, Polarity.EXPENSIVE),
          _metric("b", Category.VALUATION, Polarity.EXPENSIVE)]
    fields = {"f": FieldDef(id="f", label="F", valuation=["a", "b"])}
    cfg = PersistenceConfig(breadth_threshold=50.0)
    p = _flat_payload(ms, {"a": base, "b": base}, fields, cfg)
    (b,) = p["breadth"]
    eps = b["episodes"]
    assert len(eps) == 2                      # first two merged, 5d blip dropped, ongoing kept
    assert eps[0]["start"] == "2020-01-01" and eps[0]["duration_days"] == 85
    assert eps[0]["n_obs"] == 80 and not eps[0]["ongoing"]
    assert eps[1]["ongoing"] and eps[1]["duration_days"] == 19   # short but ongoing: kept
    assert all(e["ongoing"] or e["duration_days"] >= 14 for e in eps)
    assert b["current"]["ongoing"]
    assert any(note.startswith("Breadth episodes") for note in p["method"]["notes"])


def test_method_exposes_breadth_config():
    from worldview.models import PersistenceConfig

    cfg = PersistenceConfig(breadth_threshold=80, breadth_share=0.6)
    p = build_persistence_payload(lambda mid: pd.Series(dtype=float), [], {}, cfg, [])
    assert p["method"]["breadth_threshold"] == 80
    assert p["method"]["breadth_share"] == 0.6


def test_breadth_share_hysteresis_validation(tmp_path):
    from worldview.config import load_persistence_config

    p = tmp_path / "persistence.yaml"
    p.write_text("breadth_share: 0.05\nhysteresis: 5\n")
    with pytest.raises(ValueError, match="breadth_share"):
        load_persistence_config(p)
    p.write_text("breadth_share: 0.5\nhysteresis: 5\n")
    assert load_persistence_config(p).breadth_share == 0.5
    assert load_persistence_config().hysteresis > 0  # shipped config loads
