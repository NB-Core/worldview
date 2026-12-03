"""Primary-then-fallback fetcher with an append-only fallback.

Used for `multpl` → Shiller's own data file. The two sources differ slightly
(multpl: monthly average / intramonth points; Shiller: month-start price), so
when the fallback is used we return only observations strictly AFTER the
metric's last stored date and never rewrite existing history.
"""

from __future__ import annotations

import dataclasses
import logging
import re
from datetime import date

import pandas as pd
import requests

from ..models import Metric
from ..store import Database
from .base import Fetcher, FetchError

log = logging.getLogger(__name__)


def _short(e: BaseException) -> str:
    msg = str(e).replace("\n", " ")
    return msg if len(msg) <= 120 else msg[:117] + "..."


def _slug(source_ref: str) -> str:
    """Normalise a multpl ref: full URL or `<slug>/table/...` → bare slug."""
    ref = re.sub(r"^https?://[^/]+", "", source_ref.strip()).strip("/")
    return ref.split("/table", 1)[0].strip("/")


class FallbackFetcher(Fetcher):
    """Call `primary`; on failure map `source_ref` via `ref_map` and call `fallback`."""

    def __init__(
        self,
        primary: Fetcher,
        fallback: Fetcher,
        ref_map: dict[str, str],
        db: Database | None = None,
        fallback_label: str = "Shiller data (shillerdata.com)",
    ) -> None:
        self.source_name = primary.source_name
        self._primary = primary
        self._fallback = fallback
        self._ref_map = ref_map
        self._db = db
        self._label = fallback_label
        self.notes: list[str] = []

    def drain_notes(self) -> list[str]:
        notes, self.notes = self.notes, []
        return notes

    def fetch(self, metric: Metric, start: date) -> pd.Series:
        try:
            return self._primary.fetch(metric, start)
        except (FetchError, requests.RequestException) as primary_err:
            mapped = self._ref_map.get(_slug(metric.source_ref))
            if mapped is None:
                raise
            fb_metric = dataclasses.replace(metric, source_ref=mapped)
            try:
                series = self._fallback.fetch(fb_metric, start)
            except (FetchError, requests.RequestException) as fb_err:
                raise FetchError(
                    f"{self.source_name} failed ({_short(primary_err)}) and "
                    f"fallback failed ({_short(fb_err)})"
                ) from fb_err

            if self._db is not None:
                last = self._db.latest_value(metric.id)
                if last is not None:
                    # Compare by calendar month: sources anchor months
                    # differently (1st vs month-end vs intramonth), and a
                    # month that is already stored must not be added again.
                    last_month = pd.Timestamp(last[0]).to_period("M")
                    series = series[series.index.to_period("M") > last_month]
            note = (
                f"{self.source_name} unavailable for {metric.id} "
                f"({_short(primary_err)}); used {self._label}: "
                f"{len(series)} new observations"
            )
            log.warning(note)
            self.notes.append(note)
            return series

