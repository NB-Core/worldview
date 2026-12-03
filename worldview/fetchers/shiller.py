"""Robert Shiller's `ie_data.xls` (US stock market data since 1871).

Shiller moved the file from Yale to https://shillerdata.com/. The download
link there carries a changing uuid/`?ver=` so we discover it from the home
page, then fall back to the old Yale URL.

`Metric.source_ref` selects the series:
    cape      → CAPE (Shiller P/E10)                         anchored 1st of month
    pe        → P / E (trailing, only where E is published)  anchored 1st of month
    div_yield → D / P * 100 (only where D is published)      anchored month-end

Anchoring mirrors how the multpl series are stored in the DB.

Layout of sheet `Data`: rows 0-6 are title text, row 7 the header (with
duplicate names — locate by position), data from row 8. `Date` is a float
`YYYY.MM` where October is `YYYY.1` (not `.10`), hence the `:.2f` parse.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from datetime import date
from html import unescape
from urllib.parse import urljoin

import pandas as pd
import requests
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from ..models import Metric
from ._excel import is_excel_blob, read_sheet_raw
from .base import Fetcher, FetchError

log = logging.getLogger(__name__)

HOME_URL = "https://shillerdata.com/"
YALE_URL = "https://www.econ.yale.edu/~shiller/data/ie_data.xls"
SHEET = "Data"
CACHE_TTL_S = 3600.0

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
}
_HREF_RE = re.compile(
    r"""href\s*=\s*["']([^"']*ie_data\.xls(?:\?[^"']*)?)["']""", re.IGNORECASE
)
SERIES = ("cape", "pe", "div_yield")


def discover_download_url(html: str, base: str = HOME_URL) -> str | None:
    """Find the `ie_data.xls` link in the shillerdata.com home page HTML."""
    m = _HREF_RE.search(html)
    if not m:
        return None
    return urljoin(base, unescape(m.group(1)))


def _parse_shiller_date(v: object) -> pd.Timestamp | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        year_s, month_s = f"{float(v):.2f}".split(".")
        year, month = int(year_s), int(month_s)
    except ValueError:
        return None
    if not (1800 <= year <= 2200 and 1 <= month <= 12):
        return None
    return pd.Timestamp(year=year, month=month, day=1)


def _num(v: object) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return float("nan")  # '', None, 'NA'
    return float(v)


def parse_ie_data(grid: list[list[object]]) -> pd.DataFrame:
    """Raw `Data` sheet grid → DataFrame[P, D, E, CAPE] indexed by month start."""
    header_row = next(
        (i for i, row in enumerate(grid)
         if row and str(row[0]).strip() == "Date"),
        None,
    )
    if header_row is None:
        raise FetchError("Shiller sheet: no 'Date' header row found")
    names = [str(c).strip() for c in grid[header_row]]
    try:
        cols = {"P": names.index("P"), "D": names.index("D"),
                "E": names.index("E"), "CAPE": names.index("CAPE")}
    except ValueError as e:
        raise FetchError(f"Shiller sheet: missing expected column ({e})") from e

    index: list[pd.Timestamp] = []
    rows: list[dict[str, float]] = []
    for row in grid[header_row + 1:]:
        ts = _parse_shiller_date(row[0]) if row else None
        if ts is None:
            continue  # free-text note rows etc.
        index.append(ts)
        rows.append({k: _num(row[c]) if c < len(row) else float("nan")
                     for k, c in cols.items()})
    if not rows:
        raise FetchError("Shiller sheet: no data rows parsed")
    df = pd.DataFrame(rows, index=pd.DatetimeIndex(index), columns=list(cols))
    return df[~df.index.duplicated(keep="last")].sort_index()


def extract_series(df: pd.DataFrame, ref: str) -> pd.Series:
    """Pick/derive one series from the parsed frame, with the right date anchor."""
    ref = ref.strip().lower()
    if ref == "cape":
        s = df["CAPE"]
    elif ref == "pe":
        s = df["P"] / df["E"].where(df["E"] > 0)
    elif ref == "div_yield":
        s = df["D"] / df["P"] * 100.0
        s.index = s.index + pd.offsets.MonthEnd(0)
    else:
        raise FetchError(f"unknown shiller series {ref!r}; use one of {SERIES}")
    return s.dropna().astype(float)


class ShillerDataFetcher(Fetcher):
    """Downloads Shiller's workbook once per hour and serves all series from it."""

    source_name = "shiller"

    def __init__(
        self,
        session: requests.Session | None = None,
        home_url: str = HOME_URL,
        yale_url: str = YALE_URL,
        timeout_s: float = 60.0,
        cache_ttl_s: float = CACHE_TTL_S,
    ) -> None:
        self._session = session or requests.Session()
        self._home = home_url
        self._yale = yale_url
        self._timeout = timeout_s
        self._ttl = cache_ttl_s
        self._lock = threading.Lock()
        self._cache: tuple[float, pd.DataFrame] | None = None
        self.downloads = 0  # successful downloads (observability / tests)

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=8),
        retry=retry_if_exception_type((requests.Timeout,)),
        reraise=True,
    )
    def _get(self, url: str) -> requests.Response:
        resp = self._session.get(url, headers=_HEADERS, timeout=self._timeout)
        resp.raise_for_status()
        return resp

    def _candidate_urls(self) -> list[str]:
        urls: list[str] = []
        try:
            found = discover_download_url(self._get(self._home).text, self._home)
            if found:
                urls.append(found)
            else:
                log.warning("no ie_data.xls link found on %s", self._home)
        except requests.RequestException as e:
            log.warning("shillerdata.com discovery failed: %s", e)
        urls.append(self._yale)
        return urls

    def _load(self) -> pd.DataFrame:
        with self._lock:
            now = time.monotonic()
            if self._cache and now - self._cache[0] < self._ttl:
                return self._cache[1]
            errors: list[str] = []
            for url in self._candidate_urls():
                try:
                    blob = self._get(url).content
                    if not is_excel_blob(blob):
                        raise FetchError("response is not an Excel file")
                    df = parse_ie_data(read_sheet_raw(blob, SHEET, source=url))
                except (requests.RequestException, FetchError) as e:
                    errors.append(f"{url}: {e}")
                    continue
                self.downloads += 1
                self._cache = (now, df)
                return df
            raise FetchError("Shiller data unavailable — " + "; ".join(errors))

    def fetch(self, metric: Metric, start: date) -> pd.Series:
        s = extract_series(self._load(), metric.source_ref)
        s.name = metric.id
        return s[s.index.date >= start]
