"""YouTube metadata (spec 2026-11-03-console-operability §7.2): writer → youtube_metadata → youtube_upload.

Calls ``youtube-upload-agent`` with the extraction report and the blog post, merges the channel default tags
and writes ``youtube-upload/metadata.json``. An empty title after one retry is a warning, never an exception:
the package then needs the user to fill it.

In an activity run (spec 2027-01-01-activity-source 5.1 to 5.3) the same call also chooses what the Short is made of,
and the node writes ``youtube-upload/short.mp4`` from it. No source, no Short: a skip with its reason.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from pipeline import video_preview
from pipeline.activity import decisions, inputs, short
from pipeline.contracts import assert_inputs
from pipeline.llm import call_llm
from pipeline.publish import package as publish_package
from pipeline.publish.specs import YOUTUBE_TAGS_MAX_CHARS, YOUTUBE_TITLE_MAX
from pipeline.publishing_config import current_profile, load
from pipeline.runtime import DEFAULT_MODEL, append_metric, load_agent_prompt, run_telemetry_path
from pipeline.state import State

TITLE_MAX = YOUTUBE_TITLE_MAX
TAGS_MAX_CHARS = YOUTUBE_TAGS_MAX_CHARS
LLM_ATTEMPTS = 2
MAX_TOKENS = 1000
_TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens", "cost_usd")


def skip_reason(state: State) -> Optional[str]:
    """Why this run has nothing to upload; shared with youtube_upload."""
    if state.get("validator_verdict") == "FAIL":
        return "validator FAIL"
    video = state.get("video_path", "")
    return None if video and Path(video).is_file() else "no video"


HELD = "the Short is published or being published, leaving it alone"


def _held(run_dir: Path) -> bool:
    """A publisher holds the package or has published it: its text and its file belong together and stay."""
    existing = publish_package.read(run_dir, "youtube")
    return bool(existing) and existing["status"] in {"published", "publishing"}


def drop_stale(run_dir: Path) -> None:
    """Remove the package and files of an attempt before this one: a skip leaves none, and a new choice must not meet the
    text of the old one (`kept_on_replay` would keep it). What is held stays."""
    if _held(run_dir):
        return
    for path in (publish_package.package_path(run_dir, "youtube"), short.file_for(run_dir),
                 run_dir / "youtube-upload" / "metadata.json"):
        path.unlink(missing_ok=True)


def _strip_json_fences(text: str) -> str:
    text = text.strip()
    fence = re.match(r"^```(?:json)?\s*(.+?)\s*```$", text, re.DOTALL)
    return fence.group(1).strip() if fence else text


def _parse_agent_response(text: str) -> Dict[str, Any]:
    body = _strip_json_fences(text)
    match = re.search(r"\{.*\}", body, re.DOTALL)  # a prose wrapper around the object is fine
    try:
        parsed = json.loads(match.group(0)) if match else {}
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def merge_tags(defaults: List[str], extras: List[str], *, limit: int = 25) -> List[str]:
    """Defaults first, deduped case-blind; a tag that would pass YouTube's 500-char total is left out."""
    seen: set[str] = set()
    merged: List[str] = []
    size = 0
    for tag in list(defaults or []) + list(extras or []):
        tag = tag.strip() if isinstance(tag, str) else ""
        if not tag or tag.lower() in seen or size + len(tag) > TAGS_MAX_CHARS:
            continue
        seen.add(tag.lower())
        merged.append(tag)
        size += len(tag)
        if len(merged) >= limit:
            break
    return merged


def _user_message(state: State) -> str:
    return (
        f"Video date: {state.get('video_date', '')}\n\n"
        f"## EXTRACTION REPORT\n```\n{state.get('extraction_report', '')}\n```\n\n"
        f"## BLOG POST TITLE\n{state.get('blog_post_title', '')}\n\n"
        f"## BLOG POST\n{state.get('blog_post_text', '')}\n"
    )


def _ask_agent(state: State, model: str) -> tuple[Dict[str, Any], Dict[str, Any], Optional[str], Optional[str]]:
    """Up to two calls until a title comes back. Returns (parsed, usage over all calls, warning, last stop_reason)."""
    # "## OUTPUT" holds the JSON format here, not file-writing steps: stripping it made the agent answer in prose.
    system_prompt = load_agent_prompt("youtube-upload-agent.md", strip_output_section=False)
    usage: Dict[str, Any] = {k: 0 for k in _TOKEN_FIELDS}
    usage["llm_calls"] = 0
    parsed: Dict[str, Any] = {}
    last = ""
    stop_reason: Optional[str] = None
    for _ in range(LLM_ATTEMPTS):
        usage["llm_calls"] += 1
        stop_reason = None
        try:
            result = call_llm(model, system_prompt, _user_message(state), max_tokens=MAX_TOKENS)
        except Exception as exc:  # noqa: BLE001 - a dead agent means the user fills the package, not a failed run
            last = f"{type(exc).__name__}: {exc}"
            continue
        stop_reason = result.get("stop_reason")
        for key in _TOKEN_FIELDS:
            usage[key] += result.get(key) or 0
        parsed = _parse_agent_response(result.get("text", ""))
        if str(parsed.get("title") or "").strip():
            return parsed, usage, None, stop_reason
        last = f"stop_reason={stop_reason}"
    return parsed, usage, f"empty title after {LLM_ATTEMPTS} attempts ({last})", stop_reason


