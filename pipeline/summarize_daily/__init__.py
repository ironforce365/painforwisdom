"""Daily summarizer subsystem (Phase 4).

Picks the most-pending reachable cluster from Notion Research Tasks, fetches
sources, renders 3 brief files (deep-dive / application / audio-prompts),
optionally uploads to NotebookLM via the Phase 6c publisher, and marks the
rows Summarized.

CLI:
    python -m pipeline.summarize_daily --dry-run
    python -m pipeline.summarize_daily --apply
    python -m pipeline.summarize_daily --apply --mcp-publish

Layout:
    __main__.py             # CLI orchestrator
    fetcher.py              # URL → clean text dispatcher
    clusterer.py            # Notion → row selection
    brief_writer.py         # rows → 3 brief files (delegates to v2 PoC)
    fetch_attempts.py       # failed fetch days per row
    cost_cap.py             # --max-cost-usd: refuses a paid call that could pass the cap; rows waiting for a higher one
    state_file.py           # the small JSON files both keep between runs
    notion_state.py         # mark rows Summarized, or not reachable
    notebooklm_publisher.py # Phase 6c MCP publisher
"""
