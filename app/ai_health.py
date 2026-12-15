"""How often Gemini failed (C5, DESIGN section 30), so the Manager's 10:15 summary says so.

Every failed Gemini call (reading a request, a reply, or a Manager's sheet edit) adds one to the
`_failures` row `ai:<yyyy-mm-dd>` with the last error type (Timeout, NotConfigured, a status such
as 404 or 429). Recording never raises: a counter must not stop a request. Low confidence is not
a failure (the AI answered; the rules simply took over).
"""

from __future__ import annotations

import logging
import threading
from datetime import date, datetime, timedelta

from app import clock
from app.models import FailureRow
from app.sheets import SheetStore

logger = logging.getLogger("grc.ai_health")

_PREFIX = "ai:"
_last = threading.local()  # the reply reader's last error in this request (see `note_error`)


def note_error(error_type: str) -> None:
    """The reply reader's outcome for this request: an error type, or "" when it answered."""
    _last.error = error_type


def last_error() -> str:
    return getattr(_last, "error", "")


def record(store: SheetStore, error_type: str, now: datetime | None = None) -> None:
    """One failed Gemini call. Never raises."""
    now = now or clock.now()
    key = f"{_PREFIX}{now.date().isoformat()}"
    try:
        previous = store.failures().get(key)
        count = (previous.count if previous else 0) + 1
        store.upsert_failure(
            FailureRow(key=key, count=count, last_error=error_type or "Error", last_at=now)
        )
    except Exception as error:
        logger.error("ai_health_not_saved", extra={"error_type": type(error).__name__})


def recent(store: SheetStore, today: date) -> tuple[int, str]:
    """(failed calls yesterday and today, the latest error type)."""
    try:
        rows = store.failures()
    except Exception:
        return 0, ""
    days = [f"{_PREFIX}{(today - timedelta(days=n)).isoformat()}" for n in (1, 0)]
    found = [rows[key] for key in days if key in rows]
    if not found:
        return 0, ""
    latest = max(found, key=lambda row: row.last_at or datetime.min.replace(tzinfo=clock.TZ))
    return sum(row.count for row in found), latest.last_error


WHAT_IT_MEANS = {
    "NotConfigured": "the service has no Gemini key (or Vertex settings)",
    "Timeout": "Gemini did not answer in time",
    "404": "the model name in Config 'AI model' does not exist",
    "403": "the key is refused or the location is not supported",
    "401": "the key is invalid",
    "429": "the Gemini quota is used up",
    "400": "the request was refused; from Hong Kong usually 'location not supported'",
    "InvalidResponse": "Gemini answered in the wrong shape",
    "EmptyAnswer": "Gemini answered with nothing",
}


def summary_section(store: SheetStore, today: date) -> list[tuple[str, list[str]]]:
    """The Manager's alert, first in the 10:15 summary; empty when Gemini is fine."""
    failed, error = recent(store, today)
    if not failed:
        return []
    meaning = next((text for code, text in WHAT_IT_MEANS.items() if code in error), "")
    return [
        (
            "ALERT: Gemini (AI) is failing",
            [
                f"{failed} Gemini call(s) failed since yesterday; last error: {error}"
                + (f" ({meaning})" if meaning else ""),
                "Requests are still logged and updates still work with the fixed commands, but "
                "replies in plain words are not understood until it is fixed.",
                "IT: run scripts/smoke_gemini.py in Cloud Shell and check the Gemini key, quota "
                "and Config 'AI model'.",
            ],
        )
    ]
