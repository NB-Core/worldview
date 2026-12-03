"""Shiller ie_data.xls fetcher + multpl→Shiller fallback (network mocked)."""

from __future__ import annotations

import io
from datetime import date

import openpyxl
import pandas as pd
import pytest
import requests
import responses

from worldview.fetchers import FetchError
from worldview.fetchers.fallback import FallbackFetcher
from worldview.fetchers.multpl import BASE_URL as MULTPL_BASE
from worldview.fetchers.multpl import MultplFetcher
from worldview.fetchers.registry import MULTPL_TO_SHILLER, default_registry
from worldview.fetchers.shiller import (
    HOME_URL,
    YALE_URL,
    ShillerDataFetcher,
    discover_download_url,
    extract_series,
    parse_ie_data,
)
from worldview.models import Cadence, Category, Metric, Polarity

HEADER = ["Date", "P", "D", "E", "CPI", "Fraction", "Rate GS10", "Price",
          "Dividend", "Price", "Earnings", "Earnings", "CAPE", "", "TR CAPE"]


def _row(date_v, p, d, e, cape):
    r: list[object] = [""] * len(HEADER)
    r[0], r[1], r[2], r[3], r[12] = date_v, p, d, e, cape
    return r


GRID: list[list[object]] = [
    ["Online Data Robert Shiller"] + [""] * 14,
    [""] * 15, [""] * 15, [""] * 15, [""] * 15, [""] * 15,
    ["", "Comp.", "Dividend", "Earnings"] + [""] * 11,
    HEADER,
    _row(2026.01, 6000.0, 80.0, 250.0, "NA"),     # CAPE NA early on
    _row(2026.09, 7000.0, 84.0, 280.0, 40.0),
    _row(2026.1, 7500.0, "", "", 41.0),            # October stored as 2026.1
    _row(2026.11, 7700.0, "NA", "NA", 42.5),       # November
    ["", "Nov price is Nov 12th close"] + [""] * 13,
]


def test_parse_dates_and_missing_values():
    df = parse_ie_data(GRID)
    assert list(df.index) == [
        pd.Timestamp("2026-01-01"), pd.Timestamp("2026-09-01"),
        pd.Timestamp("2026-10-01"), pd.Timestamp("2026-11-01"),
    ]
    assert pd.isna(df.loc["2026-01-01", "CAPE"])
    assert df.loc["2026-10-01", "CAPE"] == 41.0       # not mistaken for January
    assert pd.isna(df.loc["2026-10-01", "D"]) and pd.isna(df.loc["2026-11-01", "E"])


def test_parse_requires_header():
    with pytest.raises(FetchError):
        parse_ie_data([["x", "y"]])


def test_series_values_and_anchors():
    df = parse_ie_data(GRID)
    cape = extract_series(df, "cape")
    assert list(cape.index) == [pd.Timestamp(d) for d in
                                ("2026-09-01", "2026-10-01", "2026-11-01")]
    pe = extract_series(df, "pe")
    assert list(pe.index) == [pd.Timestamp("2026-01-01"), pd.Timestamp("2026-09-01")]
    assert pe.iloc[1] == pytest.approx(7000 / 280)
    dy = extract_series(df, "div_yield")
    assert list(dy.index) == [pd.Timestamp("2026-01-31"), pd.Timestamp("2026-09-30")]
    assert dy.iloc[1] == pytest.approx(84 / 7000 * 100)
    with pytest.raises(FetchError):
        extract_series(df, "nope")


def test_discovery_regex():
    html = ('<a class="x" href="//img1.wsimg.com/blobby/go/abc/downloads/def/'
            'ie_data.xls?ver=1760000000&amp;x=1">Download</a>')
    assert discover_download_url(html) == (
        "https://img1.wsimg.com/blobby/go/abc/downloads/def/ie_data.xls?ver=1760000000&x=1"
    )
    assert discover_download_url('<a href="/files/ie_data.xls">x</a>') == (
        "https://shillerdata.com/files/ie_data.xls"
    )
    assert discover_download_url("<a href='other.pdf'>x</a>") is None


