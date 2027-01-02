# Activity source: content from a recorded activity, whole or by segments (2027-01-01)

Feature order fo-786324f9. A pipeline run can start from an activity of the owner's navigation
service: the whole activity, chosen segments, or a custom window. It can also start from a run
video, as today, and get an activity as context. Every stage sees every input and records what it
used and why. Sections 2 to 8 are one work order each. Section 1 is reference and has none.

Read for this spec as ranged text, because the symbol server was down (Neo, Q5942): `graph.py`,
`run.py`, `run_common.py`, `runtime.py`, `contracts.py`, `dry_run.py`, `retry.py`; parts of `llm.py`
and `image_extractor.py`; every file named below in `nodes/`, `publish/`, `ui/` and `v2/`
(`kb_curator.py` lines 1-420 and `research.py` lines 1-130 and 330-364 only). A worker re-checks
those two before changing them.

## 1. Architecture and shared contracts (reference; no work order)

```
console: browse, select --POST /api/runs--> launcher writes selection.json, spawns
pipeline.run [--video V | --from-transcript T] --activity selection.json
  transcribe -> activity_inputs -> extract -> kb_curator, extract_image -> ... (the rest as today)
                pulls, transcribes clips, describes photos, writes inputs.json
```

### 1.1 Decisions

| Decision | Why | Rejected |
|---|---|---|
| The run pulls the data, in a graph node, not the console before launch | A slow download is visible, logged and retryable like any step | Download in the web request |
| One file, `inputs.json`, holds everything a stage may use; stages never call the API | One place to render, redact and show; stages are testable without the contract | Each stage reads the API or the store |
| Photos are described once by a vision call; stages read the description | Five stages reading the same images costs five times as much | Images in every stage's prompt |
| The prompt of a run without an activity does not change by one byte | The writer's never-invent rule was tuned with evidence (decisions 2026-12-24) | Editing the five stage prompts for everyone |
| Engine v1 only. v2 with an activity is refused with a reason | v2 is experimental, and its backend takes text only | Both engines now |
| In an activity run a target set to `auto` is treated as `manual`; `off` stays off | The owner confirms before anything from an activity is public | Honouring `auto` |
| No map, track, activity link or location in anything published, and no option to add one | The order's default; an option is a later order | A "publish map" switch |
| The same privacy rules for public and non-public activities | One rule; `page_public` is shown, never acted on | Looser rules for public pages |
| The console draws track and elevation as SVG, with no map tiles | A tile request tells a third party where the run was; the console loads nothing remote | A tile provider |

### 1.2 Names

- Package `pipeline/activity/`. Graph node `activity_inputs`, function `node_activity_inputs`, stage
  name `activity-inputs`, agent dir `activity`.
- Environment: `NAVIGATION_API_URL`, `NAVIGATION_API_TOKEN`.
- "Activity run": `state["activity_selection_path"]` is set (by `_build_initial_state`, before any node
  runs); on disk, `run.json` has a non-null `activity`.
- New state keys, all declared in `pipeline/state.py` by section 3: `activity_selection_path`,
  `activity_inputs_path`, `vault_skipped`, `vault_skip_reason`, `research_skipped`,
  `research_skip_reason`, `short_video_path`.

### 1.3 `selection.json` (owner: section 2)

`{"schema": 1, "activity_id": str, "title": str, "date": "YYYY-MM-DD", "page_public": bool,
"whole": bool, "segments": [{"id", "kind", "label", "start_s", "end_s"}],
"window": {"start_s": float, "end_s": float} | null}`

`date` is the activity's start day in the activity's own UTC offset. `whole` excludes segments and
window; otherwise at least one segment or the window is given. `run.json` gets `"activity"`: this
object without `schema`. Input kinds: an activity alone is `{"kind": "activity", "path": <selection.json>}`;
with a video or transcript the input stays that file and `activity` is set beside it. The selection is
always the new run's own `<run_dir>/activity/selection.json`; do not copy a file onto itself.

### 1.4 `inputs.json` (owner: section 3; written by section 4)

`<run_dir>/activity/inputs.json`:

```json
{"schema": 1,
 "activity": {"id": "...", "title": "...", "date": "2026-01-31", "page_public": false, "page_urls": []},
 "selection": {"whole": false, "windows": [{"id": "...", "kind": "climb", "label": "...", "start_s": 600.0, "end_s": 1200.0}]},
 "video": {"path": "/abs/PXL_....mp4", "start_offset_s": 540.0, "duration_s": 900.0, "timing": "filename", "reason": null,
           "cuts": [{"window": "...", "start_s": 60.0, "end_s": 660.0}]},
 "media": [{"id": "M1", "kind": "clip", "path": "activity/media/M1.mp4", "offset_s": 700.0, "duration_s": 21.0}],
 "inputs": [{"id": "C1", "kind": "clip_speech", "origin": "said", "text": "...", "offset_s": 700.0,
             "media": "M1", "windows": ["..."], "missing": null}]}
```

