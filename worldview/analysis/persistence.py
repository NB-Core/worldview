"""Persistence analysis: how LONG and how STRONGLY indicators stay extreme.

DISPLAY-ONLY. Pure functions over pandas Series — no DB access, no I/O, no
writes — and nothing here feeds back into the Worldview Score, quadrants or
flags. It describes durations and intensities of past extreme phases; it does
not predict anything. With only ~18 years of history there are few independent
episodes per indicator, so every statistic here is descriptive, not robust.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, timedelta

import numpy as np
import pandas as pd

from ..models import FieldDef, MarketEvent, Metric, PersistenceConfig
from .composite import _oriented_pct
from .scoring import max_age_days

_EPOCH = date(1970, 1, 1)
_CATEGORY_ORDER = ("valuation", "sentiment", "breadth", "macro", "geo", "energy")
_BLOCKS = ("valuation", "sentiment", "macro_risk")
RUNUP_MERGE_GAP_DAYS = 30
_PRICE_MAX_GAP_DAYS = 10
BREADTH_MERGE_GAP_DAYS = 14
BREADTH_MIN_DAYS = 14


# ── value objects ─────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Episode:
    """One stay of an indicator inside an extreme zone."""

    metric_id: str
    side: str              # "high" | "low"
    start: date            # first observation inside the episode
    end: date              # last observation inside the episode
    exit: date | None      # first observation that closed it; None if ongoing
    ongoing: bool
    duration_days: int     # calendar days: (exit - start) if closed, (end - start) if ongoing
    n_obs: int             # observations inside
    peak: float            # most extreme value inside
    excess_area: float     # points x days beyond the ENTER threshold (step function)


@dataclass(frozen=True, slots=True)
class Drawdown:
    """Peak -> trough -> recovery of a price series."""

    peak: date
    trough: date
    recovery: date | None
    depth: float           # negative fraction, e.g. -0.34
    bear: bool             # depth <= -0.20


# ── helpers ───────────────────────────────────────────────────────────────────


def _d(day: int) -> date:
    return _EPOCH + timedelta(days=int(day))


def _epoch_days(index: pd.Index) -> np.ndarray:
    return pd.DatetimeIndex(index).values.astype("datetime64[D]").astype(np.int64)


def _clean(series: pd.Series | None) -> pd.Series:
    """Float, DatetimeIndex, sorted, unique, NaN/inf-free."""
    if series is None or len(series) == 0:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([]))
    s = pd.Series(np.asarray(series, dtype=float), index=pd.DatetimeIndex(series.index))
    s = s[~s.index.duplicated(keep="last")].sort_index()
    return s[np.isfinite(s.to_numpy())]


def _check_side(side: str) -> None:
    if side not in ("high", "low"):
        raise ValueError(f"side must be 'high' or 'low', got {side!r}")


# ── fixed-reference percentiles ───────────────────────────────────────────────


def fixed_percentiles(series: pd.Series) -> pd.Series:
    """Full-sample ("fixed reference") percentile, 0..100, of every observation.

    ``(rank_average - 1) / (n - 1) * 100`` against the WHOLE series; NaNs are
    dropped; fewer than 2 observations gives an empty Series.

    Why not an expanding or rolling percentile? Those let a long extreme phase
    become its own reference: the longer a metric sits at a high level, the more
    of its own history is "that high", so the percentile drifts down at constant
    level ("the phase normalises itself"). That hides exactly the persistence we
    want to see. A fixed reference keeps a long stay at the extreme visible as a
    long stay at the extreme.

    Trade-off: the full-sample percentile has look-ahead. It is a descriptive
    "versus all of 2008-today" view, not what one could have known at the time.
    """
    s = series.dropna()
    n = len(s)
    if n < 2:
        return pd.Series(dtype=float, index=s.index[:0])
    ranks = s.rank(method="average")
    return (ranks - 1.0) / (n - 1.0) * 100.0


# ── episode detection ─────────────────────────────────────────────────────────


def _scan(
    metric_id: str,
    side: str,
    days: np.ndarray,
    vals: np.ndarray,
    enter_mask: np.ndarray,
    stay_mask: np.ndarray,
    dist: np.ndarray,
) -> list[Episode]:
    """Generic enter/stay state machine over aligned arrays."""
    n = len(days)
    if n == 0:
        return []
    dt = np.append(np.diff(days), 0)
    enter_l = enter_mask.tolist()
    stay_l = stay_mask.tolist()
    out: list[Episode] = []
    start = -1
    for i in range(n):
        if start < 0:
            if enter_l[i]:
                start = i
        elif not stay_l[i]:
            out.append(_make(metric_id, side, days, vals, dist, dt, start, i - 1, i))
            start = -1
            if enter_l[i]:
                start = i
    if start >= 0:
        out.append(_make(metric_id, side, days, vals, dist, dt, start, n - 1, None))
    return out


def _make(
    metric_id: str, side: str, days: np.ndarray, vals: np.ndarray, dist: np.ndarray,
    dt: np.ndarray, s: int, e: int, exit_i: int | None,
) -> Episode:
    seg = vals[s : e + 1]
    peak = float(seg.max() if side == "high" else seg.min())
    area = float(np.sum(dist[s : e + 1] * dt[s : e + 1]))
    end_day = int(days[exit_i] if exit_i is not None else days[e])
    return Episode(
        metric_id=metric_id,
        side=side,
        start=_d(days[s]),
        end=_d(days[e]),
        exit=_d(days[exit_i]) if exit_i is not None else None,
        ongoing=exit_i is None,
        duration_days=end_day - int(days[s]),
        n_obs=e - s + 1,
        peak=peak,
        excess_area=area,
    )


def detect_episodes(
    metric_id: str, pct: pd.Series, side: str, enter: float, exit: float
) -> list[Episode]:
    """Hysteresis episode detection on a percentile series.

    high: enter when pct >= ``enter``, leave when pct < ``exit`` (exit < enter).
    low:  enter when pct <= ``enter``, leave when pct > ``exit`` (exit > enter).
    Observations between exit and enter while inside keep the episode alive; a
    later re-entry starts a NEW episode. ``excess_area`` counts only the part
    beyond the enter threshold (clamped at 0 inside the hysteresis band).
    """
    _check_side(side)
    if side == "high" and not exit < enter:
        raise ValueError("high side needs exit < enter")
    if side == "low" and not exit > enter:
        raise ValueError("low side needs exit > enter")
    s = _clean(pct)
    if s.empty:
        return []
    days = _epoch_days(s.index)
    vals = s.to_numpy()
    if side == "high":
        enter_m, stay_m = vals >= enter, vals >= exit
        dist = np.maximum(vals - enter, 0.0)
    else:
        enter_m, stay_m = vals <= enter, vals <= exit
        dist = np.maximum(enter - vals, 0.0)
    return _scan(metric_id, side, days, vals, enter_m, stay_m, dist)


def _merge_episodes(eps: list[Episode], side: str, merge_gap_days: int) -> list[Episode]:
    """Merge consecutive episodes with gap (next.start - prev.exit) <= merge_gap_days.

    n_obs and excess_area are summed (the gap contributes nothing), peak is the
    extreme, exit/ongoing come from the later episode.
    """
    if merge_gap_days <= 0 or len(eps) < 2:
        return eps
    merged: list[Episode] = [eps[0]]
    for nxt in eps[1:]:
        prev = merged[-1]
        assert prev.exit is not None
        if (nxt.start - prev.exit).days <= merge_gap_days:
            stop = nxt.exit if nxt.exit is not None else nxt.end
            merged[-1] = Episode(
                metric_id=prev.metric_id,
                side=side,
                start=prev.start,
                end=nxt.end,
                exit=nxt.exit,
                ongoing=nxt.ongoing,
                duration_days=(stop - prev.start).days,
                n_obs=prev.n_obs + nxt.n_obs,
                peak=max(prev.peak, nxt.peak) if side == "high" else min(prev.peak, nxt.peak),
                excess_area=prev.excess_area + nxt.excess_area,
            )
        else:
            merged.append(nxt)
    return merged


def raw_threshold_episodes(
    metric_id: str,
    series: pd.Series,
    threshold: float,
    side: str,
    merge_gap_days: int = 0,
) -> list[Episode]:
    """Episodes of a raw series beyond a threshold, no hysteresis.

    side "low": value < threshold (e.g. yield-curve inversion with threshold 0).
    side "high": value >= threshold. Consecutive episodes whose gap
    (next.start - prev.exit) is <= ``merge_gap_days`` are merged: n_obs and
    excess_area are summed (the gap itself contributes nothing), peak is the
    raw extreme, exit/ongoing come from the later episode.
    """
    _check_side(side)
    s = _clean(series)
    if s.empty:
        return []
    days = _epoch_days(s.index)
    vals = s.to_numpy()
    if side == "high":
        m = vals >= threshold
        dist = np.maximum(vals - threshold, 0.0)
    else:
        m = vals < threshold
        dist = np.maximum(threshold - vals, 0.0)
    eps = _scan(metric_id, side, days, vals, m, m, dist)
    return _merge_episodes(eps, side, merge_gap_days)


# ── ranks and conditional outlook ─────────────────────────────────────────────


def _comparables(current: Episode, history: list[Episode]) -> list[Episode]:
    return [
        e for e in history
        if e.metric_id == current.metric_id and e.side == current.side
        and not e.ongoing and e.start != current.start
    ]


def _rank(value: float, others: list[float]) -> tuple[float | None, int]:
    if not others:
        return None, 0
    arr = np.asarray(others, dtype=float)
    below = float(np.sum(arr < value))
    ties = float(np.sum(arr == value))
    return (below + 0.5 * ties) / len(arr) * 100.0, len(arr)


def duration_rank(current: Episode, history: list[Episode]) -> tuple[float | None, int]:
    """Percent (0..100) of completed same-metric, same-side episodes (excluding
    ``current``) that were strictly shorter; ties count half. (None, 0) if none."""
    comps = _comparables(current, history)
    return _rank(float(current.duration_days), [float(e.duration_days) for e in comps])


def excess_rank(current: Episode, history: list[Episode]) -> tuple[float | None, int]:
    """Like `duration_rank`, but on ``excess_area`` (intensity x duration)."""
    comps = _comparables(current, history)
    return _rank(current.excess_area, [e.excess_area for e in comps])


def conditional_outlook(
    current: Episode,
    history: list[Episode],
    reference: pd.Series,
    horizons_days: tuple[int, ...] = (91, 182, 365),
) -> dict:
    """What happened after past same-side episodes had lasted as long as ``current``.

    Among completed same-side episodes (excluding current) with
    duration_days >= current.duration_days: reached_at = start + current
    duration; remaining_days = exit - reached_at; for each horizon h the forward
    return of ``reference`` (a price series) from the last observation on/before
    reached_at to the last on/before reached_at + h, only if that date lies
    within the reference data (else missing). A lookup whose latest observation
    is more than 10 days old also counts as missing.

    Few independent episodes exist since 2008, so this is descriptive: not
    statistically robust and not a forecast.
    """
    comps = [e for e in _comparables(current, history)
             if e.duration_days >= current.duration_days and e.exit is not None]
    ref = _clean(reference)
    rdays = _epoch_days(ref.index) if len(ref) else np.array([], dtype=np.int64)
    rvals = ref.to_numpy()
    last_ref = int(rdays[-1]) if len(rdays) else None

    def at(day: int) -> float | None:
        if last_ref is None:
            return None
        pos = int(np.searchsorted(rdays, day, side="right")) - 1
        if pos < 0 or day - int(rdays[pos]) > _PRICE_MAX_GAP_DAYS:
            return None  # no observation, or the latest one is stale
        return float(rvals[pos])

    rows = []
    for e in comps:
        reached = e.start + timedelta(days=current.duration_days)
        r_day = (reached - _EPOCH).days
        fwd: dict[int, float | None] = {}
        for h in horizons_days:
            val = None
            if last_ref is not None and r_day + h <= last_ref:
                a, b = at(r_day), at(r_day + h)
                if a is not None and b is not None and a != 0:
                    val = b / a - 1.0
            fwd[h] = val
        rows.append({
            "start": e.start, "reached_at": reached, "exit": e.exit,
            "remaining_days": (e.exit - reached).days, "forward": fwd,
        })
    rem = [r["remaining_days"] for r in rows]
    forward = {}
    for h in horizons_days:
        got = [r["forward"][h] for r in rows if r["forward"][h] is not None]
        forward[h] = {"median": float(np.median(got)) if got else None, "n": len(got)}
    return {
        "n": len(rows),
        "median_remaining_days": float(np.median(rem)) if rem else None,
        "forward": forward,
        "rows": rows,
    }


# ── price-series tools ────────────────────────────────────────────────────────


def drawdowns(prices: pd.Series, min_depth: float = 0.10) -> list[Drawdown]:
    """Classic peak -> trough -> recovery episodes, keeping depth <= -min_depth.

    An episode runs from a running peak until price first gets back to >= that
    peak (recovery). Never recovered -> ``recovery=None`` (ongoing). A series
    that starts mid-decline is measured from its first observation (treated as
    the first peak). Non-positive prices are dropped.
    """
    s = _clean(prices)
    s = s[s > 0]
    if len(s) < 2:
        return []
    idx = [d.date() for d in s.index]
    v = s.to_numpy()
    out: list[Drawdown] = []
    pk = 0
    tr = 0

    def close(rec: int | None) -> None:
        depth = float(v[tr] / v[pk] - 1.0)
        if depth <= -min_depth + 1e-12:
            out.append(Drawdown(idx[pk], idx[tr], idx[rec] if rec is not None else None,
                                depth, depth <= -0.20 + 1e-12))

    for i in range(1, len(v)):
        if v[i] >= v[pk]:
            if tr != pk:
                close(i)
            pk = tr = i
        elif v[i] < v[tr]:
            tr = i
    if tr != pk:
        close(None)
    return out


def rolling_return(
    series: pd.Series, window_days: int, max_gap_days: int = _PRICE_MAX_GAP_DAYS
) -> pd.Series:
    """Calendar-window return: value / (last value on/before date - window) - 1.

    NaN where no base observation exists (the first ``window_days`` of history)
    or where the base observation is older than ``window_days + max_gap_days``
    before the date (stale base across a data gap).
    """
    s = _clean(series)
    if s.empty:
        return s
    days = _epoch_days(s.index)
    vals = s.to_numpy()
    pos = np.searchsorted(days, days - window_days, side="right") - 1
    ok = pos >= 0
    ok &= (days - window_days - days[np.clip(pos, 0, None)]) <= max_gap_days
    base = np.where(ok, vals[np.clip(pos, 0, None)], np.nan)
    with np.errstate(divide="ignore", invalid="ignore"):
        ret = np.where(ok & (base != 0), vals / base - 1.0, np.nan)
    return pd.Series(ret, index=s.index)


def acceleration(prices: pd.Series, window: int = 252, step: int = 5) -> pd.DataFrame:
    """Simplified super-exponential-growth proxy (NOT an LPPLS fit).

    Inspired by Sornette's idea that bubbles show faster-than-exponential
    growth: every ``step`` observations, OLS over the trailing ``window``
    observations of log(price) = a + b*t + c*t^2 (t in calendar years).
    Columns: ``curvature`` = 2c (per year^2), ``tstat`` of c (classical OLS
    standard error), ``slope`` = instantaneous log growth per year at window end
    (that is ``b`` when t is measured relative to the window end). Windows
    containing non-positive prices are skipped. ``tstat`` uses classical OLS
    standard errors on autocorrelated residuals, so it is NOT a calibrated
    significance test: read it as a relative signal only. A descriptive curvature measure, not a crash-date or timing model.
    """
    cols = ["curvature", "tstat", "slope"]
    s = _clean(prices)
    n = len(s)
    if n < window or window < 4:
        return pd.DataFrame(columns=cols, dtype=float)
    pos = s.to_numpy()
    with np.errstate(invalid="ignore", divide="ignore"):
        logp = np.where(pos > 0, np.log(np.where(pos > 0, pos, 1.0)), np.nan)
    years = _epoch_days(s.index) / 365.25
    ends = list(range(window - 1, n, step))
    if ends[-1] != n - 1:
        ends.append(n - 1)
    ends_a = np.asarray(ends)
    from numpy.lib.stride_tricks import sliding_window_view

    y_all = sliding_window_view(logp, window)[ends_a - (window - 1)]
    t_all = sliding_window_view(years, window)[ends_a - (window - 1)]
    good = ~np.isnan(y_all).any(axis=1)
    if not good.any():
        return pd.DataFrame(columns=cols, dtype=float)
    ends_a, y, t = ends_a[good], y_all[good], t_all[good]
    tau = t - t[:, -1:]                      # years relative to window end (<= 0)
    x = np.stack([np.ones_like(tau), tau, tau * tau], axis=2)   # (m, w, 3)
    xtx = np.einsum("mwi,mwj->mij", x, x)
    xty = np.einsum("mwi,mw->mi", x, y)
    try:
        inv = np.linalg.inv(xtx)
    except np.linalg.LinAlgError:
        inv = np.linalg.pinv(xtx)
    beta = np.einsum("mij,mj->mi", inv, xty)
    resid = y - np.einsum("mwi,mi->mw", x, beta)
    s2 = np.sum(resid * resid, axis=1) / (window - 3)
    se_c = np.sqrt(np.maximum(s2 * inv[:, 2, 2], 0.0))
    with np.errstate(divide="ignore", invalid="ignore"):
        tstat = np.where(se_c > 0, beta[:, 2] / se_c, np.nan)
    return pd.DataFrame(
        {"curvature": 2.0 * beta[:, 2], "tstat": tstat, "slope": beta[:, 1]},
        index=s.index[ends_a],
    )


# ── composite displays ────────────────────────────────────────────────────────


def syndrome(frame: pd.DataFrame, threshold: float = 80.0) -> pd.DataFrame:
    """Overvalued / overbought / overbullish co-occurrence.

    ``frame`` columns ``overvalued``, ``overbought``, ``overbullish`` hold
    percentiles (0..100, NaN allowed). Output: boolean columns (pct >=
    threshold; NaN -> False), ``count`` (0..3) and ``available`` (non-NaN inputs).
    Own definition loosely inspired by Hussman's "overvalued-overbought-
    overbullish" syndrome; it is not his proprietary method.
    """
    names = ("overvalued", "overbought", "overbullish")
    out = pd.DataFrame(index=frame.index)
    for c in names:
        col = frame[c] if c in frame else pd.Series(np.nan, index=frame.index)
        out[c] = (col.to_numpy(dtype=float) >= threshold)
    out["count"] = out[list(names)].sum(axis=1).astype(int)
    avail = np.zeros(len(frame), dtype=int)
    for c in names:
        if c in frame:
            avail += frame[c].notna().to_numpy().astype(int)
    out["available"] = avail
    return out


def block_breadth(oriented: pd.DataFrame, threshold: float = 75.0) -> pd.DataFrame:
    """Share of available columns with oriented percentile >= ``threshold``."""
    vals = oriented.to_numpy(dtype=float)
    ok = ~np.isnan(vals)
    n = ok.sum(axis=1)
    hot = (np.where(ok, vals, -np.inf) >= threshold).sum(axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        share = np.where(n > 0, hot / np.maximum(n, 1), np.nan)
    return pd.DataFrame({"share": share, "n": n.astype(int)}, index=oriented.index)


# ── JSON-safe serialisation helpers ───────────────────────────────────────────


def _r(x: object, nd: int) -> float | None:
    v = _f(x)
    return None if v is None else round(v, nd)


def _sig(x: object, digits: int = 4) -> float | None:
    v = _f(x)
    return None if v is None else float(f"{v:.{digits}g}")


def _f(x: object) -> float | None:
    if x is None:
        return None
    v = float(x)  # type: ignore[arg-type]
    return v if math.isfinite(v) else None


def _fl(arr: object, nd: int | None = None, sig: int | None = None) -> list[float | None]:
    a = np.asarray(arr, dtype=float)
    if sig is not None:
        return [_sig(x, sig) for x in a]
    if nd is not None:
        return [_r(x, nd) for x in a]
    return [_f(x) for x in a]


def _iso(idx: pd.Index) -> list[str]:
    return [d.date().isoformat() for d in pd.DatetimeIndex(idx)]


def _ep(e: Episode) -> dict:
    return {
        "metric_id": e.metric_id, "side": e.side,
        "start": e.start.isoformat(), "end": e.end.isoformat(),
        "exit": e.exit.isoformat() if e.exit else None,
        "ongoing": e.ongoing, "duration_days": int(e.duration_days),
        "n_obs": int(e.n_obs), "peak": _sig(e.peak), "excess_area": _r(e.excess_area, 1),
    }


def _weekly(s: pd.Series) -> pd.Series:
    return s.resample("W-FRI").last().dropna()


def _asof_values(
    series: pd.Series, grid_days: np.ndarray, max_age: int
) -> np.ndarray:
    """Value of the last obs on/before each grid day, NaN if older than max_age."""
    out = np.full(len(grid_days), np.nan)
    if series.empty:
        return out
    days = _epoch_days(series.index)
    vals = series.to_numpy()
    pos = np.searchsorted(days, grid_days, side="right") - 1
    ok = pos >= 0
    p = np.clip(pos, 0, None)
    fresh = ok & ((grid_days - days[p]) <= max_age)
    out[fresh] = vals[p[fresh]]
    return out


def _label(metric: Metric) -> str:
    text = metric.notes or ""
    cut = len(text)
    for ch in (".", ";"):
        k = text.find(ch)
        if k != -1:
            cut = min(cut, k)
    text = text[:cut].strip()
    if len(text) > 60:
        head = text[:60]
        k = head.rfind(" ")
        text = (head[:k] if k >= 30 else head).rstrip(" ,:;-—") + "…"
    return text or metric.id


def _episode_with_context(e: Episode, history: list[Episode], reference: pd.Series,
                          horizons: tuple[int, ...]) -> dict:
    d = _ep(e)
    dr, drn = duration_rank(e, history)
    er, ern = excess_rank(e, history)
    out = conditional_outlook(e, history, reference, horizons)
    d["duration_rank"], d["duration_rank_n"] = _r(dr, 1), drn
    d["excess_rank"], d["excess_rank_n"] = _r(er, 1), ern
    d["outlook"] = {
        "n": out["n"],
        "median_remaining_days": _r(out["median_remaining_days"], 1),
        "forward": {str(h): {"median": _r(v["median"], 4), "n": v["n"]}
                    for h, v in out["forward"].items()},
        "rows": [
            {"start": r["start"].isoformat(), "reached_at": r["reached_at"].isoformat(),
             "exit": r["exit"].isoformat(), "remaining_days": int(r["remaining_days"]),
             "forward": {str(h): _r(v, 4) for h, v in r["forward"].items()}}
            for r in out["rows"]
        ],
    }
    return d


# ── orchestrator ──────────────────────────────────────────────────────────────


def build_persistence_payload(
    load_series: Callable[[str], pd.Series],
    metrics: list[Metric],
    fields: dict[str, FieldDef],
    config: PersistenceConfig,
    events: list[MarketEvent],
) -> dict:
    """Assemble the JSON-safe persistence payload (pure; only calls load_series)."""
    cache: dict[str, pd.Series] = {}

    def get(mid: str) -> pd.Series:
        if mid not in cache:
            cache[mid] = _clean(load_series(mid))
        return cache[mid]

    by_id = {m.id: m for m in metrics}
    exclude = set(config.exclude)
    yoy = set(config.yoy_return)
    horizons = tuple(config.horizons_days)

    def label_of(mid: str) -> str:
        return _label(by_id[mid]) if mid in by_id else mid

    reference = get(config.reference_series)

    # per-metric percentile inputs
    pcts: dict[str, pd.Series] = {}
    order: list[Metric] = []
    for m in metrics:
        if m.id in exclude:
            continue
        raw = get(m.id)
        if raw.empty:
            continue
        base = _clean(rolling_return(raw, 365)) if m.id in yoy else raw
        p = fixed_percentiles(base)
        if len(p) <= m.min_history:
            continue
        pcts[m.id] = p
        order.append(m)

    out_metrics = []
    threshold_notes: list[str] = []
    for m in order:
        p = pcts[m.id]
        eh = m.flag_high_pct if m.flag_high_pct is not None else config.default_enter_high
        xh = eh - config.hysteresis
        el = m.flag_low_pct if m.flag_low_pct is not None else config.default_enter_low
        xl = el + config.hysteresis
        eps: list[Episode] = []
        if eh <= el:
            threshold_notes.append(f"{m.id}: both sides skipped (enter_high <= enter_low).")
        else:
            if xh <= 0:
                threshold_notes.append(f"{m.id}: high side skipped (exit threshold <= 0).")
            else:
                eps += detect_episodes(m.id, p, "high", eh, xh)
            if xl >= 100:
                threshold_notes.append(f"{m.id}: low side skipped (exit threshold >= 100).")
            else:
                eps += detect_episodes(m.id, p, "low", el, xl)
        eps.sort(key=lambda e: (e.start, e.side))
        wk = _weekly(p)
        ongoing = [e for e in eps if e.ongoing]
        closed = [e for e in eps if not e.ongoing]
        out_metrics.append({
            "id": m.id, "label": _label(m), "category": m.category.value,
            "field": m.field, "polarity": m.polarity.value, "cadence": m.cadence.value,
            "transform": "yoy_return" if m.id in yoy else "level",
            "enter_high": eh, "exit_high": xh, "enter_low": el, "exit_low": xl,
            "dates": _iso(wk.index), "pct": _fl(wk.to_numpy(), nd=1),
            "last_date": get(m.id).index[-1].date().isoformat(), "stale": False,
            "episodes": [_ep(e) for e in eps],
            "current": _episode_with_context(ongoing[-1], eps, reference, horizons)
            if ongoing else None,
            "last_episode": _ep(closed[-1]) if closed else None,
        })

    # heatmap
    heat: dict = {"dates": [], "rows": []}
    if pcts:
        lo = min(p.index[0] for p in pcts.values())
        hi = max(p.index[-1] for p in pcts.values())
        grid = pd.date_range(lo, hi + pd.Timedelta(days=6), freq="W-FRI")
        gdays = _epoch_days(grid)
        pos_in_yaml = {m.id: i for i, m in enumerate(metrics)}

        def key(m: Metric) -> tuple[int, int]:
            c = m.category.value
            return (_CATEGORY_ORDER.index(c) if c in _CATEGORY_ORDER else len(_CATEGORY_ORDER),
                    pos_in_yaml[m.id])

        rows = []
        for m in sorted(order, key=key):
            z = _asof_values(pcts[m.id], gdays, max_age_days(m))
            rows.append({"id": m.id, "label": _label(m), "category": m.category.value,
                         "transform": "yoy_return" if m.id in yoy else "level",
                         "z": _fl(z, nd=1)})
        heat = {"dates": _iso(grid), "rows": rows}

    # curve inversion
    curves = []
    for cid in config.curve_series:
        s = get(cid)
        if s.empty:
            continue
        eps = raw_threshold_episodes(cid, s, 0.0, "low", config.curve_merge_gap_days)
        wk = _weekly(s)
        last_day = s.index[-1].date()
        closed = [e for e in eps if not e.ongoing]
        cur_ep = eps[-1] if eps and eps[-1].ongoing else None
        lastc = closed[-1] if closed else None
        curves.append({
            "id": cid, "label": label_of(cid),
            "dates": _iso(wk.index), "values": _fl(wk.to_numpy(), sig=4),
            "episodes": [_ep(e) for e in eps],
            "current": {
                "inverted": cur_ep is not None,
                "days_inverted": cur_ep.duration_days if cur_ep else None,
                "days_since_last_end": (last_day - lastc.exit).days
                if (lastc and cur_ep is None) else None,
                "last_episode": _ep(lastc) if lastc else None,
            },
        })

    # syndrome
    synd = _build_syndrome(get, by_id, config)

    # acceleration
    accel = []
    for aid in config.acceleration_series:
        s = get(aid)
        if s.empty:
            continue
        a = acceleration(s, window=config.acceleration_window)
        if a.empty:
            continue
        accel.append({"id": aid, "label": label_of(aid), "dates": _iso(a.index),
                      "curvature": _fl(a["curvature"], sig=4),
                      "tstat": _fl(a["tstat"], sig=4), "slope": _fl(a["slope"], sig=4)})

    # run-ups
    runs = []
    for rid in config.runup_series:
        s = get(rid)
        if s.empty:
            continue
        r = rolling_return(s, config.runup_window_days).dropna()
        eps = raw_threshold_episodes(rid, r, config.runup_threshold, "high",
                                     RUNUP_MERGE_GAP_DAYS)
        wk = _weekly(r)
        runs.append({"id": rid, "label": label_of(rid), "dates": _iso(wk.index),
                     "ret": _fl(wk.to_numpy(), nd=4), "episodes": [_ep(e) for e in eps]})

    # breadth
    breadth = _build_breadth(fields, by_id, pcts, config)

    # drawdowns
    dds = []
    for did in config.drawdown_series:
        s = get(did)
        if len(s) < 2:
            continue
        items = [{"peak": d.peak.isoformat(), "trough": d.trough.isoformat(),
                  "recovery": d.recovery.isoformat() if d.recovery else None,
                  "depth": _r(d.depth, 4), "bear": d.bear}
                 for d in drawdowns(s, config.drawdown_min_depth)]
        dds.append({"id": did, "label": label_of(did), "items": items})

    asof_dates = [s.index[-1] for s in cache.values() if not s.empty]
    asof = max(asof_dates).date().isoformat() if asof_dates else None
    if asof_dates:
        asof_d = max(asof_dates).date()
        for row, m in zip(out_metrics, order, strict=True):
            last = date.fromisoformat(row["last_date"])
            row["stale"] = (asof_d - last).days > max_age_days(m)

    return {
        "asof": asof,
        "reference": {"id": config.reference_series, "label": label_of(config.reference_series)},
        "method": {
            "percentile": "full_sample",
            "enter_high_default": config.default_enter_high,
            "enter_low_default": config.default_enter_low,
            "hysteresis": config.hysteresis,
            "breadth_threshold": config.breadth_threshold,
            "breadth_share": config.breadth_share,
            "notes": [
                "Percentiles are full-sample (vs. all history), so they contain look-ahead: "
                "a descriptive view, not what was knowable at the time.",
                "Hysteresis: an episode starts at the enter threshold and only ends once the "
                "percentile falls back past the exit threshold, so brief dips do not split it.",
                "Excess area = points beyond the enter threshold x calendar days "
                "(duration and intensity combined).",
                "Few independent episodes exist since 2008: ranks and outlooks are "
                "descriptive, not statistically robust, and not forecasts.",
                "Acceleration t-stats use classical OLS standard errors on autocorrelated "
                "residuals: not a calibrated significance, read as a relative signal only.",
                f"Breadth episodes: gaps of up to {BREADTH_MERGE_GAP_DAYS} days are merged and "
                f"completed episodes shorter than {BREADTH_MIN_DAYS} days are dropped "
                "(ongoing ones are kept); the share series itself is unsmoothed.",
                *threshold_notes,
            ],
        },
        "metrics": out_metrics,
        "heatmap": heat,
        "curve_inversion": curves,
        "syndrome": synd,
        "acceleration": accel,
        "run_ups": runs,
        "breadth": breadth,
        "drawdowns": dds,
        "events": [
            {"id": ev.id, "label": ev.label, "kind": ev.kind,
             "start": ev.start.isoformat(),
             "end": ev.end.isoformat() if ev.end else None,
             "region": ev.region, "note": ev.note}
            for ev in events
        ],
    }


def _build_syndrome(
    get: Callable[[str], pd.Series], by_id: dict[str, Metric], config: PersistenceConfig
) -> dict | None:
    cape = get("shiller_cape_us")
    spx = get("sp500_close")
    aaii = get("aaii_bull_bear_spread")
    if cape.empty and spx.empty and aaii.empty:
        return None

    def age(mid: str, default: int) -> int:
        return max_age_days(by_id[mid]) if mid in by_id else default

    inputs: dict[str, tuple[pd.Series, int]] = {}
    if not cape.empty:
        inputs["overvalued"] = (fixed_percentiles(cape), age("shiller_cape_us", 75))
    if len(spx) > 200:
        ext = (spx / spx.rolling(200).mean() - 1.0).dropna()
        inputs["overbought"] = (fixed_percentiles(ext), age("sp500_close", 7))
    if len(aaii) >= 4:
        sm = aaii.rolling(4).mean().dropna()
        inputs["overbullish"] = (fixed_percentiles(sm), age("aaii_bull_bear_spread", 21))
    inputs = {k: v for k, v in inputs.items() if not v[0].empty}
    if not inputs:
        return None
    lo = min(p.index[0] for p, _ in inputs.values())
    hi = max(p.index[-1] for p, _ in inputs.values())
    cal = pd.date_range(lo.normalize(), hi.normalize(), freq="D")
    cdays = _epoch_days(cal)
    frame = pd.DataFrame(index=cal, columns=["overvalued", "overbought", "overbullish"],
                         dtype=float)
    for name, (p, a) in inputs.items():
        frame[name] = _asof_values(p, cdays, a)
    syn = syndrome(frame, config.syndrome_threshold)
    syn = syn[syn["available"] > 0]
    if syn.empty:
        return None
    num = syn.astype(int)
    wk = num.resample("W-FRI").last().dropna()
    eps = raw_threshold_episodes("syndrome", syn["count"].astype(float), 3.0, "high")
    counts = syn["count"].to_numpy()
    last = counts[-1]
    changed = np.nonzero(counts != last)[0]
    run_start = int(changed[-1]) + 1 if len(changed) else 0
    days_in_state = int((syn.index[-1] - syn.index[run_start]).days)
    return {
        "definition": (
            f"Own definition, loosely inspired by Hussman's overvalued-overbought-overbullish "
            f"syndrome (not his method). Overvalued = Shiller CAPE percentile, overbought = "
            f"S&P 500 distance from its 200-observation average, overbullish = 4-week mean AAII "
            f"bull-bear spread; each is a full-sample percentile, 'on' at >= "
            f"{config.syndrome_threshold:g}. Count = how many are on."
        ),
        "dates": _iso(wk.index),
        "overvalued": [bool(x) for x in wk["overvalued"]],
        "overbought": [bool(x) for x in wk["overbought"]],
        "overbullish": [bool(x) for x in wk["overbullish"]],
        "count": [int(x) for x in wk["count"]],
        "available": [int(x) for x in wk["available"]],
        "episodes": [_ep(e) for e in eps],
        "current": {"count": int(last), "days_in_state": days_in_state},
    }


def _build_breadth(
    fields: dict[str, FieldDef], by_id: dict[str, Metric],
    pcts: dict[str, pd.Series], config: PersistenceConfig,
) -> list[dict]:
    out = []
    for fid, fdef in fields.items():
        for block in _BLOCKS:
            ids = [i for i in getattr(fdef, block) if i in pcts and i in by_id]
            if len(ids) < 2:
                continue
            lo = min(pcts[i].index[0] for i in ids).normalize()
            hi = max(pcts[i].index[-1] for i in ids).normalize()
            cal = pd.date_range(lo, hi, freq="D")
            cdays = _epoch_days(cal)
            cols = {}
            for i in ids:
                m = by_id[i]
                v = _asof_values(pcts[i], cdays, max_age_days(m))
                if _oriented_pct(m, 0.0, block) != 0.0:
                    v = 100.0 - v
                cols[i] = v
            br = block_breadth(pd.DataFrame(cols, index=cal), config.breadth_threshold)
            share = br["share"].dropna()
            if share.empty:
                continue
            enter = config.breadth_share * 100.0
            eps = _merge_episodes(
                detect_episodes(f"{fid}.{block}", share * 100.0, "high",
                                enter, enter - config.hysteresis),
                "high", BREADTH_MERGE_GAP_DAYS)
            eps = [
                replace(e, peak=e.peak / 100.0, excess_area=e.excess_area / 100.0)
                for e in eps if e.ongoing or e.duration_days >= BREADTH_MIN_DAYS
            ]
            wk = br.resample("W-FRI").last().dropna(subset=["share"])
            cur = eps[-1] if eps and eps[-1].ongoing else None
            out.append({
                "field": fid, "field_label": fdef.label, "block": block,
                "dates": _iso(wk.index), "share": _fl(wk["share"].to_numpy(), nd=4),
                "n": [int(x) for x in wk["n"]],
                "episodes": [_ep(e) for e in eps],
                "current": _ep(cur) if cur else None,
            })
    return out
