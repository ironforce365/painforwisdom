# Coach turn latency: where the time of one turn goes, and how to cut it

Investigation for painforwisdom-253, 2026-12-05, on `main` at 716aa63 (coach code as of PR #187).
Nothing in the coach was changed. No production log, database, checkout or container was read.
No model was called. Labels used throughout:

- **MEASURED**: measured for this report, on this dev host, with fakes or synthetic data (method in §2.3).
- **MEASURED 2026-07-04**: measured in prod by the earlier review
  (`services/coach/docs/2026-07-04-turn-latency-review.md`). That was before R1-R7 shipped (PR #87), so
  those numbers are history, not the current state.
- **READ FROM CODE**: configured timeouts, call counts and ordering, read from the source.
- **ESTIMATE**: arithmetic built from the two kinds above. Never a measurement.
- **UNKNOWN**: needs the prod commands in §3.

## Summary

The coach answers a turn in a fixed series of steps. The model call is only one of them. Before the
model runs, two retrievals run in parallel. A new `claude` CLI process starts for every turn, and the
model makes one or more round trips. After generation, the grounding gate makes **one judge call, then
one more `claude -p` call per demoted claim, one after the other**. Each `claude -p` is a cold CLI start:
about 6.5 s per call in the 2026-07-04 measurements. Reading the code shows that a first turn carrying an
`<activity_brief>` is where this hurts most:

- The judge's only sources about the user are mem0 memories from earlier turns (`M1`). The text of the
  current message is not one of them. A new per-conversation `user_id` has no memories yet, so the gate
  demotes every fact claim the reply makes about the run in the brief ("your third lap was faster").
  Each demotion is one more sequential `claude -p` rewrite.
- The coach does not know about `<activity_brief>`. The whole text (brief plus question) becomes the
  query for doctrine retrieval and for mem0 search. The cross-encoder reranker keeps only the first
  ~255 query tokens, so **the question at the end of a long brief is cut out of the rerank** (MEASURED).
  Retrieval time is flat in brief size (MEASURED, about 1.2 s with the question alone and about 1.45 s
  with a brief, on CPU, without the embedding call).
- The "150 s server budget" covers retrieval plus generation only. Gate and guard run after it, with up to
  60 s per `claude -p` call (READ FROM CODE). Worst case server time is 150 + 60 × (1 + demoted claims) s.

The coach's own orchestration costs 4-9 ms per turn (MEASURED with every dependency faked at 0 s).
Everything else is external calls.

**Options ranked by seconds saved against risk** (details in §5):

| # | Change | Saving per turn | Risk | Work | Ship |
|---|---|---|---|---|---|
| 1 | Run the gate's demotion rewrites concurrently (or as one batched call) | (N−1) × ~6.5 s for N demoted claims; ~13-30 s on a brief first turn with 3-6 demotions (ESTIMATE) | none to the guarantee (same decisions, same rewrites) | small | coach |
| 2 | Start the CLI client while retrieval runs (overlap spawn with compose) | ~2-4 s on every turn (ESTIMATE: min(compose, spawn)) | none | small | coach |
| 3 | Cut extra agent round trips: fix the `search_vault` tool text that says "call this on every turn", pass `tools=[]`, set a `max_turns` cap | one round trip (~5-12 s, MEASURED 2026-07-04 per round trip) on turns that make one now; share of such turns UNKNOWN | low: the pre-retrieval floor stays | small | coach |
| 4 | Count the user's own words in this turn (and the brief) as a memory-kind grounding source for the judge | N × ~6.5 s on brief turns, plus replies stop turning given run facts into questions | medium: changes what the gate accepts, needs a spec decision and a calibration re-check | medium | coach |
| 5 | `COACH_LLM_EFFORT=low` for judge, guard and rewrites | ~2-4 s per call (ESTIMATE from the 2026-07-04 review, never measured) | calibration drift; re-check first | config only | env change + container recreate, no code ship |
| 6 | Persistent per-conversation `ClaudeSDKClient` | ~3.5-4 s spawn per turn (MEASURED 2026-07-04 for `claude -p`) | medium: lifecycle, idle processes, restarts | medium | coach |
| 7 | Client uses `/turn/stream` (exists today) | perceived wait only: live `thinking` lines within seconds; answer time unchanged | the `thinking` text is not gated | client only | none |
| 8 | Retrieve on the question, not the brief (coach strips `<activity_brief>` from the query) | <0.5 s (MEASURED CPU part) | improves retrieval quality | small | coach |
| 9 | Faster judge model, prompt-caching work | UNKNOWN; measure first | calibration | small-medium | coach |

**Recommended first order of work** (each one work order):

1. **Gate rewrites concurrent** (option 1) plus `demoted=<n>` and a call `kind=` on the existing perf lines.
   This is the biggest certain saving for the reported case, with no change to what the gate decides.
2. **Agent loop trim** (options 2 and 3): open the SDK client concurrently with `_compose_turn_prompt`,
   correct the `search_vault` tool description, pass `tools=[]`, and log `agent_roundtrips` on `/turn`
   too (today it is logged on the stream path only).
3. **Current-turn grounding source** (option 4), after the owner decides it in a spec. This fixes the brief
   case at its root.

Free and immediate, no coach work: the owner runs the read-only commands in §3 to get real per-step
numbers. The client moves the question **before** the brief (the rerank then sees it) and can switch to
`/turn/stream`.

## 1. Path of one turn

All paths are under `services/coach/`. "Per process" means once per `coach-agent` container start.

### 1.1 `POST /turn` (the external client's path)

| # | Stage | Code | How often | What it does |
|---|---|---|---|---|
| 0 | Startup | `agent/service.py:_lifespan` → `agent/auth.py:check_startup`, `agent/retrieval.py:warm_start` | per process | Refuses to start without a token. Builds both retriever singletons (index load, BM25 over the whole docstore, cross-encoder load) in a worker thread. A turn that arrives before the build finishes waits on `_build_lock`. |
| 1 | Auth | `agent/auth.py:BearerAuthMiddleware` | per request | Constant-time Bearer compare. |
| 2 | Crisis filter | `crisis/filter.py:check_message` (called in `service.py:turn`) | per turn | Keyword match; a hit returns a canned reply at once. |
| 3 | Validation detect | `eval/grounding/integration.py:detect_validation_signals`, started as a task in `service.py:turn` | per turn, **live channel only** | Runs concurrently with generation and is joined before the gate. If the thread has open validations: one `claude -p` (`eval/grounding/validation_detector.py:detect`, `claude-sonnet-4-6`). Skipped for `channel: "test"`. |
| 4 | Budget | `asyncio.timeout(_stream_budget_s())` in `service.py:turn` | per turn | `COACH_STREAM_BUDGET_S`, default 150 s. Wraps stages 5-8 only. On expiry, returns `agent/failures.py:conn_trouble_reply` with HTTP 200. |
| 5 | Agent options | `service.py:_build_agent_options` | per turn | System prompt = `coach_prompt.md` + `coach_prompt_claims.md` when the gate is on (`agent/prompts.py:compose_system_prompt`; both files are read from disk every turn, 6.5 kB together). `resume` = session id from `agent/session_map.py:SessionMap`. Model `claude-sonnet-5`, effort `medium` (`_agent_model`, `_agent_effort`). Tools: `allowed_tools=["mcp__vault_rag"]`. `tools` is not set, so the CLI's built-in tools are still offered to the model (and denied by permission). No `max_turns`, no `max_thinking_tokens`/`thinking`, no max output tokens: CLI defaults. |
| 6 | Context building | `service.py:_compose_turn_prompt` | per turn | Gate on: `retrieve_doctrine_for_turn` (doctrine index) and `agent/memory.py:read_user_memory` (mem0 `POST /search`, limit 5) **in parallel** worker threads. Gate off: one raw-vault retrieval (`retrieve_for_turn_rich`). Builds `<user_id>` + `<doctrine>` + `<about_this_user>` + the user text. |
| 6a | Retrieval internals | `vault_rag/retriever.py:build_retriever`, `agent/retrieval.py` | per query | Vector retrieval (one OpenAI `text-embedding-3-small` query embedding, `vault_rag/builder.py:_embed_model`) + BM25 → reciprocal-rank fusion (top 10) → cross-encoder `ms-marco-MiniLM-L-6-v2` rerank → top 5 (`COACH_DOCTRINE_TOPK`). mem0 search costs one more embedding inside the mem0 server. So: 2 queries and 2 embedding calls per turn before the model starts. |
| 7 | Model call | `service.py:_chat_with_agent` | per turn | `async with ClaudeSDKClient(options)`: **a new CLI subprocess per turn**, which resumes the session JSONL from disk. The in-process MCP server object `_vault_rag_server` is built once per process, but the SDK connects it to each new CLI. `client.query` + `receive_response`, not streamed to the caller (`include_partial_messages=False` on this path). Round trips = 1 + one per tool call. `search_vault` (`_search_vault_tool` → `retrieval.py:search_vault_warm`) can be called 0..n times, each a full retrieval (6a). |
| 8 | Session | `_sniff_session`, `SessionMap.set` | per conversation | The first turn of a `user_id` starts a new CLI session; later turns resume it. The map is in memory: a restart loses it, and the next turn starts a fresh session. |
| 9 | API-error check | `agent/failures.py:is_api_error_reply` | per turn | Fails fast on a CLI "API Error" draft. |
| 10 | Grounding gate + topic guard | `service.py:_gate_and_guard` → `integration.py:maybe_gate` ∥ `eval/topic_guard.py:maybe_guard` | per turn when on | Gate: `segmenter.segment` → **one batched judge call** (`judge.py:judge_claims`, `claude-sonnet-4-6`, only if the draft has `[[claim]]` tags) → `decide.decide` (pure) → **one rewrite call per demoted claim, sequential** (`gate.py:run_gate` loop → `rewriter.py:demote_to_question`). The guard is one classifier call in parallel. No re-generation and no retry of the agent: a demotion rewrites that one claim into a question. On a gate error, the ungated reply is returned with tags stripped. Every call is `eval/llm.py:call_llm` = `subprocess.run(["claude","-p",...])`, a cold CLI start, timeout `COACH_LLM_TIMEOUT_S` (60 s). |
| 11 | Persistence | `agent/hooks.py:write_inbox_entry` (live only, sync); `agent/memory.py:write_user_memory` via `BackgroundTasks` | per turn | Inbox file, then the reply. The mem0 write (server-side `gpt-4o-mini` extraction) runs after the response is sent. Over real HTTP it does not delay the reply (MEASURED, §2.3). On `/turn` it runs **even for `channel: "test"`**; on `/turn/stream` it is skipped for test. Gate writes to the corpus and validations only when `persist` (non-test). |
| 12 | Reply | `service.py:turn` | per turn | `{"reply": ..., "crisis": false}`. With `COACH_DEBUG` (compose default `true`) the reply ends with `— kb sources: <slugs>`. |

### 1.2 Telegram path (where it differs)

- `telegram_bot/bot.py:on_message`: allowlist, `/restart`, welcome, voice → `telegram_bot/voice.py:transcribe_voice`
  (faster-whisper `base`, int8, CPU, in the bot container; the model is loaded at bot start), outreach record,
  daily quota, conversation log, then `_stream_reply`.
- `_stream_reply` calls `telegram_bot/coach_client.py:CoachClient.stream_turn` → **`POST /turn/stream`** with no
  `channel` (so `live`). The read timeout is 240 s (`DEFAULT_TIMEOUT`).
- `service.py:turn_stream` does the same stages with three differences. `_stream_agent` uses
  `include_partial_messages=True`, so the model's thinking streams to the bot live as `{"thinking": ...}`
  lines. With gate or guard on, the answer is **buffered** and sent as one `{"delta": ...}` after the gate.
  The memory write is a detached task.
- The bot edits a "thinking" bubble at most once per second or every 40 characters (`_EDIT_MIN_INTERVAL_S`,
  `_EDIT_MIN_CHARS`), then opens a separate answer message.
- On Telegram the user sees something after roughly compose + CLI start + first thinking tokens. The answer
  still waits for the whole turn plus the gate.

## 2. Timing per stage

### 2.1 What the coach logs today

`shared/perf.py:perf_step`/`perf_count` write one line per step to stdout (logger `coach.perf`, visible in
`docker logs`), format `<date> <time> coach.perf perf step=<name> ms=<n> [k=v ...]`. Fields are step name,
milliseconds, and flags (`gate=`, `model=`, `n=`, `error=`). **No message content.**

| Line | Emitted by | `/turn` | `/turn/stream` |
|---|---|---|---|
| `doctrine_retrieve` | `_retrieve_doctrine_timed` (gate on) | yes | yes |
| `memory_read` | `_read_memory_timed` (gate on) | yes | yes |
| (raw-vault retrieval, gate off) | none | **not logged** | **not logged** |
| `agent_query` | `_chat_with_agent` (CLI start → last message, excludes compose) | yes | no |
| `agent_total` | `turn` (compose + agent) | yes | no |
| `agent_stream gate=` | `turn_stream` (compose + agent) | no | yes |
| `agent_roundtrips n=` | `_stream_agent` | **no** | yes |
| `llm_subprocess model=` | `eval/llm.py:call_llm`, one per `claude -p` (judge, each rewrite, guard, validation detect) | yes | yes |
| `gate_judge` | gate ∥ guard total | yes | yes |
| `turn_total gate=` | `turn` | yes | **no** |

The lines carry no turn id. Concurrent turns interleave and cannot be told apart, and the `llm_subprocess`
lines do not say whether they are judge, rewrite, guard or detect. The bot logs `coach turn metrics:
count p50 p95 p99 outcomes` every 20 turns and `coach turn failed` per failure
(`telegram_bot/metrics.py:record`). Its window is in memory and resets at restart. Voice transcription
time is not logged.

### 2.2 Numbers

| Stage | Value | Label |
|---|---|---|
| Coach orchestration overhead, everything faked at 0 s, gate+guard on, 3 claims | `/turn` 7.9 ms, `/turn/stream` 8.8 ms (median of 20); gate off 4.3 / 5.8 ms | MEASURED |
| Doctrine retrieval, warm, CPU part (BM25 + fusion + cross-encoder rerank of 10 candidates; mock embedding) | 1.17-1.20 s question only; 1.43-1.48 s with a 1.6-8 kB brief; same on 500 and 3000 synthetic chunks | MEASURED (this host: Xeon E5-2697 v2, 24 threads, CPU torch) |
| Query embedding call (OpenAI) for doctrine and for mem0 search | | UNKNOWN |
| `doctrine_retrieve` in prod | ~1-3 s warm, 15.3 s cold | MEASURED 2026-07-04 |
| `memory_read` in prod | 2.35 s | MEASURED 2026-07-04 |
| Retriever build at process start (BM25 + cross-encoder load, model cached) | 4.7 s on 3000 synthetic chunks | MEASURED (prod index size UNKNOWN) |
| CLI spawn overhead per process | ~3.5-4 s (trivial `claude -p` 6.5 s wall, 2.8 s API) | MEASURED 2026-07-04 |
| Model round trip (thinking + tool call or reply) | ~4-12 s each, 5 round trips = 51 s on `claude-sonnet-4-6` | MEASURED 2026-07-04 |
| Single-shot generation, `claude-sonnet-5` effort `medium` | 20.1 s wall, 16.7 s API (no tools, no retrieval) | MEASURED 2026-07-04 (A/B harness) |
| Round trips per turn now (after R2 removed two MCP servers) | | UNKNOWN (`agent_roundtrips`, §3) |
| `gate_judge` with one judge call, no demotion | 6.4 s | MEASURED 2026-07-04 |
| Each extra demotion | +1 `claude -p`, sequential | READ FROM CODE; ~6.5 s each = ESTIMATE from the row above |
| `claude -p` timeout per call | 60 s (`COACH_LLM_TIMEOUT_S`) | READ FROM CODE |
| Generation budget | 150 s (`COACH_STREAM_BUDGET_S`), covers compose + agent, not gate/guard | READ FROM CODE |
| Worst-case server time | 150 + 60 × (1 judge + N demotions) s; guard in parallel; on live turns the detect join can add up to 60 s if it outlasts generation | READ FROM CODE |
| Bot read timeout | 240 s | READ FROM CODE |
| mem0 write | 5.9 s, now off the reply path | MEASURED 2026-07-04; off-path MEASURED now |
| Whether gate and guard are on in prod now | compose default `false`; the 2026-07-04 review saw both on | UNKNOWN |
| A current warm turn, gate on, 1-2 round trips, no demotion | ~2.5 compose + ~4 spawn + ~17-34 model + ~6.5 gate ≈ **30-47 s** | ESTIMATE |
| Same, brief first turn with N demoted fact claims | + N × ~6.5 s (3 claims: ~50-67 s) | ESTIMATE |

### 2.3 Measurement method (reproducible, no secret, no network, no model)

Scripts live outside the repo, in a scratch dir (`/tmp/coach-lat/`). To reproduce:

1. Scratch venv: `uv venv -p 3.11 /tmp/coach-lat/venv`, then
   `VIRTUAL_ENV=/tmp/coach-lat/venv uv pip install --extra-index-url https://download.pytorch.org/whl/cpu
   --index-strategy unsafe-best-match -r services/coach/requirements.txt` (gave `claude-agent-sdk` 0.2.190,
   `llama-index-core` 0.14.26, `sentence-transformers` 6.3.0, `torch` 2.15.0+cpu).
2. **Orchestration harness** (`turn_timing.py`). It imports `agent.service` and drives the real `/turn` and
   `/turn/stream` handlers through FastAPI `TestClient`, after these replacements:
   - `claude_agent_sdk.ClaudeSDKClient` → a fake that sleeps `agent` s and yields one `AssistantMessage`.
     `_chat_with_agent`, `_build_agent_options` and `_compose_turn_prompt` stay real.
   - both retrievers → `agent.retrieval.set_*_retriever_for_tests` with a fake that sleeps `retrieve` s.
   - mem0 → `agent.memory.set_client_for_tests` with a fake (sleeps `mem_read` / `mem_write` s; empty memory).
   - `eval.llm.subprocess` → a fake `run` that sleeps `llm` s and answers by prompt kind. The judge marks every
     claim ungrounded, as an empty memory does for fact claims citing M1. `call_llm`, `judge_claims`,
     `run_gate`, `decide`, `demote_to_question` and `maybe_guard` stay real.
   - `COACH_GROUNDING_GATE`/`COACH_TOPIC_GUARD` toggled per scenario. Inbox and corpus dirs point to a temp dir.
     `coach.perf` lines are captured.
   Timers used: agent 3.0, doctrine 1.0, mem0 read 0.5, mem0 write 2.0, each `claude -p` 1.0 s.
   Results (median of 3, ms):

   | Scenario | `/turn` | `/turn/stream` | `claude -p` calls |
   |---|---|---|---|
   | gate off, guard off | 4021 | 4021 | 0 |
   | gate+guard on, 0 claims | 7022* | 5024 | 1 (guard) |
   | 1 demoted claim | 8023* | 6024 | 3 |
   | 3 demoted claims | 10024* | 8024 | 5 |
   | 6 demoted claims | 13028* | 11024 | 8 |

   Read: compose = max(doctrine, memory) = 1.0 s (parallel). Agent after compose. Gate = judge + N rewrites in
   series (1 + N s); guard in parallel. \*`TestClient` waits for `BackgroundTasks`, so it adds the 2.0 s mem0
   write. A second script (`uvicorn_check.py`) serves the same app on a real uvicorn on 127.0.0.1 with
   `httpx`: `/turn` 5010-5040 ms, `/turn/stream` 5006-5012 ms. So over real HTTP the mem0 write is off the
   reply path. The fake counted one mem0 write per `/turn` with `channel: "test"` and none on `/turn/stream`.
3. **Retrieval benchmark** (`retrieval_timing.py`). Synthetic corpus of 500 and 3000 chunks of random training
   words (no vault content), indexed with `MockEmbedding(1536)`. Then the real
   `vault_rag/retriever.py:build_retriever(index, top_k=5)`, timing `retrieve()` (median of 7) for the question
   alone and for synthetic briefs (run summary of 20 figures, 10/25/42 lap lines of 8 figures, 500-5000
   chars of clip text). The OpenAI embedding call is excluded.
4. **Truncation check**: `ms-marco-MiniLM-L-6-v2` tokenizer, pair `(query, passage)`, `truncation=True,
   max_length=512` (what `CrossEncoder.predict` does through llama-index `SentenceTransformerRerank`). A
   4 kB brief + question is 1118 query tokens; 255 are kept, **all from the start**. A marker placed at
   the end of a 600-word query is absent from the kept input.

The existing coach tests pass in the same venv:
`PYTHONPATH=services/coach CUDA_VISIBLE_DEVICES= python -m pytest services/coach/tests -q` → 465 passed,
3 skipped.

Not measured, deliberately: anything that spawns the `claude` CLI. A real call needs the owner's
subscription credentials, and pointing the CLI at a local fake API is not a documented dev configuration.

## 3. Getting real per-stage numbers (owner runs these; read-only, output has no message content)

Container names follow compose project `coach` (`RELEASE.md`). Run on the coach host.

```bash
# a) Config in force (names listed explicitly; none of them is a secret)
docker exec coach-coach-agent-1 sh -c 'for v in COACH_GROUNDING_GATE COACH_TOPIC_GUARD COACH_AGENT_MODEL COACH_AGENT_EFFORT COACH_LLM_EFFORT COACH_STREAM_BUDGET_S COACH_LLM_TIMEOUT_S COACH_STREAM_RATIONALE COACH_DEBUG; do echo "$v=$(printenv $v)"; done'

# b) SDK and CLI versions
docker exec coach-coach-agent-1 sh -c 'pip show claude-agent-sdk | sed -n 2p; claude --version'

# c) Per-step p50 / p90 / max over 7 days (perf lines carry step, ms and flags only)
docker logs --since 168h coach-coach-agent-1 2>&1 \
  | grep -E '^[0-9-]+ [0-9:,]+ coach\.perf perf step=[a-z_]+ ms=[0-9]+' \
  | grep -oE 'step=[a-z_]+ ms=[0-9]+' \
  | python3 -c 'import sys,collections as c
d=c.defaultdict(list)
for l in sys.stdin:
    s,m=l.split(); d[s[5:]].append(int(m[3:]))
for s,v in sorted(d.items()):
    v.sort(); n=len(v); print(f"{s:18} n={n:<5} p50={v[n//2]:<7} p90={v[min(n-1,int(n*0.9))]:<7} max={v[-1]}")'

# d) Model round trips per turn (stream path only today)
docker logs --since 168h coach-coach-agent-1 2>&1 | grep -oE 'perf step=agent_roundtrips n=[0-9]+' | sort | uniq -c

# e) Step sequence of recent turns (time, step, ms, flags), to count claude -p calls per gate
docker logs --since 24h coach-coach-agent-1 2>&1 | grep -E ' coach\.perf perf step=' | awk '{$1=""; $3=""; $4=""; print}' | tail -120

# f) Bot-side end-to-end latency rollups and failures (numbers only)
docker logs --since 168h coach-telegram-bot-1 2>&1 | grep -E 'coach turn (metrics|failed):'

# g) Per round trip: timestamp, model, token usage incl. cache hits, block types and tool names; no text
docker exec coach-coach-agent-1 python3 -c '
import json,glob,os
fs=sorted(glob.glob("/root/.claude/projects/*/*.jsonl"),key=os.path.getmtime)[-5:]
for i,f in enumerate(fs):
    for line in open(f):
        m=json.loads(line)
        if m.get("type")!="assistant": continue
        msg=m.get("message") or {}; u=msg.get("usage") or {}
        kinds=[b.get("type","")+(":"+b.get("name","") if b.get("type")=="tool_use" else "") for b in msg.get("content") or []]
        print(i,m.get("timestamp"),msg.get("model"),u.get("input_tokens"),u.get("cache_creation_input_tokens"),u.get("cache_read_input_tokens"),u.get("output_tokens"),kinds)'
```

(e) prints whole perf lines. Those hold only step names, numbers and flags. (g) reads session transcripts,
which hold conversations, but prints only numbers, model ids, block types and tool names. The path
`/root/.claude/projects/` is where the 2026-07-04 review found them.

**Smallest logging change that would give per-stage timing per turn** (described, not made). Every item
below is a number or a flag:

- `shared/perf.py`: a `ContextVar` turn id (8 hex chars) set at the start of `turn`/`turn_stream`, appended
  as `turn=<id>` to every `perf_step`/`perf_count` line.
- One `perf step=turn_start endpoint=/turn|/turn/stream channel=<live|test> chars=<len(text)> resumed=<0|1>`
  line.
- `turn_total` on `/turn/stream` too, plus `first_byte` (first `thinking` or `delta` line yielded).
- `agent_roundtrips` on `/turn` (count `AssistantMessage` in `_extract_reply_and_sources`).
- `agent_first_message` (client open → first SDK message: spawn + resume + first-token latency).
- From the SDK `ResultMessage`: `duration_api_ms`, `num_turns`, input / cache-read / cache-creation / output tokens.
- `gate_judge ... claims=<n> demoted=<n> reads=<n>` from `run_gate`'s decisions, and
  `kind=judge|rewrite|guard|detect` on `llm_subprocess` (a keyword argument of `call_llm`).

## 4. Effect of the first-turn brief

READ FROM CODE unless marked:

- **The coach has no notion of `<activity_brief>`.** The string appears nowhere in `services/coach/`. The
  brief and the question are one `text` and go, verbatim, to the doctrine retrieval query, the mem0 search
  query, the agent prompt, the mem0 write (on `/turn`, also for `channel: "test"`), and, on live channels
  only, the validation detector and the inbox entry.
- **Retrieval time**: flat in brief size. The cross-encoder truncates at 512 tokens (MEASURED: +0.25-0.3 s
  for any brief over ~1.5 kB, no further growth up to 8 kB). The OpenAI embedding of a longer input and
  mem0's search are UNKNOWN but take one call each regardless.
- **Retrieval quality**: the brief is treated as part of the question. BM25 and the query embedding are
  dominated by lap figures and clip text. The reranker never sees a question that comes after ~255 tokens
  of brief (MEASURED). The doctrine principles injected for the turn are therefore picked mostly by the
  brief, not by what was asked.
- **Prompt size**: client-reported (not measured) brief size is a ~20-figure summary, one line of ~8 figures
  per lap, and clip transcripts, "several thousand characters", with no cap. At ~4 characters per token that is
  roughly 1-2.5k input tokens (ESTIMATE). Next to the system prompt (6.5 kB), five doctrine chunks (up to
  512 tokens each) and the CLI's built-in tool definitions (offered because `tools` is unset; size UNKNOWN),
  this adds little time to the first round trip. The session is resumed, so the brief is also re-sent with
  the whole history on every later turn, cached or not (UNKNOWN; §3 g shows cache-read tokens).
- **Grounding**: the brief is not checked as a question, and it is not accepted as a source either. The judge
  sees only the reply's tagged claims and the sources from `service.py:_slugs_to_sources`: `D1` = joined
  doctrine text, `M1` = mem0 memories from **earlier** turns. Both are cut to 400 characters each in
  `judge.py:_fmt_sources`. The claim protocol (`coach_prompt_claims.md`) tells the model to cite `M1` for what
  the user said "in this conversation", but the judge's `M1` does not contain this turn's text. A
  per-conversation `user_id` has an empty mem0 on its first turn, so `M1` is absent. `decide.decide` then
  demotes every `type=fact` claim (typed mode: a fact needs a memory source), and **each demotion is a
  sequential `claude -p` rewrite (~6.5 s, ESTIMATE)**. A longer brief invites more fact claims about the run,
  so it costs time through demotions, not through tokens. On later turns, mem0 may hold facts extracted from
  the brief (written in the background after turn 1), so `M1` can ground them then.
- The 400-character cut also means a conceptual claim supported by the 2nd-5th doctrine principle is
  judged against text the judge cannot see. That is another source of demotions (quality and latency).

## 5. Options

Savings are ESTIMATES unless the basis says MEASURED. "Ship" means a coach release via `/coach-ship-it`.

1. **Concurrent demotion rewrites.** In `eval/grounding/gate.py:run_gate`, collect the demoted claims and run
   `rewrite_fn` for them in a thread pool (or one batched rewrite prompt returning N questions). Saving:
   (N−1) × ~6.5 s (basis: per-call cost MEASURED 2026-07-04; sequential loop MEASURED by the harness).
   Grounding risk: none with the thread pool (identical prompts and decisions). Low with batching (a new
   prompt; check the rewrite quality on the calibration cases). Size: small, tests in
   `tests/test_grounding_gate.py`. Ship: yes.
2. **Overlap CLI start with retrieval.** In `_chat_with_agent`/`_stream_agent`, enter `ClaudeSDKClient`
   (spawn + session resume + MCP connect) concurrently with `_compose_turn_prompt`, then `query()`. Keep `_compose_turn_prompt` awaited in the endpoint's own task (its ContextVar writes feed
   the judge) and put the client start in the side task. Saving:
   min(compose ~2.5 s, spawn ~3.5-4 s) ≈ 2-3.5 s every turn (basis: 2026-07-04 step times). Risk: none to
   answers. Size: small. Ship: yes.
3. **Fewer agent round trips.** `service.py:_search_vault_tool`'s description says "Call this BEFORE composing
   a reply on every turn". That contradicts `coach_prompt.md` ("usually enough ... only if it doesn't
   cover"), and the tool description is what the model reads next to the tool. Fix it. Pass `tools=[]` so the
   CLI's built-in tools are neither offered nor attempted (they are only denied today). Set `max_turns` (for
   example 3). If §3 g shows `ToolSearch` blocks, also disable the CLI's tool-search deferral. Saving: one
   round trip, ~5-12 s (MEASURED 2026-07-04 per round trip), on the turns that make one now (share UNKNOWN,
   §3 d). Risk: low; the deterministic pre-retrieval still grounds every turn, and dig-deeper on a topic shift
   becomes rarer. Size: small. Ship: yes.