def _xlsx_blob() -> bytes:
    wb = openpyxl.Workbook()
    wb.active.title = "Disclaimer"
    ws = wb.create_sheet("Data")
    for row in GRID:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _metric(ref, source="shiller", mid="m"):
    return Metric(id=mid, category=Category.VALUATION, field="overall",
                  source=source, source_ref=ref, polarity=Polarity.EXPENSIVE,
                  cadence=Cadence.MONTHLY)


FILE_URL = "https://img1.wsimg.com/x/ie_data.xls?ver=3"
HOME_HTML = '<a href="//img1.wsimg.com/x/ie_data.xls?ver=3">d</a>'


def _mock_ok():
    responses.add(responses.GET, HOME_URL, body=HOME_HTML)
    responses.add(responses.GET, FILE_URL, body=_xlsx_blob())


@responses.activate
def test_fetch_each_ref():
    _mock_ok()
    f = ShillerDataFetcher()
    assert f.fetch(_metric("cape"), date(2026, 10, 1)).tolist() == [41.0, 42.5]
    assert f.fetch(_metric("pe"), date(2026, 1, 1)).index[0] == pd.Timestamp("2026-01-01")


@responses.activate
def test_yale_fallback_order():
    responses.add(responses.GET, HOME_URL, body=HOME_HTML)
    responses.add(responses.GET, FILE_URL, body=requests.ConnectionError("reset"))
    responses.add(responses.GET, YALE_URL, body=_xlsx_blob())
    f = ShillerDataFetcher()
    assert len(f.fetch(_metric("cape"), date(2026, 1, 1))) == 3
    urls = [c.request.url for c in responses.calls]
    assert urls == [HOME_URL, FILE_URL, YALE_URL]


@responses.activate
def test_yale_used_when_home_down_and_all_fail_message():
    responses.add(responses.GET, HOME_URL, status=503)
    responses.add(responses.GET, YALE_URL, body=requests.ConnectionError("reset"))
    with pytest.raises(FetchError, match="Shiller data unavailable"):
        ShillerDataFetcher().fetch(_metric("cape"), date(2026, 1, 1))


@responses.activate
def test_single_download_for_three_metrics():
    _mock_ok()
    f = ShillerDataFetcher()
    for ref in ("cape", "pe", "div_yield"):
        f.fetch(_metric(ref), date(2026, 1, 1))
    assert f.downloads == 1
    assert [c.request.url for c in responses.calls].count(FILE_URL) == 1


# ── FallbackFetcher ───────────────────────────────────────────────────────────

CAPE_URL = f"{MULTPL_BASE}/shiller-pe/table/by-month"
MULTPL_HTML = ('<table id="datatable"><tr><td>Oct 1, 2026</td><td>99.0</td></tr></table>')


def _fb(db=None):
    return FallbackFetcher(MultplFetcher(), ShillerDataFetcher(), MULTPL_TO_SHILLER, db=db)


@responses.activate
def test_primary_ok_untouched():
    responses.add(responses.GET, CAPE_URL, body=MULTPL_HTML)
    fb = _fb()
    s = fb.fetch(_metric("shiller-pe", "multpl"), date(2026, 1, 1))
    assert s.tolist() == [99.0] and fb.notes == []
    assert len(responses.calls) == 1


@responses.activate
def test_fallback_append_only(tmp_db):
    responses.add(responses.GET, CAPE_URL, body=requests.ConnectionError("refused"))
    _mock_ok()
    m = _metric("shiller-pe", "multpl", mid="shiller_cape_us")
    tmp_db.upsert_metric(m)
    tmp_db.upsert_observations(
        m.id, pd.Series([40.0], index=pd.DatetimeIndex(["2026-10-01"]))
    )
    fb = _fb(tmp_db)
    s = fb.fetch(m, date(2008, 1, 1))
    assert list(s.index) == [pd.Timestamp("2026-11-01")] and s.iloc[0] == 42.5
    assert len(fb.notes) == 1 and "used Shiller data (shillerdata.com): 1 new" in fb.notes[0]
    assert fb.drain_notes() and fb.notes == []


@responses.activate
def test_fallback_full_series_without_db():
    responses.add(responses.GET, CAPE_URL, status=404)
    _mock_ok()
    s = _fb().fetch(_metric("shiller-pe", "multpl"), date(2026, 1, 1))
    assert len(s) == 3


