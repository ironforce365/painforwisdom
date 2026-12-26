"""Per-run cost cap of the daily brief (`--max-cost-usd`).

`poc_brief_v2` sends each of its `call_llm` calls through `paid_call`. Inside `capped(guard)` a call whose
worst case would pass the cap is refused before it is made. Without a guard nothing is limited, so
the script's own `main()` runs as before.

Not covered, on purpose: the `claude -p` pre-summary of a source over 500,000 characters (up to 5
chunks and a merge). It is subscription billed, so it is neither checked nor added to the spend, and
it runs before the first check of that source.

`OverCapRows` remembers the rows of a brief that did not fit under a whole cap, so that they do not
use up the cap of every run.
"""
from __future__ import annotations

import contextvars
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, Optional, Set

from pipeline import pricing
from pipeline.summarize_daily import state_file


# Under the usual 4 characters per token, so the estimate errs on the expensive side.
_BYTES_PER_TOKEN = 3
# Message framing and the identity block call_llm adds under subscription billing.
_OVERHEAD_TOKENS = 100


class CostCapReached(Exception):
    """The next paid call was refused. Not a fetch failure and not a crash."""


def worst_case_usd(model: str, system_prompt: str, user_message: str, max_tokens: int) -> Optional[float]:
    """Upper estimate of one call; None when the model has no price. The system prompt is a cache write."""
    system, user = (len(t.encode("utf-8")) // _BYTES_PER_TOKEN + 1 for t in (system_prompt, user_message))
    return pricing.cost(model, user + _OVERHEAD_TOKENS, max_tokens, 0, system)


def call_cost_usd(result: Dict[str, Any], model: str, worst: float) -> float:
    """What a completed call counts against the cap. This function is the whole counting rule for call_llm.

    call_llm reports 0.0 both when the price is unknown and for each of its subscription-billed calls. Both
    count at API-equivalent prices, as in the console; without usable tokens, the worst case.
    """
    reported = result.get("cost_usd") or 0.0
    if reported > 0:
        return reported
    tokens, output = result.get("input_tokens") or 0, result.get("output_tokens") or 0
    if not tokens and not output:
        return worst
    read, write = result.get("cache_read_tokens") or 0, result.get("cache_creation_tokens") or 0
    # input_tokens already holds both cache counts (pipeline/llm.py, _extract_usage).
    priced = pricing.cost(model, max(0, tokens - read - write), output, read, write)
    return worst if priced is None else priced


class CostGuard:
    def __init__(self, cap_usd: float) -> None:
        self.cap_usd = cap_usd
        self.spent_usd = 0.0
        self.stop_reason = ""  # set once, when the cap refused a call or a brief
        self.no_price = False  # the stop came from a missing price: no cap is high enough

    def _stop(self, refused: str) -> None:
        self.stop_reason = f"Cost cap reached: cap {self.cap_usd:.2f} USD, spent {self.spent_usd:.4f} USD, {refused}"
        print(f"!! {self.stop_reason}", flush=True)

    def call(self, fn: Callable[..., Dict[str, Any]], step: str, **kwargs: Any) -> Dict[str, Any]:
        model = kwargs["model"]
        worst = worst_case_usd(model, kwargs["system_prompt"], kwargs["user_message"], kwargs["max_tokens"])
        if worst is None or self.spent_usd + worst > self.cap_usd:
            self.no_price = worst is None
            price = "no price in config/pricing.json" if worst is None else f"worst case {worst:.4f} USD"
            self._stop(f"refused call: {step} ({model}, {price})")
            raise CostCapReached(self.stop_reason)
        result = fn(**kwargs)
        self.spent_usd += call_cost_usd(result, model, worst)
        return result

    def allows_another_brief(self, average_usd: float) -> bool:
        """False, with the stop recorded, when a brief of average cost would pass the cap."""
        if self.spent_usd + average_usd <= self.cap_usd:
            return True
        self._stop(f"next brief not started (average brief {average_usd:.4f} USD)")
        return False


_GUARD: contextvars.ContextVar[Optional[CostGuard]] = contextvars.ContextVar("brief_cost_guard", default=None)


@contextmanager
def capped(guard: CostGuard) -> Iterator[None]:
    token = _GUARD.set(guard)
    try:
        yield
    finally:
        _GUARD.reset(token)


def paid_call(fn: Callable[..., Dict[str, Any]], step: str, **kwargs: Any) -> Dict[str, Any]:
    guard = _GUARD.get()
    return fn(**kwargs) if guard is None else guard.call(fn, step, **kwargs)


class OverCapRows:
    """Rows that wait for a higher cap. One JSON file: Notion page id -> the cap they did not fit under.

    Removing a row's entry releases it too.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._caps: Dict[str, float] = state_file.load(path, float)

    def waiting(self, page_ids: Iterable[str], cap_usd: float) -> Set[str]:
        return {p for p in page_ids if p in self._caps and cap_usd <= self._caps[p]}

    def remember(self, page_ids: Iterable[str], cap_usd: float) -> None:
        self._caps.update(dict.fromkeys(page_ids, cap_usd))
        state_file.save(self._path, self._caps)

    def keep_only(self, page_ids: Iterable[str]) -> None:
        """Forget rows that left the queue."""
        kept = {p: self._caps[p] for p in page_ids if p in self._caps}
        if kept != self._caps:
            self._caps = kept
            state_file.save(self._path, kept)
