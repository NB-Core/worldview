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
    assert set(body) >= TOP_KEYS
    by = {m["id"]: m for m in body["metrics"]}
    assert "vix" in by
    cur = by["vix"]["current"]
    assert cur is not None and cur["ongoing"] and cur["side"] == "high"
    assert cur["duration_days"] > 0
    assert body["asof"] == "2026-10-30"
    assert body["heatmap"]["rows"] and body["heatmap"]["dates"]


def test_events_json_structure(client):
    body = client.get("/api/events.json").json()
    assert set(body) == {"events", "drawdowns", "error"}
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


# ── hardening ─────────────────────────────────────────────────────────────────


def _make_db(path: Path, seed: int = 1) -> None:
    by_id = {m.id: m for m in load_metrics()}
    path.parent.mkdir(parents=True, exist_ok=True)
    db = Database(path)
    db.init_schema()
    db.upsert_metrics([by_id["vix"]])
    db.upsert_observations("vix", _series(600, seed, True))


def test_cache_sees_uncheckpointed_wal_commit(client, db_file):
    """Committed writes can sit in -wal without touching the main file."""
    import sqlite3

    from worldview.webapp import main
    first = main._persistence_body()
    w = sqlite3.connect(db_file)
    try:
        w.execute("PRAGMA journal_mode=WAL")
        w.execute("PRAGMA wal_autocheckpoint=0")
        w.commit()
        before = main._persistence_body()
        w.execute("INSERT OR REPLACE INTO observations (metric_id, date, value) "
                  "VALUES ('vix', '2026-11-02', 1.0)")
        w.commit()
        assert Path(str(db_file) + "-wal").exists()
        after = main._persistence_body()
        assert after is not before and after != first
        assert b"2026-11-02" in after
    finally:
        w.close()


def test_special_characters_in_db_path(tmp_path, monkeypatch):
    weird = tmp_path / "dir with ? and # and %25" / "wv?x#y.db"
    _make_db(weird)
    monkeypatch.setenv("WORLDVIEW_DB_PATH", str(weird))
    from worldview.webapp import main
    body = TestClient(main.app).get("/api/persistence.json").json()
    assert body["error"] is None
    assert any(m["id"] == "vix" for m in body["metrics"])


def test_switching_db_path_between_requests(tmp_path, monkeypatch):
    from worldview.webapp import main
    c = TestClient(main.app)
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    _make_db(a)
    monkeypatch.setenv("WORLDVIEW_DB_PATH", str(a))
    assert c.get("/api/persistence.json").json()["metrics"]
    monkeypatch.setenv("WORLDVIEW_DB_PATH", str(tmp_path / "none.db"))
    assert c.get("/api/persistence.json").json()["metrics"] == []
    _make_db(b)
    monkeypatch.setenv("WORLDVIEW_DB_PATH", str(b))
    assert c.get("/api/persistence.json").json()["metrics"]


def test_config_touch_forces_recompute(client, tmp_path, monkeypatch):
    import shutil

    from worldview import config as cfg
    from worldview.webapp import main
    cdir = tmp_path / "cfg"
    shutil.copytree(cfg.config_dir(), cdir)
    monkeypatch.setenv("WORLDVIEW_CONFIG_DIR", str(cdir))
    first = main._persistence_body()
    assert main._persistence_body() is first
    f = cdir / "persistence.yaml"
    st = f.stat()
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    assert main._persistence_body() is not first


def test_readonly_connection_rejects_writes(db_file):
    import sqlite3
    conn = sqlite3.connect(db_file.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO observations (metric_id, date, value) VALUES ('vix','2030-01-01',1)")
    finally:
        conn.close()


def test_corrupt_db_reports_error(tmp_path, monkeypatch):
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"this is not a sqlite database" * 50)
    monkeypatch.setenv("WORLDVIEW_DB_PATH", str(bad))
    from worldview.webapp import main
    r = TestClient(main.app).get("/api/persistence.json")
    assert r.status_code == 200
    body = r.json()
    assert body["metrics"] == []
    assert body["error"] and "database read failed" in body["error"]


def test_dotenv_db_path_is_loaded_by_persistence_routes(tmp_path, monkeypatch):
    """WORLDVIEW_DB_PATH set only in `.env` must be honoured by the persistence routes."""
    import worldview.config as cfg
    from worldview.webapp import main

    db_path = tmp_path / "dotenv.db"
    db = Database(db_path)
    db.init_schema()
    vix = next(m for m in load_metrics() if m.id == "vix")
    db.upsert_metrics([vix])
    db.upsert_observations("vix", _series(2500, 7, True))
    (tmp_path / ".env").write_text(f"WORLDVIEW_DB_PATH={db_path}\n")

    monkeypatch.delenv("WORLDVIEW_DB_PATH", raising=False)
    real_config = cfg.config_dir()
    monkeypatch.setattr(cfg, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("WORLDVIEW_CONFIG_DIR", str(real_config))
    # load_dotenv writes os.environ; register the key with monkeypatch so it is restored.
    monkeypatch.setattr(os, "environ", os.environ.copy())
    main._cache.clear()

    r = TestClient(main.app).get("/api/persistence.json")
    assert r.status_code == 200
    assert {m["id"] for m in r.json()["metrics"]} == {"vix"}
    main._cache.clear()


def test_dotenv_config_dir_is_loaded_by_persistence_routes(tmp_path, monkeypatch):
    """WORLDVIEW_CONFIG_DIR set only in `.env` must be honoured (metric set proves which config)."""
    import yaml

    import worldview.config as cfg
    from worldview.webapp import main

    real = cfg.config_dir()
    rows = yaml.safe_load((real / "metrics.yaml").read_text())["metrics"]
    cdir = tmp_path / "cfg"
    cdir.mkdir()
    (cdir / "metrics.yaml").write_text(
        yaml.safe_dump({"metrics": [r for r in rows if r["id"] == "vix"]}))
    (cdir / "fields.yaml").write_text("fields: {}\n")

    db_path = tmp_path / "wv.db"
    db = Database(db_path)
    db.init_schema()
    vix = next(m for m in load_metrics() if m.id == "vix")
    db.upsert_metrics([vix])
    db.upsert_observations("vix", _series(2500, 9, True))
    (tmp_path / ".env").write_text(f"WORLDVIEW_CONFIG_DIR={cdir}\n")

    monkeypatch.setenv("WORLDVIEW_DB_PATH", str(db_path))
    monkeypatch.delenv("WORLDVIEW_CONFIG_DIR", raising=False)
    monkeypatch.setattr(cfg, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(os, "environ", os.environ.copy())
    main._cache.clear()

    r = TestClient(main.app).get("/api/persistence.json")
    assert r.status_code == 200
    assert {m["id"] for m in r.json()["metrics"]} == {"vix"}
    main._cache.clear()