@responses.activate
def test_unmapped_slug_reraises():
    responses.add(responses.GET, f"{MULTPL_BASE}/foo/table/by-month", status=404)
    with pytest.raises(FetchError, match="multpl fetch failed"):
        _fb().fetch(_metric("foo", "multpl"), date(2026, 1, 1))


@responses.activate
def test_both_fail_names_both_causes():
    responses.add(responses.GET, CAPE_URL, status=404)
    responses.add(responses.GET, HOME_URL, status=503)
    responses.add(responses.GET, YALE_URL, status=500)
    with pytest.raises(FetchError) as ei:
        _fb().fetch(_metric("shiller-pe", "multpl"), date(2026, 1, 1))
    msg = str(ei.value)
    assert "multpl failed" in msg and "fallback failed" in msg and "multpl.com" in msg


@responses.activate
def test_multpl_does_not_retry_connection_error():
    responses.add(responses.GET, CAPE_URL, body=requests.ConnectionError("refused"))
    with pytest.raises(FetchError):
        MultplFetcher().fetch(_metric("shiller-pe", "multpl"), date(2026, 1, 1))
    assert len(responses.calls) == 1


def test_registry_wires_fallback(tmp_db):
    from worldview.config import load_settings

    reg = default_registry(load_settings(), db=tmp_db)
    assert isinstance(reg.get("multpl"), FallbackFetcher)
    assert isinstance(reg.get("shiller"), ShillerDataFetcher)


DIV_URL = f"{MULTPL_BASE}/s-p-500-dividend-yield/table/by-month"


@pytest.mark.parametrize("stored", ["2026-09-30", "2026-09-01", "2026-09-15"])
@responses.activate
def test_fallback_append_only_compares_by_month(tmp_db, stored):
    """div_yield is month-end anchored; whatever day the stored row uses,
    a month that is already stored must not be appended again."""
    responses.add(responses.GET, DIV_URL, body=requests.ConnectionError("refused"))
    _mock_ok()
    m = _metric("s-p-500-dividend-yield", "multpl", mid="sp500_div_yield")
    tmp_db.upsert_metric(m)
    tmp_db.upsert_observations(m.id, pd.Series([1.2], index=pd.DatetimeIndex([stored])))
    fb = _fb(tmp_db)
    assert fb.fetch(m, date(2008, 1, 1)).empty
    assert ": 0 new observations" in fb.notes[0]


@responses.activate
def test_multpl_page_without_table_triggers_fallback():
    responses.add(responses.GET, CAPE_URL, body="<html>please verify you are human</html>")
    with pytest.raises(FetchError, match="no data table"):
        MultplFetcher().fetch(_metric("shiller-pe", "multpl"), date(2026, 1, 1))
    _mock_ok()
    fb = _fb()
    assert len(fb.fetch(_metric("shiller-pe", "multpl"), date(2026, 1, 1))) == 3
    assert len(fb.notes) == 1


@responses.activate
def test_fallback_maps_full_multpl_url():
    url_ref = f"{MULTPL_BASE}/shiller-pe/table/by-month"
    responses.add(responses.GET, CAPE_URL, status=404)
    _mock_ok()
    assert len(_fb().fetch(_metric(url_ref, "multpl"), date(2026, 1, 1))) == 3


def test_notes_reach_snapshot_result(monkeypatch, tmp_path):
    """Fallback notes surface in SnapshotResult.notes and the runs log."""
    import worldview.snapshot as snap

    class _Reg:
        def fetch(self, metric, start):
            return pd.Series(dtype=float)

        def drain_notes(self):
            return ["multpl unavailable for x (refused); used Shiller data: 1 new observations"]

    from worldview.store import Database

    db = Database(tmp_path / "t.db")
    db.init_schema()
    res = snap.run_snapshot(cadence="daily", only=["__none__"], db=db, registry=_Reg())
    assert res.notes and "used Shiller data" in res.notes[0]
    with db.connect() as conn:
        log_text = conn.execute("SELECT log FROM runs ORDER BY run_id DESC LIMIT 1").fetchone()[0]
    assert "used Shiller data" in log_text
