"""How many days each research row has failed to fetch, kept between runs.

One JSON file: Notion page id -> {"days": [ISO dates], "error": last error}. A day counts once, so
the unit's retries and a short outage cannot retire a row.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any, Dict, Iterable

from pipeline.summarize_daily import state_file


MAX_FAILED_DAYS = 3


def _parse(entry: Dict[str, Any]) -> Dict[str, Any]:
    return {"days": sorted({date.fromisoformat(d).isoformat() for d in entry["days"]}),
            "error": str(entry.get("error", ""))}


class FetchAttempts:
    def __init__(self, path: Path, today: date) -> None:
        self._path = path
        self._today = today.isoformat()
        self._rows = state_file.load(path, _parse)

    def count(self, page_id: str) -> int:
        return len(self._rows.get(page_id, {}).get("days", []))

    def error(self, page_id: str) -> str:
        return self._rows.get(page_id, {}).get("error", "")

    def exhausted(self, page_id: str) -> bool:
        return self.count(page_id) >= MAX_FAILED_DAYS

    def record_failure(self, page_id: str, error: str) -> int:
        days = sorted({*self._rows.get(page_id, {}).get("days", []), self._today})
        self._rows[page_id] = {"days": days, "error": error}
        state_file.save(self._path, self._rows)
        return len(days)

    def clear(self, page_id: str) -> None:
        if self._rows.pop(page_id, None) is not None:
            state_file.save(self._path, self._rows)

    def keep_only(self, page_ids: Iterable[str]) -> None:
        """Forget rows that left the queue: one that comes back starts with a fresh count, even if
        the retirement write had reached Notion but its answer was lost."""
        gone = set(self._rows) - set(page_ids)
        if gone:
            for page_id in gone:
                del self._rows[page_id]
            state_file.save(self._path, self._rows)
