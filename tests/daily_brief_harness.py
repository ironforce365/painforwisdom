"""Offline world for whole runs of `pipeline.summarize_daily`: a Notion table in memory, a fetch map,
a stub LLM and a Telegram outbox. Used by the test_summarize_daily_* files that run main()."""
from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from pipeline.scripts import poc_brief_v2
from pipeline.summarize_daily import __main__ as m
from pipeline.summarize_daily import brief_writer, clusterer, fetcher, notion_state

DAY1, DAY2, DAY3, DAY4 = (date(2026, 1, d) for d in (1, 2, 3, 4))
_TYPES = {"Title": "title", "Type": "select", "Status": "select", "Reachable": "select",
          "Source URL": "url", "Alt Source URL": "url"}


def _prop(kind: str, value: str) -> dict:
    if kind == "url":
        return {"type": kind, kind: value or None}
    if kind == "select":
        return {"type": kind, kind: {"name": value}}
    return {"type": kind, kind: [{"plain_text": value}]}


class World:
    def __init__(self, monkeypatch: Any, root: Path) -> None:
        self.root = root
        self.pages: dict[str, dict[str, str]] = {}
        self.sources: dict[str, Any] = {}  # url -> text, or the exception a fetch raises
        self.fetched: list[str] = []
        self.llm_calls: list[dict] = []
        self.llm: Any = lambda **kw: {"text": "stub", "cost_usd": 0.05}
        self.messages: list[str] = []
        self.notion_error: Exception | None = None
        reports = root / "reports"
        self.over_cap_file = reports / "daily-brief-over-cap.json"
        self.attempts_file = reports / "daily-brief-fetch-attempts.json"
        for target, name, value in (
            (m, "STATE_ROOT", root), (m, "DAILY_LOG", reports / "runs.jsonl"),
            (m, "ALERT_STATE", reports / "alert.json"), (m, "FETCH_ATTEMPTS", self.attempts_file),
            (m, "OVER_CAP", self.over_cap_file),
            (brief_writer, "STATE_ROOT", root), (brief_writer, "CACHE_DIR", root / "briefs" / ".cache"),
            (brief_writer, "fetch_url", self._fetch),
            (fetcher, "DENYLIST_FILE", root / "denylist.txt"),
            (poc_brief_v2, "STATE_ROOT", root), (poc_brief_v2, "VAULT_PATH", root / "vault"),
            (poc_brief_v2, "call_llm", self._call_llm),
            (clusterer, "query_research_tasks", self._query),
            (notion_state, "get_client", lambda: SimpleNamespace(pages=SimpleNamespace(update=self._update))),
            (notion_state, "NOTION_PACING_S", 0), (notion_state, "STATE_ROOT", root),
        ):
            monkeypatch.setattr(target, name, value)
        monkeypatch.setattr("pipeline.telegram.send", lambda text, **_: self.messages.append(text) or 0)

    def add(self, page_id: str, source: str = "", alt: str = "", theme: str = "theme-a") -> None:
        self.pages[page_id] = {
            "Title": f"Title {page_id}", "Type": "Paper", "Status": "To Read/Listen", "Reachable": "yes",
            "Coaching Theme": theme, "Research Angle": "angle", "Source URL": source, "Alt Source URL": alt,
        }

    def run(self, today: date, *args: str) -> int:
        return m.main(["--apply", *args], today=today)

    def _query(self, **_: Any):
        for page_id, props in list(self.pages.items()):
            yield {"id": page_id, "properties": {k: _prop(_TYPES.get(k, "rich_text"), v) for k, v in props.items()}}

    def _update(self, page_id: str, properties: dict) -> None:
        if self.notion_error:
            raise self.notion_error
        for name, value in properties.items():
            text = value["select"]["name"] if "select" in value else value["rich_text"][0]["text"]["content"]
            self.pages[page_id][name] = text

    def _fetch(self, url: str) -> str:
        self.fetched.append(url)
        result = self.sources.get(url, "source text " * 30)
        if isinstance(result, Exception):
            raise result
        return result

    def _call_llm(self, **kw: Any) -> dict:
        self.llm_calls.append(kw)
        return self.llm(**kw)
