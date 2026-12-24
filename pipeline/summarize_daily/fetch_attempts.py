"""How many days each research row has failed to fetch, kept between runs.

One JSON file: Notion page id -> {"days": [ISO dates], "error": last error}. A day counts once, so
the unit's retries and a short outage cannot retire a row.
"""
from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path
from typing import Any, Dict, Iterable


MAX_FAILED_DAYS = 3


def _load(path: Path) -> Dict[str, Dict[str, Any]]:
    try:
        raw = json.loads(path.read_text())
        return {
            page_id: {"days": sorted({date.fromisoformat(d).isoformat() for d in entry["days"]}),
                      "error": str(entry.get("error", ""))}
            for page_id, entry in raw.items()
        }
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        print(f"!! Fetch attempts file unreadable, counting from zero: {type(exc).__name__}: {exc}", flush=True)
        return {}


class FetchAttempts:
    def __init__(self, path: Path, today: date) -> None:
        self._path = path
        self._today = today.isoformat()
        self._rows = _load(path)

    def count(self, page_id: str) -> int:
        return len(self._rows.get(page_id, {}).get("days", []))

    def error(self, page_id: str) -> str:
        return self._rows.get(page_id, {}).get("error", "")

    def exhausted(self, page_id: str) -> bool:
        return self.count(page_id) >= MAX_FAILED_DAYS

    def record_failure(self, page_id: str, error: str) -> int:
        days = sorted({*self._rows.get(page_id, {}).get("days", []), self._today})
        self._rows[page_id] = {"days": days, "error": error}
        self._save()
        return len(days)

    def clear(self, page_id: str) -> None:
        if self._rows.pop(page_id, None) is not None:
            self._save()

    def keep_only(self, page_ids: Iterable[str]) -> None:
        """Forget rows that left the queue: one that comes back starts with a fresh count, even if
        the retirement write had reached Notion but its answer was lost."""
        gone = set(self._rows) - set(page_ids)
        if gone:
            for page_id in gone:
                del self._rows[page_id]
            self._save()

    def _save(self) -> None:
        tmp = self._path.with_name(f"{self._path.name}.{os.getpid()}.tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(self._rows, indent=1))
            os.replace(tmp, self._path)
        except OSError as exc:
            print(f"!! Fetch attempts not saved: {type(exc).__name__}: {exc}", flush=True)
