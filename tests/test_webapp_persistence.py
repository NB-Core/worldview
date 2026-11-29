"""Web-layer tests for the display-only /persistence view.

The persistence endpoints must be strictly read-only: they never create,
migrate or write the SQLite file.
"""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from worldview.config import load_metrics
from worldview.store import Database

TOP_KEYS = {"asof", "reference", "method", "metrics", "heatmap", "curve_inversion",
            "syndrome", "acceleration", "run_ups", "breadth", "drawdowns", "events"}


def _series(n: int, seed: int, end_extreme: bool) -> pd.Series:
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range(end="2026-10-30", periods=n)
    vals = 20 + np.cumsum(rng.normal(0, 0.4, n))
    if end_extreme:
        vals[-250:] = np.linspace(vals.max(), vals.max() + 40, 250)  # ends at the all-time high
    return pd.Series(vals, index=idx)


@pytest.fixture
def db_file(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "wv.db"
    monkeypatch.setenv("WORLDVIEW_DB_PATH", str(path))
    by_id = {m.id: m for m in load_metrics()}
    db = Database(path)
    db.init_schema()
    for mid, seed, ext in (("vix", 1, True), ("sp500_close", 2, False), ("us_2s10s", 3, False)):
        db.upsert_metrics([by_id[mid]])
        s = _series(2500, seed, ext)
        if mid == "sp500_close":
            s = s + 100 + np.arange(len(s)) * 0.02
        db.upsert_observations(mid, s)
    from worldview.webapp import main
    main._cache.clear()
    return path


@pytest.fixture
def client(db_file) -> TestClient:
    from worldview.webapp.main import app
    return TestClient(app)


def test_persistence_page_html(client):
    r = client.get("/persistence")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert "Persistence" in r.text
    assert "/static/overlays.js" in r.text


def test_persistence_json_current_episode(client):
    r = client.get("/api/persistence.json")
    assert r.status_code == 200
    body = r.json()
    assert TOP_KEYS <= set(body)
    by = {m["id"]: m for m in body["metrics"]}
    assert "vix" in by
    cur = by["vix"]["current"]
    assert cur is not None and cur["ongoing"] and cur["side"] == "high"
    assert cur["duration_days"] > 0
    assert body["asof"] == "2026-10-30"
    assert body["heatmap"]["rows"] and body["heatmap"]["dates"]


def test_events_json_structure(client):
    body = client.get("/api/events.json").json()
    assert set(body) == {"events", "drawdowns"}
    assert body["events"], "curated events.yaml should be exposed"
    assert {"id", "label", "kind", "start", "end", "region", "note"} <= set(body["events"][0])
    assert [d["id"] for d in body["drawdowns"]] == ["sp500_close"]
    for it in body["drawdowns"][0]["items"]:
        assert {"peak", "trough", "recovery", "depth", "bear"} <= set(it)


def test_prices_endpoint_whitelisted(client):
    body = client.get("/api/persistence_prices.json?ids=sp500_close,vix").json()
    assert [s["id"] for s in body["series"]] == ["sp500_close"]


def test_history_still_ok(client):
    r = client.get("/history")
    assert r.status_code == 200
    assert "overlays.js" in r.text


def test_gzip_applied(client):
    r = client.get("/api/persistence.json", headers={"Accept-Encoding": "gzip"})
    assert r.headers.get("content-encoding") == "gzip"


def test_database_untouched(client, db_file):
    before_bytes = db_file.read_bytes()
    before_mtime = os.stat(db_file).st_mtime_ns
    for url in ("/persistence", "/api/persistence.json", "/api/events.json",
                "/api/persistence_prices.json?ids=sp500_close"):
        assert client.get(url).status_code == 200
    assert db_file.read_bytes() == before_bytes
    assert os.stat(db_file).st_mtime_ns == before_mtime
    assert {p.name for p in db_file.parent.iterdir()} <= {"wv.db", "wv.db-shm", "wv.db-wal"}


def test_missing_db_gives_empty_payload_and_no_file(tmp_path, monkeypatch):
    missing = tmp_path / "nope" / "missing.db"
    monkeypatch.setenv("WORLDVIEW_DB_PATH", str(missing))
    from worldview.webapp import main
    main._cache.clear()
    c = TestClient(main.app)
    r = c.get("/api/persistence.json")
    assert r.status_code == 200
    body = r.json()
    assert body["metrics"] == [] and body["asof"] is None
    assert body["heatmap"] == {"dates": [], "rows": []}
    assert c.get("/api/events.json").json()["drawdowns"] == []
    assert c.get("/persistence").status_code == 200
    assert not missing.exists() and not missing.parent.exists()


def test_cache_returns_identical_payload(client, db_file):
    from worldview.webapp import main
    a = client.get("/api/persistence.json")
    assert main._cache["persistence"][0] is not None
    stored = main._cache["persistence"][1]
    b = client.get("/api/persistence.json")
    assert a.content == b.content
    assert main._cache["persistence"][1] is stored  # not recomputed


def test_cache_invalidates_when_db_changes(client, db_file):
    from worldview.webapp import main
    first = main._persistence_body()
    db = Database(db_file)
    db.upsert_observations("vix", pd.Series([1.0], index=pd.to_datetime(["2026-11-02"])))
    assert main._persistence_body() is not first
