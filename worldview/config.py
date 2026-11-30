"""Config loading: YAML metric/field registry + .env API keys.

This module is the *only* place YAML/env files are read. Everything else
takes already-parsed `Metric` / `FieldDef` objects. That keeps fetchers and
analysis decoupled from on-disk format and makes them trivial to test.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from dataclasses import fields as dc_fields
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path

import yaml
from dotenv import load_dotenv

from .models import (
    Cadence,
    Category,
    FieldDef,
    MarketEvent,
    Metric,
    PersistenceConfig,
    Polarity,
)

# ── Paths ─────────────────────────────────────────────────────────────────────

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def config_dir() -> Path:
    """Return the directory containing metrics.yaml / fields.yaml.

    Honors `WORLDVIEW_CONFIG_DIR` if set, else `<project>/config`.
    """
    override = os.getenv("WORLDVIEW_CONFIG_DIR")
    return Path(override) if override else PROJECT_ROOT / "config"


def db_path() -> Path:
    """Return the SQLite DB path. Honors `WORLDVIEW_DB_PATH`."""
    override = os.getenv("WORLDVIEW_DB_PATH")
    if override:
        return Path(override)
    return PROJECT_ROOT / "worldview" / "store" / "worldview.db"


# ── Settings ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Settings:
    """Resolved runtime settings."""

    fred_api_key: str | None
    eia_api_key: str | None
    db_path: Path
    config_dir: Path


def load_settings(env_file: Path | None = None) -> Settings:
    """Load settings from `.env` (if present) + environment.

    Args:
        env_file: optional override path to a .env file (used by tests).
    """
    if env_file is not None:
        load_dotenv(env_file, override=True)
    else:
        load_dotenv(PROJECT_ROOT / ".env", override=False)

    return Settings(
        fred_api_key=os.getenv("FRED_API_KEY") or None,
        eia_api_key=os.getenv("EIA_API_KEY") or None,
        db_path=db_path(),
        config_dir=config_dir(),
    )


# ── Metric registry ───────────────────────────────────────────────────────────


def _parse_directions(raw: dict) -> dict[str, int]:
    if any(k not in {"valuation", "sentiment", "macro_risk", "price_momentum"}
           or type(v) is not int or v not in {-1, 1} for k, v in raw.items()):
        raise ValueError("score_directions requires block: +1 or -1")
    return dict(raw)


def _parse_metric(row: dict) -> Metric:
    """Parse one YAML row into a `Metric`. Raises `ValueError` on bad input."""
    if int(row.get("min_history", 20)) < 1 or (row.get("max_age_days") is not None and row["max_age_days"] < 1):
        raise ValueError("history and age limits must be positive")
    try:
        return Metric(
            id=row["id"],
            category=Category(row["category"]),
            field=row.get("field", "overall"),
            source=row["source"],
            source_ref=row["source_ref"],
            polarity=Polarity(row["polarity"]),
            cadence=Cadence(row["cadence"]),
            weight=float(row.get("weight", 1.0)),
            flag_high_pct=row.get("flag_high_pct"),
            flag_low_pct=row.get("flag_low_pct"),
            min_history=int(row.get("min_history", 20)),
            max_age_days=row.get("max_age_days"),
            score_directions=_parse_directions(row.get("score_directions", {})),
            notes=row.get("notes", "") or "",
        )
    except KeyError as e:
        raise ValueError(f"metric row missing required key {e!s}: {row!r}") from e


def load_metrics(path: Path | None = None) -> list[Metric]:
    """Load and validate the metric registry.

    Args:
        path: explicit path to metrics.yaml; defaults to `config_dir()/metrics.yaml`.

    Returns:
        List of Metric objects. Order matches the YAML file.
    """
    p = path or config_dir() / "metrics.yaml"
    raw = yaml.safe_load(p.read_text())
    rows = raw.get("metrics", []) if raw else []
    metrics = [_parse_metric(row) for row in rows]
    _check_unique_ids(metrics)
    return metrics


def _check_unique_ids(metrics: list[Metric]) -> None:
    seen: set[str] = set()
    for m in metrics:
        if m.id in seen:
            raise ValueError(f"duplicate metric id: {m.id!r}")
        seen.add(m.id)


def load_fields(path: Path | None = None) -> dict[str, FieldDef]:
    """Load field rollups from `fields.yaml`."""
    p = path or config_dir() / "fields.yaml"
    raw = yaml.safe_load(p.read_text())
    rows = (raw or {}).get("fields", {})
    out: dict[str, FieldDef] = {}
    for fid, fdef in rows.items():
        out[fid] = FieldDef(
            id=fid,
            label=fdef.get("label", fid),
            valuation=list(fdef.get("valuation") or []),
            sentiment=list(fdef.get("sentiment") or []),
            price_momentum=list(fdef.get("price_momentum") or []),
            concentration=list(fdef.get("concentration") or []),
            macro_risk=list(fdef.get("macro_risk") or []),
        )
    return out


def load_score_weights(path: Path | None = None) -> dict[str, float]:
    """Load the Worldview Score weights (valuation/sentiment/macro_risk)."""
    p = path or config_dir() / "fields.yaml"
    raw = yaml.safe_load(p.read_text()) or {}
    weights = raw.get("worldview_score_weights") or {}
    # sane defaults if missing
    return {
        "valuation": float(weights.get("valuation", 0.4)),
        "sentiment": float(weights.get("sentiment", 0.3)),
        "macro_risk": float(weights.get("macro_risk", 0.3)),
    }


def load_sentiment_mode(path: Path | None = None) -> str:
    """Load `worldview_sentiment_mode` from fields.yaml.

    Returns "penalize_greed" or "penalize_extremes". Anything else falls
    back to the default to keep the dashboard from crashing on a typo.
    """
    p = path or config_dir() / "fields.yaml"
    raw = yaml.safe_load(p.read_text()) or {}
    mode = raw.get("worldview_sentiment_mode", "penalize_greed")
    return mode if mode in ("penalize_greed", "penalize_extremes") else "penalize_greed"


# ── Persistence layer (events + tunables) ─────────────────────────────────────

_EVENT_KINDS = {"crisis", "recession", "event"}
_EVENT_REGIONS = {"us", "eu", "global"}


def _to_date(value: object, what: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError as e:
            raise ValueError(f"{what}: invalid date {value!r}") from e
    raise ValueError(f"{what}: invalid date {value!r}")


_EVENT_KEYS = {"id", "label", "kind", "start", "end", "region", "note"}


def _parse_event(row: object) -> MarketEvent:
    if not isinstance(row, dict):
        raise ValueError(f"event row must be a mapping: {row!r}")
    unknown = sorted(set(row) - _EVENT_KEYS, key=str)
    if unknown:
        raise ValueError(f"unknown event keys: {unknown}")
    try:
        eid, label, kind = row["id"], row["label"], row["kind"]
        start_raw = row["start"]
    except KeyError as e:
        raise ValueError(f"event row missing required key {e!s}: {row!r}") from e
    for name, val in (("id", eid), ("label", label)):
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"event {name} must be a non-empty string: {val!r}")
    if kind not in _EVENT_KINDS:
        raise ValueError(f"event {eid!r}: invalid kind {kind!r}")
    region = row.get("region")
    if region is None:
        region = "global"
    if region not in _EVENT_REGIONS:
        raise ValueError(f"event {eid!r}: invalid region {region!r}")
    start = _to_date(start_raw, f"event {eid!r} start")
    end_raw = row.get("end")
    end = None if end_raw is None else _to_date(end_raw, f"event {eid!r} end")
    if kind == "event" and end is not None:
        raise ValueError(f"event {eid!r}: single-day events must not have an end")
    if kind != "event" and end is None:
        raise ValueError(f"event {eid!r}: {kind} requires an end date")
    if end is not None and end <= start:
        raise ValueError(f"event {eid!r}: end {end} must be after start {start}")
    return MarketEvent(id=eid, label=label, kind=kind, start=start, end=end,
                       region=region, note=str(row.get("note") or ""))


def load_events(path: Path | None = None) -> list[MarketEvent]:
    """Load curated market events from `events.yaml`, sorted by start date.

    A missing file yields `[]`. Raises `ValueError` on invalid content.
    """
    p = path or config_dir() / "events.yaml"
    if not p.exists():
        return []
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    if raw is None:
        return []
    if not isinstance(raw, dict):
        raise ValueError("events config must be a mapping")
    rows = raw.get("events")
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise ValueError("'events' must be a list")
    events = [_parse_event(row) for row in rows]
    seen: set[str] = set()
    for e in events:
        if e.id in seen:
            raise ValueError(f"duplicate event id: {e.id!r}")
        seen.add(e.id)
    return sorted(events, key=lambda e: (e.start, e.id))


_TUPLE_FIELDS = {
    "yoy_return", "exclude", "horizons_days", "runup_series",
    "acceleration_series", "curve_series", "drawdown_series",
}
_INT_FIELDS = {"runup_window_days", "acceleration_window", "curve_merge_gap_days"}


def _is_num(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def load_persistence_config(path: Path | None = None) -> PersistenceConfig:
    """Load `persistence.yaml` into a `PersistenceConfig`.

    A missing file yields defaults. Unknown keys and invalid values raise
    `ValueError`.
    """
    p = path or config_dir() / "persistence.yaml"
    if not p.exists():
        return PersistenceConfig()
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    if raw is None:
        return PersistenceConfig()
    if not isinstance(raw, dict):
        raise ValueError("persistence config must be a mapping")
    known = {f.name for f in dc_fields(PersistenceConfig)}
    unknown = sorted(set(raw) - known, key=str)
    if unknown:
        raise ValueError(f"unknown persistence config keys: {unknown}")
    kwargs: dict[str, object] = {}
    for k, v in raw.items():
        if v is None:
            raise ValueError(f"persistence config {k!r} must not be null")
        if k in _TUPLE_FIELDS:
            if not isinstance(v, (list, tuple)):
                raise ValueError(f"persistence config {k!r} must be a list")
            want_int = k == "horizons_days"
            for item in v:
                ok = (isinstance(item, int) and not isinstance(item, bool)
                      if want_int else isinstance(item, str))
                if not ok:
                    raise ValueError(
                        f"persistence config {k!r} has invalid element {item!r}")
            v = tuple(v)
        elif k == "reference_series":
            if not isinstance(v, str) or not v:
                raise ValueError("reference_series must be a non-empty string")
        elif k in _INT_FIELDS:
            if not isinstance(v, int) or isinstance(v, bool):
                raise ValueError(f"persistence config {k!r} must be an integer")
        elif not _is_num(v):
            raise ValueError(f"persistence config {k!r} must be a number")
        kwargs[k] = v
    cfg = PersistenceConfig(**kwargs)
    _validate_persistence(cfg)
    return cfg


def _validate_persistence(c: PersistenceConfig) -> None:
    for name in ("default_enter_high", "default_enter_low", "breadth_threshold",
                 "syndrome_threshold"):
        if not 0 <= getattr(c, name) <= 100:
            raise ValueError(f"{name} must be within 0..100")
    if not 0 <= c.breadth_share <= 1:
        raise ValueError("breadth_share must be within 0..1")
    if c.hysteresis <= 0:
        raise ValueError("hysteresis must be > 0")
    if c.breadth_share * 100.0 - c.hysteresis <= 0:
        raise ValueError(
            "breadth_share*100 - hysteresis must be > 0 (breadth episodes could never end)")
    if not c.default_enter_high - c.hysteresis > c.default_enter_low + c.hysteresis:
        raise ValueError("require enter_high - hysteresis > enter_low + hysteresis")
    overlap = sorted(set(c.yoy_return) & set(c.exclude))
    if overlap:
        raise ValueError(f"ids in both yoy_return and exclude: {overlap}")
    if any(h <= 0 for h in c.horizons_days):
        raise ValueError("horizons_days must be positive")
    for name in ("runup_window_days", "acceleration_window", "curve_merge_gap_days"):
        if getattr(c, name) <= 0:
            raise ValueError(f"{name} must be positive")
    if c.runup_threshold <= 0 or c.drawdown_min_depth <= 0:
        raise ValueError("runup_threshold and drawdown_min_depth must be positive")


@lru_cache(maxsize=1)
def cached_metrics() -> list[Metric]:
    """Cached `load_metrics()` for hot paths (e.g. webapp)."""
    return load_metrics()