def _activity_message(state: State, data: Dict[str, Any], found: Sequence[short.Candidate], kind: str, problem: str) -> str:
    """The message of every run, then the candidates, then (last, as in every stage) the input block."""
    refused = f"\n## YOUR LAST ANSWER COULD NOT BE USED\n{problem}. Answer again, in full.\n" if problem else ""
    return f"{_user_message(state)}\n{short.render(found, kind)}{refused}\n{inputs.render(data)}"


def _choose_source(
    state: State, model: str, data: Dict[str, Any], found: Sequence[short.Candidate],
    rejected: Sequence[Dict[str, str]], kind: str,
) -> tuple[Dict[str, Any], Dict[str, Any], Optional[str], Optional[str], List[short.Candidate], Optional[Dict[str, Any]], str]:
    """``_ask_agent`` for an activity run: up to two calls until a usable source and a title come back.

    Returns (parsed, usage, warning, last stop_reason, chosen, decision block, why nothing was chosen). The decision is
    read first: a skip has no title, and asking again for one would be asking for a worse Short."""
    system_prompt = (load_agent_prompt("youtube-upload-agent.md", strip_output_section=False) + "\n" + short.PROMPT
                     + inputs.system_appendix())
    usage: Dict[str, Any] = {k: 0 for k in _TOKEN_FIELDS}
    usage["llm_calls"] = 0
    parsed: Dict[str, Any] = {}
    block: Optional[Dict[str, Any]] = None
    chosen: List[short.Candidate] = []
    problem, last = "", ""
    stop_reason: Optional[str] = None
    for _ in range(LLM_ATTEMPTS):
        usage["llm_calls"] += 1
        stop_reason = None
        try:
            result = call_llm(model, system_prompt, _activity_message(state, data, found, kind, problem),
                              max_tokens=MAX_TOKENS + decisions.BLOCK_TOKENS)
        except Exception as exc:  # noqa: BLE001 - as without an activity: a dead agent does not fail the run
            last = f"the model gave no answer ({type(exc).__name__})"
            continue
        stop_reason = result.get("stop_reason")
        for key in _TOKEN_FIELDS:
            usage[key] += result.get(key) or 0
        text, answered = decisions.split(result.get("text", ""))
        answer = _parse_agent_response(text)
        said = decisions.one_line((answered or {}).get("reason")) or decisions.one_line(answer.get("reason"))
        if (answered or {}).get("decision") == "skip" or ("source" in answer and answer["source"] in (None, [])):
            return answer, usage, None, stop_reason, [], answered, said or decisions.NO_REASON
        try:
            if "source" not in answer:
                raise ValueError("the JSON object with title, description, tags_extra and source is missing or incomplete")
            picked = short.choose(answer["source"], found, rejected, kind)
        except ValueError as exc:
            problem = last = str(exc)
            continue
        parsed, block, chosen = answer, answered, picked
        if str(answer.get("title") or "").strip():
            return parsed, usage, None, stop_reason, chosen, block, ""
        problem, last = "title is empty", f"stop_reason={stop_reason}"
    if chosen:
        return parsed, usage, f"empty title after {LLM_ATTEMPTS} attempts ({last})", stop_reason, chosen, block, ""
    return parsed, usage, None, stop_reason, [], None, f"no usable source after {LLM_ATTEMPTS} attempts: {last}"


def _skip(state: State, t0: float, reason: str, **usage: Any) -> Dict[str, Any]:
    drop_stale(Path(state["run_dir"]))
    append_metric(run_telemetry_path(state["run_dir"]), "youtube-metadata", duration_s=round(time.time() - t0, 2),
                  **usage, skipped=True, reason=reason)
    print("[youtube-metadata] skipped, see the decision record")  # the reason is the model's text: it may hold a name
    return {"youtube_skipped": True, "youtube_skip_reason": reason, "short_video_path": ""}


def _write_metadata(run_dir: Path, parsed: Dict[str, Any], config: Dict[str, Any], warning: Optional[str],
                    stop_reason: Optional[str]) -> tuple[Path, str, List[str]]:
    """metadata.json from the agent's answer and the channel defaults. Returns (path, title, tags)."""
    title = str(parsed.get("title") or "").strip()[:TITLE_MAX]
    suffix = str(config.get("description_suffix") or "").strip()
    description = f"{str(parsed.get('description') or '').strip()} {suffix}".strip()
    extras = parsed.get("tags_extra")
    tags = merge_tags(config.get("default_tags") or [], extras if isinstance(extras, list) else [])

    out_dir = run_dir / "youtube-upload"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "metadata.json"
    path.write_text(json.dumps({"title": title, "description": description, "tags": tags, "warning": warning,
                                "stop_reason": stop_reason}, indent=2))
    return path, title, tags


