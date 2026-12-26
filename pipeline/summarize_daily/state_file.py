"""Small JSON files the daily brief keeps between runs: Notion page id -> entry.

Neither a missing, a corrupt nor an unwritable file fails the run.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable, Dict


def load(path: Path, parse_entry: Callable[[Any], Any]) -> Dict[str, Any]:
    try:
        return {page_id: parse_entry(entry) for page_id, entry in json.loads(path.read_text()).items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        print(f"!! {path.name} unreadable, starting empty: {type(exc).__name__}: {exc}", flush=True)
        return {}


def save(path: Path, rows: Dict[str, Any]) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(rows, indent=1))
        os.replace(tmp, path)
    except OSError as exc:
        print(f"!! {path.name} not saved: {type(exc).__name__}: {exc}", flush=True)