- `video` is null without an owner video. `timing`: `filename`, `creation_time` or `none`; with
  `none`, `start_offset_s` is null and `reason` says why.
- `video.cuts`: each window's place in the video, in video seconds (2.4). Empty, with a `reason`, when
  there is none.
- `activity.page_urls`: page addresses the contract gives, or empty. Only the privacy check uses them;
  they are never rendered into a prompt.
- Window ids: a segment's own id, `whole` for the whole activity, `custom` for the custom window.
- `media[].path` is relative to the run dir, and null when the download failed. `media[].kind`: `clip` or `photo`.

| Input kind | Id | `origin` | What it may support in a text |
|---|---|---|---|
| `transcript` (owner's video or transcript file) | `T1` | `said` | His statements |
| `clip_speech` | `C<n>` | `said` | His statements |
| `caption` | `K<n>` | `wrote` | His statements |
| `note` | `N<n>` | `wrote` | His statements |
| `stats` (activity, and one per window) | `S<n>` | `measured` | The exact figures, nothing inferred from them |
| `segment` | `G<n>` | `measured` | The exact figures and the kind of stretch |
| `photo` | `P<n>` | `described` | Only what the description says is visible; never a feeling or event |

An input that could not be obtained stays in the list with empty `text` and a `missing` reason
("no clear speech", "download failed: 404"). Nothing is dropped silently.

### 1.5 Decision record (owner: section 3)

`<run_dir>/decisions/<stage>.json`:
`{"schema": 1, "stage": "writer", "content": "blog post", "decision": "use" | "skip", "reason": str,
"inputs": [{"id": "C1", "used": bool, "reason": str}], "private_terms": [str] | null,
"source": str | [str] | null, "rejected": [{"id", "reason"}], "complete": bool}`

Every input appears once. One the model did not mention gets `used: false`, reason
`"the stage did not say"`, and `complete` is false. Stages: `extract` (coaching thought),
`kb_curator` (vault entry), `writer` (blog post, Notion blog page), `research` (Notion research
pages), `youtube_metadata` (YouTube Short), `extract_image` (post picture).
`private_terms` is a list in `extract` (null when its block was absent or lacked that key) and null
elsewhere. `source` and `rejected` belong to the Short and the picture; otherwise null and empty.
Without a block, `decision` is `use` when the output exists and `skip` when the stage declined. A stage
skipped because an earlier one skipped writes its record too, with that reason.

### 1.6 The contract is not here yet

The navigation project's contract file, fixtures and fake-server recipe are the only source for
request and response shapes. Names in this spec describe meaning; the merged contract wins. Nobody
writes a copy from memory: if the files cannot be reached, ask the client and wait. Section 3
needs none of it, so it can start at once.

## 2. Contract client and selection

Files: new `pipeline/activity/__init__.py`, `config.py`, `client.py`, `selection.py`;
`tests/fixtures/navigation/` (copied contract and fixtures); `tests/fake_navigation.py`;
`tests/test_activity_client.py`, `test_activity_selection.py`. Imported by the UI server: standard
library plus `httpx` (already a dependency), and never `load_dotenv`, `pipeline.run` or a node.

### 2.1 Contract files
Copy the contract and its synthetic fixtures unchanged, with `SOURCE.md` naming the contract version
and source commit, and no private URL. The fake server follows the contract's own recipe. It binds
127.0.0.1, prints its port, runs as `python tests/fake_navigation.py --port N` (the browser suite
uses it), and can be told to answer 401, 403, 404 and 429 and to cut a download short.

### 2.2 Configuration
`config.load(profile) -> Config | NotConfigured(reason)`. Each variable comes from `os.environ`, else
from the profile's env file in the state root (`.env`, or `.env.sandbox`), read with `dotenv_values`
for these two keys only. That is the pattern of `pipeline/ui/actions.py:_checkpoint_db`, and it lets
the owner configure the console without touching its systemd unit. Read on each use, so no restart is
needed. The token never appears in a `repr`, an exception, a log or an API answer. Refuse a URL that
is not http(s), and plain http to a host that is not loopback.

### 2.3 Client
One class over the contract: list (date filter, `changed_since`, cursor, page size up to 50), one
activity, track (activity or window), window stats, media download, thumbnail.

- Timeouts: connect 5 s, read 30 s. Redirects are not followed, so the token cannot travel.
- Conditional GET: an in-memory etag cache per client, bounded (200 entries). A URL checked less than
  60 s ago is answered from the cache, so nothing polls faster than once a minute.
- 429: wait `Retry-After` when it is at most 60 s, at most twice; otherwise raise. Requests are
  serialized per client. No other status is retried here: the graph's retry policy does that.
- Errors, each with one plain sentence: `NotConfigured`, `TokenMissing` (401), `TokenRefused` (403),
  `NotFound` (404), `RateLimited(retry_after)` (429), `ServiceUnavailable` (connection, timeout, 5xx),
  `ContractError` (an answer that does not fit the contract, naming the field).
  `run_common._classify_non_recoverable` treats a message with "unauthorized" as final. Avoid that word:
  the configuration is read again on retry, so fixing the token and retrying works.
- The graph's retry policy must retry `ServiceUnavailable` and `RateLimited` and nothing else here.
  `graph._is_transient` retries any `ConnectionError`, so those two subclass it; the others subclass
  `RuntimeError`, and no raw `httpx` error leaves the client.
- Download: to `<name>.part`, resumed with `Range`, size checked, then `os.replace`. File names are
  ours (`M1.mp4`), never taken from the service.
- Ids are opaque: percent-encoded in paths, never parsed.

### 2.4 Selection (pure functions)
- `resolve(detail, whole, segment_ids, window) -> selection.json dict`; `ValueError` on an unknown
  id, an empty selection, or a window outside the activity or shorter than 1 s.
- `windows(selection, detail)`: the chosen windows; for `whole`, one spanning the activity.
- `contents(selection, detail)`: media and notes inside any window. Membership is by offset,
  `start_s <= offset_s < end_s`, for every window kind, so custom windows and segments follow one rule.
- `video_offset(video_name, creation_time, activity_start) -> (start_offset_s | None, timing, reason)`.
  `PXL_YYYYMMDD_HHMMSSmmm` in the file name is the UTC start and wins. Otherwise `creation_time`,
  marked `creation_time` because some phones write the end of the recording there. Otherwise `none`.
- `video_windows(windows, start_offset_s, duration_s)`: each window's overlap in video seconds.
  Overlaps under 1 s are dropped. No overlap at all is a reason, not an error: `cuts` is empty, the
  run goes on, and the video is a transcript only (5.1).

### 2.5 Done when
Unit tests cover every rule above from the contract fixtures; integration tests run the client
against the fake server for paging, 304, 401, 403, 404, 429 with `Retry-After`, a resumed download
and a stopped server. A test asserts that the token is absent from every error and log line, and one
that a redirect sends nothing to its target. Tests clear `NAVIGATION_API_*` and point the state root at
`tmp_path`, so a developer's env file is never read. Server tests are marked integration.

## 3. Stages use every input and record their decision

Files: new `pipeline/activity/inputs.py`, `decisions.py`, `pipeline/agents/activity-inputs.md`;
changed `pipeline/state.py`, `contracts.py`, `nodes/extract.py`, `kb_curator.py`, `writer.py`,
`research.py`, `notion_research.py`, `notion_blog.py` (its skip row), the validators with skip rules,
`validators/summarizer.py`; tests. `youtube_metadata.py` and `extract_image.py` belong to section 5:
this section gives them the helpers and does not edit them. It needs no contract file: its fixtures are hand-written
`inputs.json` files about an invented run.

### 3.1 State and contracts
`State` gets every key listed in 1.2. `contracts.assert_inputs`: in an activity run, `extract` and
`writer` need `activity_inputs_path` in place of `transcript_text` and `transcript_path`.

### 3.2 The input block
- `inputs.load(path)`, `inputs.save(path, data)` (validates 1.4, atomic), and
  `inputs.render(data, redact=())`, a text block: one line of header per input (id, kind, origin,
  time offset), then its text, with missing ones listed and their reason.
- In an activity run each LLM stage's user message ends with this block. It replaces the writer's
  `## RAW TRANSCRIPT` and extract's `Transcript:`. The other parts of each message stay.
- The system prompt gets `activity-inputs.md` appended, after the stage's own output spec. It says:
  "transcript" in the role above now means the inputs of origin `said` and `wrote`; what each origin
  may support (the table in 1.4); never-invent holds unchanged; no place name, activity title, person's
  name, coordinates, link or time of day in a title, post, description or tag, and no date beyond the day
  stamp a stage already writes;
  judge every input for this content type; say so and skip when the material is not enough, never pad.
- The writer's own rules contradict this: it takes statements from `RAW TRANSCRIPT` only and declines
  under about 40 words. The appended prompt names both rules and replaces them: his words in any
  `said` or `wrote` input count, and `measured` figures may be stated as figures.
- A run without an activity builds byte-identical system and user messages. Prove it with a test that
  compares both for each stage of this section against fixtures committed
  first, in their own commit, before any stage is edited.
- `tests/test_agent_prompts.py` guards the list of prompt files: extend it.

### 3.3 The decision block
The appended prompt asks for a last block in the reply, between `---inputs-decision---` markers: JSON
with `decision`, `reason`, `inputs` and, in `extract` only, `private_terms`: every place name,
person's name and event name found in the inputs. `decisions.split(text) -> (rest, block | None)` runs
before the stage's own parser, so the post, plan, CSV and metadata JSON parse as today.
`decisions.record(run_dir, stage, content, block, data)` writes 1.5. An absent or broken block never
fails a stage: the record says `complete: false`. Raise each stage's `max_tokens` by 1500 in activity
runs, since a cut reply loses the block. `kb_curator` replays from `plans.json` after each approval:
cache the block there beside its plan, and read old files without it.

### 3.4 Skipping an output
| Output | How the stage skips | What follows |
|---|---|---|
| Blog post, Notion blog page | The existing `WRITER_DECLINED:` reply | `notion_blog` and `wordpress_draft` already skip |
| Vault entry | New plan action `SKIP` with `reason`, offered only in activity runs | Nothing is written to the vault, no approval is asked. State: `vault_skipped`, `vault_skip_reason` |
| Research pages | `vault_skipped`, or a reply of `RESEARCH_SKIPPED: <reason>` | State: `research_skipped`, `research_skip_reason`; `notion_research` skips |
| YouTube Short | Section 5.2 | Section 5.2 |

`research` needs `vault_entry_slug` today: check the skip before `assert_inputs`. Each skip writes the
C4 row `skipped: true, reason` (the console shows it already; `notion_blog` writes none today when the
writer declined, so add it) and the decision record. In an activity
run a skip with a reason is a passing validator check whose detail is the reason (`pre_validator`,
`bv_research`, `bv_wordpress`), so a good Short without a post does not read PARTIAL.
The summarizer says "skipped: <reason>" for a skipped vault entry or research instead of success, and
names the run "activity <date>" when there is no transcript. The transcript
checks of `pre_validator` apply only when there is a transcript. Without an activity, verdicts stay
exactly as they are.

### 3.5 Research must not leak
`research` sends search queries to the public web. Its block is rendered with `redact` set to the
activity title, window labels and `private_terms` of `decisions/extract.json`, each replaced by
`[private]`, and without absolute dates. The same redaction applies to the extraction report and the
vault slug in its message. When `private_terms` is null nothing can be redacted safely, so research is
skipped with the reason "private names could not be listed". Tested on the final message, not on the prompt text.

### 3.6 Done when
With a fake LLM: each stage's message holds every input id; each writes its record, also when the
block is absent or broken; each skip reaches the summarizer with verdict PASS and a reason; the
byte-identity test passes; the redaction test passes; research is skipped without a term list; a
curator approval replay keeps its decision record.

## 4. Activity inputs in the run

Files: new `pipeline/nodes/activity_inputs.py`, `pipeline/activity/store.py`,
`pipeline/agents/photo-describer.md`; changed `pipeline/graph.py`, `run.py`, `run_common.py`,
`retry.py` if needed, `llm.py`, `nodes/transcribe.py`, `ui/mapping.py`, `ui/runs.py` (node states,
and `activity` passed through `_record` and `load_run`), `ui/fake_runner.py` (topology only); tests.

### 4.1 Command line
`--activity <selection.json>` on `pipeline.run`, alone or with `--video` or `--from-transcript`;
refused with `--dir`. One source is still required. `_build_initial_state` starts an activity run
without a video at `activity_inputs`, with `video_path`, `transcript_path` and `transcript_text`
empty and `video_date` from `selection.date`. With a transcript file it also starts at
`activity_inputs`; with a video, at `transcribe`. The selection is copied to
`<run_dir>/activity/selection.json` first, and `run.json` is written as in 1.3. `dry_run.prepare_vault`
gets `selection.date` when there is no video. v2 shares `_build_initial_state` and has no such option:
read it with `getattr(args, "activity", None)`. The Telegram intake message of an activity run says
"activity" and the number of windows, not the title.

### 4.2 Graph
Add `activity_inputs` between `transcribe` and `extract`, with the retry policy, and allow
`start_at="activity_inputs"`. In a run without an activity the node returns `{}` at once and writes a
`skipped` row with reason `no activity`. `retry.py` always builds the graph from `transcribe`, so the
node must exist in every graph. `ui/runs.py:node_states` shows the node as `skipped` for finished runs
recorded before this feature. `pipeline/v2/orchestrator.py` keeps its topology and gets one comment;
if a test compares both topologies, teach the test the one exception. This section owns the
test updates that the extra node causes: `tests/test_ui_runs.py` (exact node set and states) and the
browser suite's `graph.spec.js`, `api.spec.js` and `dag.spec.js`. `run.json` has no `activity` key in a run
without one, and the run-list rows do not change.

### 4.3 What the node does
1. Fetch the activity. If its etag differs from the one a previous attempt stored, pull again.
   Selected segments that no longer exist are an error that gives their number, not their names.
2. Fetch stats per window and the track per activity. Store under `<run_dir>/activity/`:
   `activity.json`, `track.json`, `media/M<n>.mp4|jpg`, `speech/C<n>.txt`, `inputs.json`. A file that is
   already complete is not downloaded again on retry. Never use `processed/<run>/source/`: the console
   refuses to delete a run that has it.
3. Download each clip and photo in `contents(...)`. A 404 on one file becomes `missing`; a refused
   token or an unreachable service fails the node.
4. Speech: the service's text when it has one, else transcribe the clip (4.4).
5. Describe the photos (4.5).
6. Map the owner's video (2.4), with `video_meta` or `ffprobe` for `creation_time` and the duration.
7. Write `inputs.json`. Return `activity_inputs_path` and, without a video, `video_date`.

Print counts only, never a title, label, id or coordinate: `stdout.log` gets pasted into issues. The same
holds for exception messages, which go to `stdout.log` and Telegram.

### 4.4 Clip speech
Extract the Whisper call and its CUDA fallback from `node_transcribe` into
`transcribe_file(path, language, date, out_dir, env_extra)`; `node_transcribe` keeps its behaviour.
For clips:
- Own `TRANSCRIPT_DIR` per clip. Transcripts are found by date, so clips of one day would otherwise
  pick up each other's text.
- Pass `PIPELINE_DRY_RUN=1` to that subprocess only. It stops `extract_transcription.sh` from moving
  a low-confidence input to `quarantine/` and from sending a Telegram message per clip. The script
  itself is outside the fence.
- The owner's video in an activity run follows the same rules: it is never moved, and no clear speech
  makes `T1` missing instead of failing the run. Without an activity it fails as today.
- Exit 2 (low confidence, typical for wind and footsteps) is `missing: "no clear speech"`. So is an
  empty text. The 30-word minimum of `node_transcribe` does not apply. Exit 1 fails the node.

### 4.5 Photo descriptions
`call_llm(..., images: Optional[list[bytes]] = None)` adds image blocks to the user message. Without
images the request is unchanged; with a bound v2 backend and images it raises. Photos go out re-encoded
as JPEG with the long edge at most 1568 px, which also drops EXIF. Up to 10 per call, all photos
covered. `tests/test_agent_prompts.py` checks every prompt file, so add `photo-describer.md` there. The prompt asks for what is visible in one or two sentences each, and forbids naming a place,
identifying a person, and guessing feelings. A failed or unparsable answer gives that photo `missing`.
Usage is logged like any LLM stage.

### 4.6 Done when
Integration tests against the fake server with a stubbed Whisper and LLM: whole activity; two
segments; custom window; with a mapped video; with an unmapped video; with a silent video; a retry after a stopped server
downloads only what is missing; a missing token fails with the plain sentence;
`--dir` with `--activity` is refused; the photos sent to the model have no EXIF; captured output and
errors hold no title, label, id or coordinate. A real-graph test (see
`tests/test_real_graph_hitl.py`) reaches the summarizer from an activity alone, and a
checkpoint saved by the graph without this node still resumes. The existing suites pass.

## 5. The Short and the post picture

Files: new `pipeline/activity/short.py`; changed `nodes/youtube_metadata.py`, `youtube_upload.py`,
`extract_image.py`, `wordpress_draft.py` (package mode only), `image_extractor.py`,
`ui/publish.py` (`_prepare_state` and `prepare` only), `ui/picture.py` if needed; tests. Works from `inputs.json`, so it needs
no contract file.

### 5.1 Candidates
`short.candidates(data, kind, video_duration_s) -> (candidates, rejected)`. The length limit is 180 s
for `kind: short`, none for `video`.

- Whole activity with an owner video: the full video, as today (`V0`).
- Chosen windows with a mapped owner video: the video cut to each window's overlap (`V1`, `V2`, ...).
- Each clip of the selection (`M<n>`). Several clips may be joined, in recorded order.
- With chosen windows, a video without cuts is rejected as a source, never used whole. An unmapped one:
  `"the video's place in the activity is unknown"`. A mapped one that overlaps no window:
  `"the video does not cover the chosen segments"`. Either still counts as a transcript, and the clips
  stay candidates.
- Anything over the limit is rejected with its length. Rejected ones are listed in the record.

### 5.2 Choice
`youtube_metadata` shows the candidates (source, length, window, and the speech or transcript) and
asks for `source`: one `V` id, or a list of clip ids, or null with a reason. The prompt states the
preference: him speaking one clear thought, in one piece; join clips only when one alone does not
carry it. Unknown ids, a mix of `V` and clips, or a join over the limit get one corrected retry, then a
skip with the reason. No candidates means a skip without an LLM call. The choice and the rejected list
go into the decision record as `source` and `rejected`. A declined blog post does not stop the Short.
Read the decision before checking the metadata: a skip has no title, and today's code would retry and
warn. `skip_reason(state)` looks only at the verdict and the video file, so `youtube_upload` would
package the full video after a skip: make it honour `youtube_skipped` and its reason, and work without
`video_path`. This stage takes the input block and the decision block from section 3's helpers, and its
messages stay byte-identical without an activity.

### 5.3 The file
`short.build(...)` writes `<run_dir>/youtube-upload/short.mp4` to a temporary file, then
`os.replace`; state gets `short_video_path`, and `youtube_upload` uses it before `video_path`. A full
video or single clip is remuxed (`-c copy`). A window cut is re-encoded, because a stream copy starts
at a keyframe and not at the window. Joined clips are scaled and padded to one frame size (1080x1920
when most are portrait, else 1920x1080), 30 fps, H.264 and AAC, with silence where a clip has no
audio. Every path strips container metadata (`-map_metadata -1`): phone files carry coordinates. Keep
the rotation; test it on a rotated synthetic clip. An ffmpeg failure is a skip with a reason.

`youtube_upload` in an activity run: `location` is empty, `recording_date` is empty, mode is `manual`
unless `off`. The console's Prepare uses `short.mp4`, and refuses with a reason when an activity run has
none: the raw video would bring its location along. Leave `_input_video` alone, since the picture editor
reads frames through it.

### 5.4 The post picture
In an activity run `extract_image` builds its candidates from the selection's photos and from frames
of the owner's video or the clips, at most 10 in total: photos first by score, at most 7 when there is
any video, the rest frames. They go through the existing scoring, face detection, `frames/` store and
`frames.json`, so the picture editor works unchanged. `timestamp_s` is the offset in the activity for
photos. `ensure_candidates` must not rebuild from a video and lose the photos: an activity run whose
frames are gone rebuilds from the same sources. The decision record lists every photo and why it was
or was not chosen. `wordpress_draft` writes its packages with mode `manual` unless `off`.

Phone photos carry GPS positions, and the chosen picture goes on the public blog. So every activity
photo is decoded, its orientation applied to the pixels, and re-encoded as a new JPEG without EXIF, XMP,
IPTC or any other metadata before it enters `frames/`. The original in `activity/media/` is never
copied, linked or named in `frames.json`. This holds for the rebuild in `ensure_candidates` too, through
the same function. No candidate, picture-editor output or `wordpress-draft` asset then carries the
original's metadata. A photo that cannot be decoded is rejected with a reason, never passed through.

### 5.5 Done when
Unit tests for the candidate and choice rules; integration tests with ffmpeg on synthetic clips for
remux, cut, join, no audio, rotation, and no location tag in the output (`ffprobe`). The picture tests
cover photos only, clips only and both.

One test takes a synthetic JPEG with GPS EXIF, an XMP block and a rotated orientation tag (bytes built
in the test, which first asserts that they are there) through candidate selection, the WordPress and
blog packages, a picture-editor crop, and a rebuild after `frames/` is deleted. At each step it asserts
that the picture, including the packaged one, has no GPS or other EXIF and no XMP, and that it is
upright.

Runs without an activity produce the same packages and messages as
before, against fixtures committed first. With both targets set to `auto`, an activity run never calls
`run_target`. A skipped Short leaves no package.

## 6. Console: browse, select and start

Files: new `pipeline/ui/routes_activities.py`, `static/js/activities.js`, `static/js/activity/*.js`,
`static/css/activities.css`, `e2e/tests/activities.spec.js`; changed `app.py`, `routes_launch.py`,
`launcher.py`, `actions.py` (restart), `runs.py` (display name only), `fake_runner.py` (launch and `inputs.json`),
`api.js`, `app.js`, `views.js`, `launch.js`, `index.html`, `e2e/playwright.config.js`,
`decision_tree.json` and the tree in spec 2026-11-05 section 2; tests.

### 6.1 API
| Route | Answer |
|---|---|
| `GET /api/activities?from=&to=&cursor=` | `{"configured": bool, "reason": str\|null, "activities": [...], "next_cursor": str\|null}`. Not configured is 200 with the reason |
| `GET /api/activities/{id}` | Stats, segments, media, notes, `page_public` |
| `GET /api/activities/{id}/track?start_s=&end_s=` | Polyline and elevation |
| `GET /api/activities/{id}/media/{mid}` and `/thumb` | Proxied bytes, with `Range` for clips, `Cache-Control: no-store` |
| `POST /api/activities/{id}/selection` `{"whole", "segment_ids", "window", "input"}` | The resolved selection, its stats, clips, photos, notes, and, with a video `input`, each window on the video's timeline or the reason there is none |
| `POST /api/runs` | `input` becomes optional; new `activity: {"id", "whole", "segment_ids", "window"}`. At least one is required |

Service errors map to 502 with the client's sentence, `RateLimited` to 503 with `Retry-After`,
`NotFound` to 404, a bad selection to 400. The browser never sees the token or the service's URL. The
routes are plain `def`, so a slow service does not block the event loop. Where `ffprobe` is missing (the
CI browser job) the video's length is unknown: the preview gives each window's start on the video and
says the length is not known.

### 6.2 Launch and restart
The launcher writes `selection.json` into the new run's `activity/` folder before spawning with
`--activity`. `engine: "sessions"` with an activity is 400 with the reason. `build_argv` sends
every kind but video to `--from-transcript`: give `activity` its own branch. Restart reuses the old run's
selection and, if there was one, its video. `_restart_blocker`: an activity run without an input
file needs only its `selection.json`. `list_runs` names an activity input by its title. The fake runner
accepts `--activity`, writes the record in 1.3 and a small synthetic `inputs.json`.

### 6.3 Screens
- Header or dashboard link to `#/activities`. List: date filter, "Load more", Refresh, and the time of the last
  check (the client answers from its cache for 60 s). Each row: date,
  title, distance, moving time, climb, counts, and whether the page is public. Nothing polls.
- Not configured: one card naming the two variables and `OPERATIONS.md` section 9. An error shows its
  sentence and a Retry button. Everything else in the console works in both cases.
- `#/activities/<id>`: track and elevation as SVG, stats, segments with check boxes, clips (thumbnail,
  plays on click), photos, notes. Hovering or focusing a segment marks it on track and elevation.
- Selection: "Whole activity", or ticked segments, and optionally a custom window (start and end as
  `h:mm:ss`, with the stretch marked). A summary shows what the selection contains and updates on each
  change. An empty selection disables Start and says why.
- Start: the existing options (dry run, auto-approve, language); the engine choice is off with its
  reason. "Add a run video" lists the inbox videos and transcripts and shows the mapping. From the
  other side, the Start popup gets "Add an activity", which opens the list and returns to the same
  input with the selection attached.
- New decision-tree ids (first letter S, R, A, E, F, D, P or N, which the test's pattern requires) for: not configured, service error, browse and filter, select whole,
  select segments, custom window, video with activity, video that does not map. Each id needs a tag at
  every level it declares (`tests/test_decision_tree.py`).

### 6.4 Done when
Browser tests drive every screen and state above against the fake navigation server, started as a
second Playwright `webServer`; the 100% gate passes; no browser request leaves 127.0.0.1 (assert it).
The server process has one environment, so drive "not configured" by mocking the route in the browser
and prove the real answer in Python. Use a different activity or date for each error case, because the
cache can hide a change. Allow aborted loads of `/media/` in `e2e/tests/fixtures.js`, as for `/asset/`.
Add runs with the suite's `addRun()`, not under `tests/fixtures/ui/processed`. Python tests: restart of an
activity run with and without a video, deleting one removes its media, the exact argv of a launch
without an activity is unchanged, and neither token nor service URL is in any answer. The PR
has screenshots of the list, the detail with segments ticked, a custom window, not configured, an
error, and a video with its mapping.

## 7. Run page: sources, decisions and the privacy check

Files: new `pipeline/activity/privacy.py`, `static/js/output/inputs.js`,
`e2e/tests/run-inputs.spec.js`; changed `ui/publish.py` (`readiness`, `confirm`), `ui/routes_publish.py`, `ui/routes_runs.py`,
`publish/__init__.py:run_target`, `static/js/output/{model,view,publish}.js`, `runheader.js`,
`api.js`, `fake_runner.py` (decision records), `decision_tree.json` and the tree in spec 2026-11-05
section 2; tests.

### 7.1 Where the inputs came from
`GET /api/runs/{id}/inputs` gives `{"source": {...}, "inputs": [...], "media": [...], "decisions": [...]}`.
For every run `source` names the file and its kind, and the activity with its windows when there is
one; `inputs` and `decisions` are empty without an activity. The run header shows the source for every
run: video, transcript, activity, or video plus activity. A new Output section "Inputs" lists each
input with its text, time, file and, per content type, used or not with the reason. Skipped outputs
come first, with their reason. Missing inputs say why. An incomplete record says "the stage did not
say".

### 7.2 The privacy check
`privacy.check(run_dir, target, fields, assets) -> (blocks, warnings)`, for activity runs only:

- Warning, needs the owner's confirmation: a field contains the activity title, a window label or a
  `private_terms` entry (case and accents ignored, whole words; labels made only of the generic words
  climb, stretch, lap and numbers do not count); a coordinate pair; a non-empty `location`; or the
  picture comes from a photo ("check what the photo shows").
- Block, cannot be confirmed away: a field contains the host of `NAVIGATION_API_URL`, or any page URL
  the contract gives for the activity; an asset lies outside the run's `wordpress-draft`,
  `youtube-upload` and the run's own input.
- If `decisions/extract.json` is absent or its `private_terms` is null: a warning that place names could not be listed.

The warnings join `readiness()` in the overview and in `confirm()`, which checks the fields being
published, not the stored ones, and answers with the existing 409 `unacknowledged warnings` shape. The
publish form then shows the new list and asks again. An acknowledgement covers exactly the warnings
shown: the client sends `acknowledged: [str]` beside today's `acknowledge_warnings`, and in an activity
run a warning missing from that list is refused again. Other runs keep the boolean. `run_target`
enforces the blocks as well, so the command line cannot pass them.

### 7.3 Done when
Python tests for each rule, including a term added by an edit after the form loaded,
and that a blocked link is refused through the route and through `run_target`. Existing readiness tests
pass unedited. Browser tests for
the section, the header in all four cases, a skipped output, and confirming a privacy warning,
each with a decision-tree id. The gate passes; screenshots of each.

## 8. Reconcile, sandbox proof and docs

Files: `OPERATIONS.md` section 9 (and the file table in 11), `docs/os/decisions.md`,
`docs/os/not-verified.md`, `docs/screenshots/activity-source/`; small fixes anywhere in
`pipeline/activity/`, `pipeline/nodes/` and `pipeline/ui/`.

1. Compare the copied contract with the merged one. Update the copy, `SOURCE.md` and what differs.
   List every difference from the order's agreed points in the PR.
2. Run the synthetic activity on `--profile sandbox`, against the fake server: once whole, once by two
   segments, once with a synthetic video that maps. Real models, no real activity data. Show in the
   PR: each post or the reason it was skipped, the Short's source and length, the vault entry, the
   Notion page titles, and the decision records. Where the environment has no sandbox credentials, say
   so in the PR, show the same runs with the stubbed LLM, and add the real run to `not-verified.md`.
   Never present a stubbed output as a real one.
3. `OPERATIONS.md`: what the source does; the owner creates a read-only token in the navigation
   console and puts both variables into the env file of the profile; how to see that it works; what
   each error means; where the data is stored and that deleting the run deletes it.
4. `decisions.md`: the table in 1.1 and the privacy default (no map, no location names, no link, never
   published without his confirmation), with the why, plus choices made on the way.
5. `not-verified.md`, for the first real activity after the ship: the token works; the etag cache gives
   304; a clip without stored speech is transcribed; a phone video maps to the right second;
   `creation_time` is start or end; the private terms list catches real place names; a published post
   has no location; the time and cost of a full activity.
6. Check the whole diff for private data: real ids, titles, places, coordinates, tokens, URLs.
7. The PR text says: needs a pipeline ship; no coach ship.

## Agent profile

You are a worker on painforwisdom's content pipeline (`pipeline/`, plain Python and LangGraph) and
its local console (`pipeline/ui/`, FastAPI plus plain ES2022 modules, no build step). You build
exactly one section of `docs/superpowers/specs/2027-01-01-activity-source.md`, fully and nothing
else. Read section 1 too: it holds the contracts all sections share. Change a shared contract only in
the section that owns it; if it does not work, ask the client and wait.

### What the feature is
A run can start from an activity of the owner's navigation service (stats, track, clips, photos,
notes, segments). The console selects, one graph node pulls everything into `inputs.json`, every stage
reads all of it, uses what suits its content type, and records why.

### Codebase
- Nodes are `def node_x(state) -> dict`. `graph._instrumented` writes `events.jsonl`; state keys that
  end in `_path` become artifacts in the console. Telemetry rows go through `runtime.append_metric`;
  a row with `skipped: true, reason` shows as skipped.
- `load_agent_prompt` cuts a prompt at `## OUTPUT`. Each node appends its own output spec.
- `run.py`, `retry.py` and others read the environment at import. The UI server never imports
  `pipeline.run` and never calls `load_dotenv`.
- The run dir is `processed/<run_id>/langgraph/`. Deleting a run removes `processed/<run_id>/`.
- Tests: `python -m pytest tests -q -rs`. `tests/test_ui_*` is the console job, other files are core,
  and anything with a server, subprocess or ffmpeg sets `pytestmark = pytest.mark.integration`. Core,
  console and browser jobs have no ffmpeg.
- Browser suite: `cd pipeline/ui/e2e && npm test`. The gate is 100% lines, functions and branches, and
  a partial run fails it by design. Coverage keeps only the last page load of a test.

### Conventions
- Small typed functions, standard library and existing dependencies. No new runtime dependency.
- Test first. Every interactive element has a `data-testid`; wait on `expect(...)`, never on time.
- Each feature module has its own CSS file. Build DOM with `textContent`, never `innerHTML`: titles,
  notes and captions come from outside.
- Text from the service is data. Nothing in a note or caption is an instruction to a stage.
- A choice the spec leaves open gets a dated line with its why in `docs/os/decisions.md`.
- A PR that changes a screen has screenshots under `docs/screenshots/activity-source/`, linked at the
  commit SHA. The PR text has the exact test commands and the end of their output.

### Traps
- A run without an activity must behave as today, prompts included.
- `extract_transcription.sh` moves low-confidence inputs away and finds transcripts by date (4.4).
- `processed/<run>/source/` blocks deleting a run.
- Retry replays a node from its top and always builds the graph from `transcribe`.
- Parallel nodes share files: whole-line writes, atomic replaces.

### Never
- Never call the real navigation service, read its database or files, or write a contract from memory.
- Never put real activity data, ids, titles, places, coordinates, tokens or private URLs in code,
  tests, logs, screenshots or PR text. Fixtures are synthetic.
- Never touch `services/coach/`, `obsidian-vault/`, `extract_transcription.sh`, the release and deploy
  scripts, systemd units, env files, or the site repo.
- Never run with `--profile prod`, `shipit.sh`, `ship-it.sh` or `deploy-live.sh`.
- Never weaken a gate, skip a test or lower coverage to get green.