4. **This turn's own words as a grounding source.** Pass the current user text (and, for the external client,
   the brief) to the judge as a memory-kind source (for example `M0`, tier 1), so a fact the user just stated is
   grounded instead of demoted. Raise the 400-character cut for it. Saving: N × ~6.5 s on brief turns, and
   replies stop asking back facts the user just gave. Risk: medium. It changes what the gate accepts, so it
   needs a spec decision (`agent/memory.py` says the coach knows facts about the person "ONLY from what that
   person actually said", which this message is) and a calibration re-check (`eval/grounding/score_calibration.py`). Size: medium. Ship: yes.
5. **`COACH_LLM_EFFORT=low`** for the `claude -p` calls. The env switch exists (`eval/llm.py:_effort`). Saving:
   ~2-4 s per call, judge and guard every turn plus each rewrite (ESTIMATE from the 2026-07-04 review, never
   measured). Risk: judge calibration drift; run the calibration first. Size: config. Ship: no code ship; an
   `.env.coach` change and `docker compose up -d coach-agent` on the live stack.
6. **Persistent per-conversation `ClaudeSDKClient`** (2026-07-04 R8). Keep one connected client per `user_id`
   and call `query()` per turn. Saving: ~3.5-4 s spawn + resume per turn (basis MEASURED 2026-07-04 for
   `claude -p`; for the SDK, ESTIMATE). It overlaps with option 2. Risk: medium (idle processes, eviction,
   concurrent turns of one user, restart). Size: medium. Ship: yes. The same idea for the gate (judge, guard
   and rewrites through warm SDK clients instead of `claude -p`) saves ~3.5-4 s per call on the critical path.
7. **Streaming.** `/turn/stream` exists (§6). It cuts the perceived wait, not the total.
8. **Retrieve on the question.** In `_compose_turn_prompt`, take `<activity_brief>...</activity_brief>` out of
   the retrieval and mem0-search query (keep it in the prompt). Saving: <0.5 s (MEASURED CPU part), but it
   fixes the truncation problem in §4. Risk: none to the guarantee. Size: small. Ship: yes.
9. **Faster judge or guard model; prompt caching.** The judge and rewriter models are hard-coded
   (`judge.py`, `rewriter.py`, `eval/llm.py:DEFAULT_MODEL` = `claude-sonnet-4-6`). A smaller model needs
   calibration. The CLI caches prompts itself; whether later turns hit the cache is UNKNOWN until §3 g
   runs. Saving: UNKNOWN; measure before building.

Already done and not repeated here: model/effort pin, MCP servers reduced to the in-process `vault_rag`,
memory write and validation detect off the critical path, warm start, doctrine ∥ memory (2026-07-04 R1-R7).

## 6. What the calling client can change

| Change | Coach support today | Expected effect |
|---|---|---|
| **Put the question first, brief after** | yes, no coach work | The reranker sees the question (it keeps the first ~255 query tokens, MEASURED). Better-matched doctrine. No time change. |
| **Smaller brief** (summary figures that matter, laps aggregated, clip text trimmed) | yes | Little retrieval time (flat, MEASURED). Fewer fact claims about the run → fewer demotions → ~6.5 s each avoided (ESTIMATE). Less history re-sent on every later turn. |
| **`POST /turn/stream`** | yes: `service.py:turn_stream` | Same body as `/turn` (`user_id`, `text`, `language_code`, `channel`; `channel: "test"` is honoured). NDJSON lines: `{"thinking": "..."}` live while the model reasons (unless `COACH_STREAM_RATIONALE` is off); `{"delta": "..."}` answer text, sent as **one delta after the gate** when gate or guard is on; a final `{"delta": "\n\n— kb sources: ..."}` when `COACH_DEBUG` is on; last `{"done": true, "crisis": bool}`, plus `"error": "api_unreachable"` or `"budget_exceeded"` after a canned reply. Effect: first bytes after compose + CLI start + first thinking (a few seconds, ESTIMATE) instead of after the whole turn; total unchanged. The `thinking` text is not gated, so it must not be shown as the answer. Note: on `/turn/stream` a test-channel turn writes no mem0 memory, so later turns of the conversation cannot ground on facts from the brief. |
| **Dedicated activity-feedback contract** (a structured `activity` field instead of free text in `text`) | no; needs a spec and coach work | The coach could keep the activity out of the retrieval query, give it to the judge as a user-data source (option 4), store it once per conversation instead of re-sending it in history, and template the summary. Expected: removes run-fact demotions (N × ~6.5 s) and the truncation problem. Ship: yes. |

Context from the client side (client-reported, from its code and docs, NOT measured): the client waits up
to its connector timeout, default 240 s (range 30-600 s), one attempt, no retry. It therefore outlasts the
150 s generation budget and receives the coach's canned reply rather than timing out first. A turn whose
gate runs long can still pass 240 s (worst case §2.2). The client documentation's two claims need
correcting. "150 s server budget per turn": the budget covers retrieval and generation, not the gate.
"Every answer is grounded in the vault": the gate grounds tagged claims against doctrine distilled from the
vault and against mem0; untagged text passes through, and with the gate off nothing is checked.

## 7. Recommended first order of work

1. **Gate: rewrite demoted claims concurrently, log `demoted=` and call `kind=`.** One work order in
   `eval/grounding/gate.py` + `eval/llm.py`. It cuts the brief first turn the most and decides nothing
   differently. Verify with the timing harness of §2.3 (6 demotions: 13 s → ~8 s with 1 s fakes) and the
   grounding tests.
2. **Agent loop: overlap CLI start with compose, correct the `search_vault` description, `tools=[]`,
   `agent_roundtrips` on `/turn`.** One work order in `agent/service.py`. Before it, the owner runs §3 c, d
   and g so the round-trip saving is measured, not assumed.
3. **Spec decision, then work order: this turn's own words (and the brief) as a grounding source for the
   judge.** This is what makes a brief-heavy first turn both faster and better. Do it after the calibration
   re-check that the queue item "Coach to Claude 5: grounding re-calibration first" already asks for.

Ship needed for this report: none.
