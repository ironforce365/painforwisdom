"""Subscription-backed LLM caller.

Rides Gonzalo's Max plan via the claude CLI headless mode (no Anthropic API key).
See memory: subscription_cli_judge. The single LLM seam for the eval package —
tests monkeypatch ``subprocess`` (here) or ``call_llm`` (in callers) so logic
runs offline.
"""
from __future__ import annotations

import json
import os
import subprocess

from shared.perf import perf_step

DEFAULT_MODEL = "claude-sonnet-4-6"
# Healthy classifier/judge calls run 5–10s. The old hardcoded 120s meant that
# with the API unreachable every gate/guard call blocked for two full minutes
# on top of an already-failed turn (2026-07-04 outage). Env-tunable for ops.
_DEFAULT_TIMEOUT_S = 60.0


def _timeout_s() -> float:
    return float(os.environ.get("COACH_LLM_TIMEOUT_S", _DEFAULT_TIMEOUT_S))


_EFFORTS = {"low", "medium", "high", "xhigh", "max"}


def _effort() -> str | None:
    """Reasoning effort for the gate/guard/judge subprocess calls.

    OFF by default (no ``--effort`` passed → CLI default) so this never silently
    shifts the grounding-judge calibration. The 2026-07-04 review (R6) recommends
    ``COACH_LLM_EFFORT=low`` to shave ~2–4s off these bounded entailment/
    classification calls once a calibration re-check confirms it holds; flip the
    env to enable it, revert instantly if scores drift."""
    v = os.environ.get("COACH_LLM_EFFORT", "").strip().lower()
    return v if v in _EFFORTS else None


_KINDS = {"judge", "rewrite", "guard", "detect"}


def _kind(kind: str) -> str:
    """A fixed label for the perf line, never free text."""
    return kind if kind in _KINDS else "other"


class LLMError(RuntimeError):
    """Raised when the claude CLI call fails or returns an API error."""


def call_llm(*, system: str, user: str, model: str = DEFAULT_MODEL, kind: str = "other") -> str:
    """Call ``claude -p`` headless and return the model's text output.

    ``kind`` only labels the perf line (judge|rewrite|guard|detect; anything
    else is ``other``) so the per-call cost can be told apart in the logs.

    The CLI has no separate system-prompt flag in ``-p`` mode, so we frame the
    system instructions ahead of the user content in a single prompt.
    """
    prompt = f"{system}\n\n---\n\n{user}" if system else user
    cmd = ["claude", "-p", prompt, "--output-format", "json", "--model", model]
    effort = _effort()
    if effort:
        cmd += ["--effort", effort]
    try:
        # The single most diagnostic number for turn latency: each call is a full
        # `claude -p` CLI cold-start. Timing it tells us per-call cost AND how many
        # LLM calls a turn fires (judge = 1; + 1 per fallback rewrite).
        with perf_step("llm_subprocess", model=model, kind=_kind(kind)):
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_timeout_s())
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        raise LLMError(f"claude CLI call failed: {e}") from e
    if proc.returncode != 0:
        raise LLMError(f"claude CLI exit {proc.returncode}: {proc.stderr[:300]}")
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise LLMError(f"non-JSON CLI output: {proc.stdout[:300]}") from e
    if payload.get("is_error"):
        raise LLMError(f"CLI api error: {payload.get('api_error_status')}")
    return payload.get("result", "")