def _activity_short(state: State, data: Dict[str, Any], t0: float) -> Dict[str, Any]:
    run_dir = Path(state["run_dir"])
    stage, content = "youtube_metadata", decisions.CONTENT["youtube_metadata"]
    if state.get("validator_verdict") == "FAIL":
        decisions.record_skip(run_dir, stage, content, "validator FAIL", data)
        return _skip(state, t0, "validator FAIL")
    if _held(run_dir):  # another choice would put another clip behind a text that is online, or about to be
        append_metric(run_telemetry_path(state["run_dir"]), "youtube-metadata", duration_s=round(time.time() - t0, 2),
                      skipped=True, reason=HELD)
        print(f"[youtube-metadata] {HELD}")
        return {"youtube_metadata_path": str(run_dir / "youtube-upload" / "metadata.json"),
                "short_video_path": str(short.file_for(run_dir)), "youtube_skipped": False, "youtube_skip_reason": ""}
    config = load(current_profile())["youtube"]
    found, rejected = short.on_disk(run_dir, data, config["kind"])
    print(f"[youtube-metadata] candidates={len(found)} rejected={len(rejected)}")
    if not found:
        reason = "; ".join(f"{r['id']}: {r['reason']}" for r in rejected) or short.NOTHING
        decisions.record_skip(run_dir, stage, content, reason, data, rejected=rejected)
        return _skip(state, t0, reason)

    model = os.environ.get("PIPELINE_MODEL", DEFAULT_MODEL)
    parsed, usage, warning, stop_reason, chosen, block, reason = _choose_source(
        state, model, data, found, rejected, config["kind"])
    usage["cost_usd"] = round(usage["cost_usd"], 6)
    video: Optional[Path] = None
    if chosen:
        drop_stale(run_dir)
        try:
            video = short.build(run_dir, chosen)
        except short.ShortError as exc:
            reason = str(exc)
    if video is None:
        decisions.record(run_dir, stage, content, block, data, decision="skip", reason=reason, rejected=rejected)
        return _skip(state, t0, reason, model=model, **usage, stop_reason=stop_reason)

    # A copy the console converted from an earlier attempt would show that attempt's choice.
    video_preview.copy_path(run_dir, "youtube", "video").unlink(missing_ok=True)
    path, title, tags = _write_metadata(run_dir, parsed, config, warning, stop_reason)
    decisions.record(run_dir, stage, content, block, data, decision="use", source=short.source_of(chosen), rejected=rejected)
    duration = time.time() - t0
    append_metric(run_telemetry_path(state["run_dir"]), "youtube-metadata", duration_s=round(duration, 2), model=model,
                  **usage, title=title, tag_count=len(tags), stop_reason=stop_reason, source_count=len(chosen),
                  **({"warning": warning} if warning else {}))
    print(f"[youtube-metadata] done {duration:.1f}s sources={len(chosen)} warning={warning!r}")
    return {"youtube_metadata_path": str(path), "short_video_path": str(video), "youtube_skipped": False,
            "youtube_skip_reason": "", **({"youtube_metadata_warning": warning} if warning else {})}


def node_youtube_metadata(state: State) -> Dict[str, Any]:
    assert_inputs("youtube_metadata", state)
    t0 = time.time()
    print("[youtube-metadata] start")
    activity = inputs.for_run(state)
    if activity:
        return _activity_short(state, activity, t0)
    telemetry = run_telemetry_path(state["run_dir"])

    reason = skip_reason(state)
    if reason:
        append_metric(telemetry, "youtube-metadata", duration_s=round(time.time() - t0, 2), skipped=True, reason=reason)
        print(f"[youtube-metadata] skipped ({reason})")
        return {"youtube_skipped": True, "youtube_skip_reason": reason}

    config = load(current_profile())["youtube"]
    model = os.environ.get("PIPELINE_MODEL", DEFAULT_MODEL)
    parsed, usage, warning, stop_reason = _ask_agent(state, model)
    path, title, tags = _write_metadata(Path(state["run_dir"]), parsed, config, warning, stop_reason)

    usage["cost_usd"] = round(usage["cost_usd"], 6)
    duration = time.time() - t0
    append_metric(telemetry, "youtube-metadata", duration_s=round(duration, 2), model=model, **usage,
                  title=title, tag_count=len(tags), stop_reason=stop_reason, **({"warning": warning} if warning else {}))
    print(f"[youtube-metadata] done {duration:.1f}s title={title!r} warning={warning!r}")
    return {"youtube_metadata_path": str(path), **({"youtube_metadata_warning": warning} if warning else {})}
