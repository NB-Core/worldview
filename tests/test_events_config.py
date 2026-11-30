"""Loaders for config/events.yaml and config/persistence.yaml."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from worldview.config import (
    config_dir,
    load_events,
    load_metrics,
    load_persistence_config,
)
from worldview.models import PersistenceConfig


def _w(tmp_path: Path, name: str, text: str) -> Path:
    p = tmp_path / name
    p.write_text(text)
    return p


def test_events_valid_sorted_and_string_dates(tmp_path):
    p = _w(tmp_path, "e.yaml", """
events:
  - {id: b, label: B, kind: event, start: "2010-05-06", region: us}
  - {id: a, label: A, kind: crisis, start: 2008-01-01, end: 2009-01-01, note: n}
""")
    ev = load_events(p)
    assert [e.id for e in ev] == ["a", "b"]
    assert ev[0].end == date(2009, 1, 1) and ev[0].region == "global"
    assert ev[1].start == date(2010, 5, 6) and ev[1].end is None


def test_events_missing_file(tmp_path):
    assert load_events(tmp_path / "nope.yaml") == []


@pytest.mark.parametrize("body", [
    "{id: x, label: X, kind: bogus, start: 2010-01-01}",
    "{id: x, label: X, kind: event, start: 2010-01-01, region: asia}",
    "{id: x, label: X, kind: crisis, start: 2010-02-01, end: 2010-01-01}",
    "{id: x, label: X, kind: crisis, start: 2010-02-01, end: 2010-02-01}",
    "{id: x, label: X, kind: crisis, start: 2010-02-01, end: null}",
    "{id: x, label: X, kind: event, start: 2010-02-01, bogus: 1}",
    "{id: 5, label: X, kind: event, start: 2010-02-01}",
    "{id: '', label: X, kind: event, start: 2010-02-01}",
    "{id: x, label: 7, kind: event, start: 2010-02-01}",
    "notadict",
    "{id: x, label: X, kind: crisis, start: 2010-02-01}",
    "{id: x, label: X, kind: event, start: 2010-02-01, end: 2010-03-01}",
    "{id: x, label: X, kind: event, start: notadate}",
    "{id: x, kind: event, start: 2010-01-01}",
])
def test_events_validation_errors(tmp_path, body):
    p = _w(tmp_path, "e.yaml", f"events:\n  - {body}\n")
    with pytest.raises(ValueError):
        load_events(p)


def test_events_duplicate_ids(tmp_path):
    row = "  - {id: x, label: X, kind: event, start: 2010-01-01}\n"
    p = _w(tmp_path, "e.yaml", "events:\n" + row + row)
    with pytest.raises(ValueError, match="duplicate"):
        load_events(p)


def test_persistence_valid(tmp_path):
    p = _w(tmp_path, "p.yaml", """
reference_series: foo
yoy_return: [a, b]
horizons_days: [10, 20]
hysteresis: 5
""")
    c = load_persistence_config(p)
    assert c.reference_series == "foo"
    assert c.yoy_return == ("a", "b")
    assert c.horizons_days == (10, 20)
    assert c.hysteresis == 5


def test_persistence_missing_file(tmp_path):
    assert load_persistence_config(tmp_path / "nope.yaml") == PersistenceConfig()


@pytest.mark.parametrize("body", [
    "bogus_key: 1",
    "default_enter_high: 120",
    "default_enter_low: -5",
    "hysteresis: 0",
    "hysteresis: 45",
    "runup_window_days: 0",
    "acceleration_window: -1",
    "horizons_days: [0]",
    "yoy_return: notalist",
    "yoy_return: [1]",
    "horizons_days: [1.5]",
    "horizons_days: [true]",
    "hysteresis: null",
    "hysteresis: fast",
    "hysteresis: true",
    "runup_window_days: 1.5",
    "reference_series: 3",
    "yoy_return: [a]\nexclude: [a]",
])
def test_persistence_validation_errors(tmp_path, body):
    p = _w(tmp_path, "p.yaml", body + "\n")
    with pytest.raises(ValueError):
        load_persistence_config(p)


def test_shipped_files_load_and_reference_real_metrics():
    ids = {m.id for m in load_metrics()}
    cfg = load_persistence_config(config_dir() / "persistence.yaml")
    assert cfg.reference_series in ids
    for group in (cfg.yoy_return, cfg.exclude, cfg.runup_series,
                  cfg.acceleration_series, cfg.curve_series, cfg.drawdown_series):
        assert set(group) <= ids, set(group) - ids
    events = load_events(config_dir() / "events.yaml")
    assert len(events) > 30
    assert all(e.start <= date(2025, 6, 13) for e in events)


def test_events_structural_errors_and_empties(tmp_path):
    assert load_events(_w(tmp_path, "a.yaml", "")) == []
    assert load_events(_w(tmp_path, "b.yaml", "events:\n")) == []
    for name, body in (("c.yaml", "- a\n"), ("d.yaml", "events: 5\n")):
        with pytest.raises(ValueError):
            load_events(_w(tmp_path, name, body))


def test_events_region_null_defaults_global(tmp_path):
    p = _w(tmp_path, "e.yaml",
           "events:\n  - {id: x, label: X, kind: event, start: 2010-01-01, region: null}\n")
    assert load_events(p)[0].region == "global"


def test_persistence_empty_and_toplevel_list(tmp_path):
    assert load_persistence_config(_w(tmp_path, "a.yaml", "")) == PersistenceConfig()
    with pytest.raises(ValueError):
        load_persistence_config(_w(tmp_path, "b.yaml", "- a\n"))


def test_euro_debt_2010_dates():
    ev = {e.id: e for e in load_events(config_dir() / "events.yaml")}
    assert ev["euro_debt_2010"].start == date(2010, 4, 15)
    assert ev["euro_debt_2010"].end == date(2010, 5, 25)
