# Coach turn latency: where the time of one turn goes, and how to cut it

Investigation for painforwisdom-253, 2026-12-05, on `main` at 716aa63 (coach code as of PR #187). Revised
the same day after the review of the cluster PR (#193); the corrections are listed at the end.
Revised again 2026-12-09: §6 corrected (no thinking line reached production; PR #209), §8 added (what
production showed on 2026-12-06). A statement marked **[6.4 s, §8 Mn]** rests on the 6.4 s judge call, which
production did not show; a statement marked **[no thinking in prod, §6]** assumes thinking lines that production did not send.
Nothing in the coach was changed. No production log, database, checkout or container was read.
No model was called. Labels used throughout:

- **MEASURED**: measured for this report, on this dev host, with fakes or synthetic data (method in §2.3,
  code in the appendix).
- **MEASURED 2026-07-04**: measured in prod by the earlier review
  (`services/coach/docs/2026-07-04-turn-latency-review.md`), on `claude-sonnet-4-6` at the CLI's default
  effort. That was before R1-R7 shipped (PR #87), so those numbers are history, not the current state.
- **READ FROM CODE**: configured timeouts, call counts and ordering, read from the source.
- **ESTIMATE**: arithmetic built from the kinds above, or a past measurement applied to a different
  model, effort or code path. Never a measurement.
- **UNKNOWN**: needs the prod commands in §3.

## Summary

The coach answers a turn in a fixed series of steps. The model call is only one of them. Before the
model runs, two retrievals run in parallel. A new `claude` CLI process starts for every turn, and the
model makes one or more round trips. After generation, the grounding gate makes **one judge call, then
one more `claude -p` call per demoted claim, one after the other**. Each `claude -p` is a cold CLI start:
about 6.5 s per call in the 2026-07-04 measurements **[6.4 s, §8 M1]**. Reading the code shows that a first turn carrying an
`<activity_brief>` is where this hurts most:

- The judge's only sources about the user are mem0 memories from earlier turns (`M1`). The text of the
  current message is not one of them. A new per-conversation `user_id` has no memories yet, so the gate
  demotes every fact claim the reply makes about the run in the brief ("your third lap was faster").
  Each demotion is one more sequential `claude -p` rewrite.
- The rewrite uses only the claim's text (`rewriter.py:demote_to_question` ignores its `sources`
  argument), and the judge already sees every claim. So the judge could write the demotion question in
  the same call, and demotions would cost no extra call (option 1 below).
- The coach does not know about `<activity_brief>`. The whole text (brief plus question) becomes the
  query for doctrine retrieval and for mem0 search. The cross-encoder reranker truncates each
  (query, passage) pair to 512 tokens, cutting from the longer side. A long query keeps 509 − passage
  tokens, at least ~255 (MEASURED: 469, 409, 309, 255 query tokens kept for passages of 40, 100, 200,
  400 tokens). **A question placed after a brief of more than ~470 tokens is cut out of the rerank**
  for every candidate; after a shorter brief it is cut for the longer passages only. Retrieval time is
  flat in brief size (MEASURED, about 1.1-1.2 s with the question alone and about 1.4-1.6 s with a brief, on
  CPU, without the embedding call).
- The "150 s server budget" covers retrieval plus generation only. Gate and guard run after it, with up to
  60 s per `claude -p` call (READ FROM CODE). Worst-case server time is 150 + 60 × (1 + demoted claims) s.
- Any error inside the gate (a timed-out or rate-limited `claude -p`, an unparseable judge reply) returns
  the whole draft **ungated**, tags stripped (`eval/grounding/integration.py:maybe_gate`). Speed-ups that
  add simultaneous `claude -p` calls raise that chance.

The coach's own orchestration costs 4-9 ms per turn (MEASURED with every dependency faked at 0 s).
Everything else is external calls.

**Options ranked by seconds saved against risk** (details in §5) **[6.4 s, §8 M2]**:

| # | Change | Saving per turn | Risk | Work | Ship |
|---|---|---|---|---|---|
| 1 | The judge writes the demotion question for each claim in its JSON; a rewrite call stays only as the fallback when a question is missing | N × ~6.5 s for N demoted claims; ~20-39 s on a brief first turn with 3-6 demotions (ESTIMATE). No added concurrency **[6.4 s, §8 M3]** | low-medium: a judge prompt change. Check rewrite quality and judge calibration. A larger JSON reply is one more way to fail parsing, which fails open, so missing or bad questions must fall back per claim | small-medium | coach |
| 2 | Start the CLI client while retrieval runs (overlap spawn with compose) | ~2-3.5 s on every turn (ESTIMATE: min(compose, spawn), spawn measured 2026-07-04 for `claude -p` only) | none to answers; the cross-task open and close depends on the SDK version (works in 0.2.190, prod version UNKNOWN) | small | coach |
| 3 | Cut extra agent round trips: fix the `search_vault` tool text that says "call this on every turn", pass `tools=[]`, set a `max_turns` cap | one round trip, ~5-12 s (ESTIMATE: 9-12 s per model round trip MEASURED 2026-07-04 on another model and effort), on turns that make one now; share UNKNOWN | low: the pre-retrieval floor stays | small | coach |
| 4 | Count the user's own words in this turn (and the brief) as a memory-kind grounding source for the judge | N × ~6.5 s on brief turns (ESTIMATE) **[6.4 s, §8 M4]**, plus replies stop turning given run facts into questions | medium: changes what the gate accepts, needs a spec decision and a calibration re-check | medium | coach |
| 5 | Run the demotion rewrites concurrently (only if option 1 fails its calibration check) | (N−1) × ~6.5 s (ESTIMATE, assumes no CPU contention among N cold CLI starts) **[6.4 s, §8 M5]** | not none: N simultaneous `claude -p` plus the guard on one subscription token in one container raise the chance of a rate limit, timeout or memory failure, and each such failure is a fail-open (ungated) reply | small | coach |
| 6 | `COACH_LLM_EFFORT=low` for judge, guard and rewrites | ~2-4 s per call (ESTIMATE from the 2026-07-04 review, never measured) **[6.4 s, §8 M6]** | calibration drift; re-check first | config only | env change + container recreate, no code ship |
| 7 | Persistent per-conversation `ClaudeSDKClient` | ~3.5-4 s spawn per turn (ESTIMATE: measured 2026-07-04 for `claude -p`, not for the SDK) | medium: lifecycle, idle processes, restarts | medium | coach |
| 8 | Client uses `/turn/stream` (exists today) | perceived wait only: live `thinking` lines within seconds **[no thinking in prod, §6]**; answer time unchanged | the `thinking` text is not gated | client only | none |
| 9 | Retrieve on the question, not the brief (coach strips `<activity_brief>` from the query) | <0.5 s (MEASURED CPU part) | improves retrieval quality | small | coach |
| 10 | Faster judge model, prompt-caching work | UNKNOWN; measure first | calibration | small-medium | coach |

**Recommended first order of work** (each one work order):

1. **Judge-written demotion questions** (option 1), with the per-claim rewrite fallback, plus `demoted=<n>`
   and a call `kind=` on the existing perf lines. This is the biggest saving for the reported case **[6.4 s, §8 M7]**. It
   adds no concurrency, and `decide` stays unchanged. Gate it on a rewrite-quality and calibration check.
2. **Agent loop trim** (options 2 and 3): open the SDK client concurrently with `_compose_turn_prompt` (after
   checking the prod SDK version), correct the `search_vault` tool description, pass `tools=[]`, and log
   `agent_roundtrips` on `/turn` too (today it is logged on the stream path only).
3. **Current-turn grounding source** (option 4), after the owner decides it in a spec. This fixes the brief
   case at its root.

Free and immediate, no coach work: the owner runs the read-only commands in §3 to get real per-step
numbers. The client moves the question **before** the brief (the rerank then always sees it) and can
switch to `/turn/stream`.

## 1. Path of one turn

All paths are under `services/coach/`. "Per process" means once per `coach-agent` container start.

### 1.1 `POST /turn` (the external client's path)

| # | Stage | Code | How often | What it does |
|---|---|---|---|---|
| 0 | Startup | `agent/service.py:_lifespan` → `agent/auth.py:check_startup`, `agent/retrieval.py:warm_start` | per process | Refuses to start without a token. Builds both retriever singletons (index load, BM25 over the whole docstore, cross-encoder load) in a worker thread. A turn that arrives before the build finishes waits on `_build_lock`. |
| 1 | Auth | `agent/auth.py:BearerAuthMiddleware` | per request | Constant-time Bearer compare. |
| 2 | Crisis filter | `crisis/filter.py:check_message` (called in `service.py:turn`) | per turn | Keyword match; a hit returns a canned reply at once. |
| 3 | Validation detect | `eval/grounding/integration.py:detect_validation_signals`, started as a task in `service.py:turn` | per turn, **live channel only** | Runs concurrently with generation and is joined before the gate. It returns at once when the gate is off. With the gate on and open validations in the thread: one `claude -p` (`eval/grounding/validation_detector.py:detect`, `claude-sonnet-4-6`). Skipped for `channel: "test"`. |
| 4 | Budget | `asyncio.timeout(_stream_budget_s())` in `service.py:turn` | per turn | `COACH_STREAM_BUDGET_S`, default 150 s. Wraps stages 5-8 only. On expiry, returns `agent/failures.py:conn_trouble_reply` with HTTP 200. |
| 5 | Agent options | `service.py:_build_agent_options` | per turn | System prompt = `coach_prompt.md` + `coach_prompt_claims.md` when the gate is on (`agent/prompts.py:compose_system_prompt`; both files are read from disk every turn, 6.5 kB together). `resume` = session id from `agent/session_map.py:SessionMap`. Model `claude-sonnet-5`, effort `medium` (`_agent_model`, `_agent_effort`). Tools: `allowed_tools=["mcp__vault_rag"]`. `tools` is not set, so the CLI's built-in tools are still offered to the model (and denied by permission). No `max_turns`, no `max_thinking_tokens`/`thinking`, no max output tokens: CLI defaults. No `cwd`, so the CLI runs in `/app` (Dockerfile `WORKDIR`). |
| 6 | Context building | `service.py:_compose_turn_prompt` | per turn | Gate on: `retrieve_doctrine_for_turn` (doctrine index) and `agent/memory.py:read_user_memory` (mem0 `POST /search`, limit 5) **in parallel** worker threads. Gate off: one raw-vault retrieval (`retrieve_for_turn_rich`). Builds `<user_id>` + `<doctrine>` + `<about_this_user>` + the user text. |
| 6a | Retrieval internals | `vault_rag/retriever.py:build_retriever`, `agent/retrieval.py` | per query | Vector retrieval (one OpenAI `text-embedding-3-small` query embedding, `vault_rag/builder.py:_embed_model`) + BM25 → reciprocal-rank fusion (top 10) → cross-encoder `ms-marco-MiniLM-L-6-v2` rerank → top 5 (`COACH_DOCTRINE_TOPK`). mem0 search costs one more embedding inside the mem0 server. So: 2 queries and 2 embedding calls per turn before the model starts. |
| 7 | Model call | `service.py:_chat_with_agent` | per turn | `async with ClaudeSDKClient(options)`: **a new CLI subprocess per turn**, which resumes the session JSONL from disk. The SDK prefers the CLI bundled in its wheel (`claude_agent_sdk/_bundled/claude`) over the npm `claude` on `PATH`. The in-process MCP server object `_vault_rag_server` is built once per process, but the SDK connects it to each new CLI. `client.query` + `receive_response`, not streamed to the caller (`include_partial_messages=False` on this path). Round trips = 1 + one per tool call. `search_vault` (`_search_vault_tool` → `retrieval.py:search_vault_warm`) can be called 0..n times, each a full retrieval (6a). |
| 8 | Session | `_sniff_session`, `SessionMap.set` | per conversation | The first turn of a `user_id` starts a new CLI session; later turns resume it. The map is in memory: a restart loses it, and the next turn starts a fresh session. |
| 9 | API-error check | `agent/failures.py:is_api_error_reply` | per turn | Fails fast on a CLI "API Error" draft. |
| 10 | Grounding gate + topic guard | `service.py:_gate_and_guard` → `integration.py:maybe_gate` ∥ `eval/topic_guard.py:maybe_guard` | per turn when on | Gate: `segmenter.segment` → **one batched judge call** (`judge.py:judge_claims`, `claude-sonnet-4-6`, only if the draft has `[[claim]]` tags) → `decide.decide` (pure) → **one rewrite call per demoted claim, sequential** (`gate.py:run_gate` loop → `rewriter.py:demote_to_question`, which sends only the claim text). The guard is one classifier call in parallel. No re-generation and no retry of the agent: a demotion rewrites that one claim into a question. **Fail-open:** any exception inside `run_gate` (an `LLMError` from a judge or rewrite call, a judge JSON parse error) makes `maybe_gate` return the whole draft ungated, tags stripped. Every call is `eval/llm.py:call_llm` = `subprocess.run(["claude","-p",...])` with the npm CLI, a cold start in `/app`, timeout `COACH_LLM_TIMEOUT_S` (60 s). |
| 11 | Persistence | `agent/hooks.py:write_inbox_entry` (live only, sync); `agent/memory.py:write_user_memory` via `BackgroundTasks` | per turn | Inbox file, then the reply. The mem0 write (gate on only; server-side `gpt-4o-mini` extraction) runs after the response is sent. Over real HTTP it does not delay the reply (MEASURED, §2.3). On `/turn` it runs **even for `channel: "test"`**; on `/turn/stream` it is skipped for test. Gate writes to the corpus and validations only when `persist` (non-test). |
| 12 | Reply | `service.py:turn` | per turn | `{"reply": ..., "crisis": false}`. With `COACH_DEBUG` (compose default `true`) the reply ends with `— kb sources: <slugs>`. |

### 1.2 Telegram path (where it differs)

- `telegram_bot/bot.py:on_message`: allowlist, `/restart`, welcome, voice → `telegram_bot/voice.py:transcribe_voice`
  (faster-whisper `base`, int8, CPU, in the bot container; the model is loaded at bot start), outreach record,
  daily quota, conversation log, then `_stream_reply`.
- `_stream_reply` calls `telegram_bot/coach_client.py:CoachClient.stream_turn` → **`POST /turn/stream`** with no
  `channel` (so `live`). `DEFAULT_TIMEOUT` sets an httpx **read** timeout of 240 s: the longest wait for the
  next chunk, not a cap on the turn. Every streamed `thinking` line resets it **[no thinking in prod, §6]**.
- `service.py:turn_stream` does the same stages with three differences. `_stream_agent` uses
  `include_partial_messages=True`, so the model's thinking streams to the bot live as `{"thinking": ...}`
  lines **[no thinking in prod, §6]**. With gate or guard on, the answer is **buffered** and sent as one `{"delta": ...}` after the gate.
  The memory write is a detached task.
- The bot edits a "thinking" bubble at most once per second or every 40 characters (`_EDIT_MIN_INTERVAL_S`,
  `_EDIT_MIN_CHARS`), then opens a separate answer message.
- On Telegram the user sees something after roughly compose + CLI start + first thinking tokens **[no thinking in prod, §6]**. The answer
  still waits for the whole turn plus the gate. With gate or guard on, the stream is silent from the last
  `thinking` line until the gated `delta`, so the bot times out only if that silent stretch (rest of the
  answer generation plus the gate) passes 240 s.

## 2. Timing per stage

### 2.1 What the coach logs today

`shared/perf.py:perf_step`/`perf_count` write one line per step to stdout (logger `coach.perf`, visible in
`docker logs`), format `<date> <time> coach.perf perf step=<name> ms=<n> [k=v ...]`. Fields are step name,
milliseconds, and flags (`gate=`, `model=`, `n=`, `error=`). **No message content.**

| Line | Emitted by | `/turn` | `/turn/stream` | `/outreach` |
|---|---|---|---|---|
| `doctrine_retrieve` | `_retrieve_doctrine_timed` (gate on) | yes | yes | yes |
| `memory_read` | `_read_memory_timed` (gate on) | yes | yes | yes |
| (raw-vault retrieval, gate off) | none | **not logged** | **not logged** | not logged |
| `agent_query` | `_chat_with_agent` (CLI start → last message, excludes compose) | yes | no | **yes** |
| `agent_total` | `turn` (compose + agent) | yes | no | no |
| `agent_stream gate=` | `turn_stream` (compose + agent) | no | yes | no |
| `agent_roundtrips n=` | `_stream_agent` | **no** | yes | no |
| `llm_subprocess model=` | `eval/llm.py:call_llm`, one per `claude -p` (judge, each rewrite, guard, validation detect) | yes | yes | **yes** |
| `gate_judge` | gate ∥ guard total | **every turn, also with gate and guard off** (then ~0 ms) | only when buffered (gate or guard on) | no |
| `turn_total gate=` | `turn` | yes | **no** | no |

The lines carry no turn id and no endpoint. Concurrent turns interleave and cannot be told apart, and the
`llm_subprocess` lines do not say whether they are judge, rewrite, guard or detect. `/outreach` (the
proactive nudge) emits `doctrine_retrieve`, `memory_read`, `agent_query` and `llm_subprocess` lines that look
like a turn's. The bot logs `coach turn metrics: count p50 p95 p99 outcomes` every 20 turns and
`coach turn failed` per failure (`telegram_bot/metrics.py:record`). Its window is in memory and resets at
restart. Voice transcription time is not logged.

### 2.2 Numbers

| Stage | Value | Label |
|---|---|---|
| Coach orchestration overhead, everything faked at 0 s, gate+guard on, 3 claims | `/turn` 7.9 ms, `/turn/stream` 8.8 ms (median of 20); gate off 4.3 / 5.8 ms. Rerun with the appendix code: 5.6 / 6.6 ms; gate off 3.7 / 4.5 ms | MEASURED |
| Doctrine retrieval, warm, CPU part (BM25 + fusion + cross-encoder rerank of 10 candidates; mock embedding) | 1.07-1.20 s question only; 1.41-1.57 s with a 1.3-8 kB brief; same on 500 and 3000 synthetic chunks (two runs) | MEASURED (this host: Xeon E5-2697 v2, 24 threads, CPU torch) |
| Query tokens the reranker keeps from a 1109-token query | 469 / 409 / 309 / 255 for passages of 40 / 100 / 200 / ≥254 tokens (pair cut to 512, longer side first) | MEASURED (tokenizer only) |
| Doctrine passage length in prod (decides how much of the query survives) | | UNKNOWN |
| Query embedding call (OpenAI) for doctrine and for mem0 search | | UNKNOWN |
| `doctrine_retrieve` in prod | ~1-3 s warm, 15.3 s cold | MEASURED 2026-07-04 |
| `memory_read` in prod | 2.35 s | MEASURED 2026-07-04 |
| Retriever build at process start (BM25 + cross-encoder load, model cached) | 1.0-9.2 s on 500-3000 synthetic chunks; most of it is the first cross-encoder load in a process | MEASURED (prod index size UNKNOWN) |
| CLI spawn overhead per `claude -p` | ~3.5-4 s (trivial `claude -p` 6.5 s wall, 2.8 s API) | MEASURED 2026-07-04 |
| CLI spawn + resume for the agent's SDK-bundled CLI | ~3.5-4 s assumed | ESTIMATE (the row above applied to another binary and path) |
| Model round trip (thinking + tool call or reply) | ~9-12 s each (four of the five rows of the 2026-07-04 table; the fifth, ~4 s, was tool execution). The turn took 51 s | MEASURED 2026-07-04 on `claude-sonnet-4-6`, CLI default effort |
| Same on today's `claude-sonnet-5`, effort `medium` | ~5-12 s (the single-shot A/B below ran about twice as fast as 4-6 at default effort) | ESTIMATE |
| Single-shot generation, `claude-sonnet-5` effort `medium` | 20.1 s wall, 16.7 s API (no tools, no retrieval) | MEASURED 2026-07-04 (A/B harness) |
| Round trips per turn now (after R2 removed two MCP servers) | | UNKNOWN (`agent_roundtrips`, §3) |
| `gate_judge` with one judge call, no demotion | 6.4 s **[6.4 s, §8 M8]** | MEASURED 2026-07-04 |
| Each extra demotion | +1 `claude -p`, sequential | READ FROM CODE; ~6.5 s each = ESTIMATE from the row above **[6.4 s, §8 M9]** |
| `claude -p` timeout per call | 60 s (`COACH_LLM_TIMEOUT_S`) | READ FROM CODE |
| Generation budget | 150 s (`COACH_STREAM_BUDGET_S`), covers compose + agent, not gate/guard | READ FROM CODE |
| Worst-case server time | 150 + 60 × (1 judge + N demotions) s; guard in parallel; on live turns with the gate on, the detect join can add up to 60 s if it outlasts generation | READ FROM CODE |
| Bot timeout | httpx read timeout 240 s between chunks, no cap on the whole turn; `thinking` lines reset it **[no thinking in prod, §6]** | READ FROM CODE |
| mem0 write | 5.9 s, now off the reply path | MEASURED 2026-07-04; off-path MEASURED now |
| Whether gate and guard are on in prod now | compose default `false`; the 2026-07-04 review saw both on | UNKNOWN |
| A current warm turn, gate on, 1-2 round trips, no demotion | ~2.5 compose + ~4 spawn + ~17-34 model + ~6.5 gate ≈ **30-47 s** **[6.4 s, §8 M10]** | ESTIMATE |
| Same, brief first turn with N demoted fact claims | + N × ~6.5 s (3 claims: ~50-67 s) **[6.4 s, §8 M11]** | ESTIMATE |

### 2.3 Measurement method (reproducible, no secret, no network, no model)

The scripts lived in a scratch dir outside the repo (`/tmp/coach-lat/`). Their essential code is in the
appendix, so anyone can recreate them. To reproduce:

1. Scratch venv: `uv venv -p 3.11 /tmp/coach-lat/venv`, then
   `VIRTUAL_ENV=/tmp/coach-lat/venv uv pip install --extra-index-url https://download.pytorch.org/whl/cpu
   --index-strategy unsafe-best-match -r services/coach/requirements.txt` (gave `claude-agent-sdk` 0.2.190,
   `llama-index-core` 0.14.26, `sentence-transformers` 6.3.0, `torch` 2.15.0+cpu).
2. **Orchestration harness** (appendix A.1). It imports `agent.service` and drives the real `/turn` and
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

   Run A, overhead: every fake at 0 s, 20 turns per scenario (the 4-9 ms in §2.2). Run B, timers: agent
   3.0, doctrine 1.0, mem0 read 0.5, mem0 write 2.0, each `claude -p` 1.0 s. Results of run B (median of
   3, ms):

   | Scenario | `/turn` | `/turn/stream` | `claude -p` calls |
   |---|---|---|---|
   | gate off, guard off | 4021 | 4021 | 0 |
   | gate+guard on, 0 claims | 7022* | 5024 | 1 (guard) |
   | 1 demoted claim | 8023* | 6024 | 3 |
   | 3 demoted claims | 10024* | 8024 | 5 |
   | 6 demoted claims | 13028* | 11024 | 8 |

   Read: compose = max(doctrine, memory) = 1.0 s (parallel). Agent after compose. Gate = judge + N rewrites in
   series (1 + N s); guard in parallel. \*`TestClient` waits for `BackgroundTasks`, so it adds the 2.0 s mem0
   write. A second script (appendix A.2) serves the same app on a real uvicorn on 127.0.0.1 with
   `httpx`. First run (the original script): `/turn` 5010-5040 ms, `/turn/stream` 5006-5012 ms. Rerun of
   the appendix code: `/turn` 5006-5012 ms, `/turn/stream` 5006-5014 ms. So over real HTTP the mem0 write is off the
   reply path. The fake counted one mem0 write per `/turn` with `channel: "test"` and none on `/turn/stream`.
3. **Retrieval benchmark** (appendix A.3). Synthetic corpus of 500 and 3000 chunks of random training
   words (no vault content), indexed with `MockEmbedding(1536)`. Then the real
   `vault_rag/retriever.py:build_retriever(index, top_k=5)`, timing `retrieve()` (median of 7) for the question
   alone and for synthetic briefs (run summary of 20 figures, 10/25/42 lap lines of 8 figures, 500-5000
   chars of clip text). The OpenAI embedding call is excluded.
4. **Truncation check** (appendix A.4): the `ms-marco-MiniLM-L-6-v2` tokenizer as loaded by
   `sentence_transformers.CrossEncoder` (`max_length` 512, `truncation_side` right), pair `(query, passage)`,
   `truncation=True` (what `CrossEncoder.predict` does through llama-index `SentenceTransformerRerank`). The
   default strategy cuts the longer of the two first, from its end. For a 1109-token query the kept query
   tokens were 469, 409, 309, 255, 255 for passages of 40, 100, 200, 254, 400 tokens. A question after a
   brief of 200 or 400 tokens survived against a 40-token passage; after 470 tokens it was cut.

The appendix code was rerun as printed, from a fresh directory, before this revision. Run B gave the same
medians as the table above, A.2 gave `/turn` 5006-5012 ms and `/turn/stream` 5006-5014 ms (the rerun numbers in step 2), and A.4 gave the token counts above.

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

# b) Versions. The npm CLI on PATH runs only the one-shot `claude -p` calls (gate, guard, detect);
#    the agent turn runs the CLI bundled in the claude-agent-sdk wheel when it is present.
docker exec coach-coach-agent-1 sh -c 'pip show claude-agent-sdk | sed -n 2p; echo "npm CLI (claude -p): $(claude --version)"'
docker exec coach-coach-agent-1 sh -c 'b="$(python3 -c "import os, claude_agent_sdk as s; print(os.path.dirname(s.__file__))")/_bundled/claude"; if [ -x "$b" ]; then echo "SDK bundled CLI (agent): $("$b" --version)"; else echo "no bundled CLI: the agent uses claude on PATH"; fi'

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
#    How many /outreach calls fed the same window (their lines mix in; count only):
docker logs --since 168h coach-coach-agent-1 2>&1 | grep -cE '"POST /outreach HTTP'

# d) Model round trips per turn (stream path only today)
docker logs --since 168h coach-coach-agent-1 2>&1 | grep -oE 'perf step=agent_roundtrips n=[0-9]+' | sort | uniq -c

# e) Step sequence of recent turns (time, step, ms, flags), to count claude -p calls per gate
docker logs --since 24h coach-coach-agent-1 2>&1 | grep -E ' coach\.perf perf step=' | awk '{$1=""; $3=""; $4=""; print}' | tail -120

# f) Bot-side end-to-end latency rollups and failures (numbers only). Keep this grep exact.
docker logs --since 168h coach-telegram-bot-1 2>&1 | grep -E 'coach turn (metrics|failed):'

# g) Agent sessions only: per round trip, timestamp, model, token usage incl. cache hits, block types and
#    tool names; no text. Judge, guard, rewrite and detect sessions (claude-sonnet-4-6) are filtered out.
docker exec coach-coach-agent-1 python3 -c '
import json,glob,os
want=os.environ.get("COACH_AGENT_MODEL") or "claude-sonnet-5"
sess=[]
for f in glob.glob("/root/.claude/projects/*/*.jsonl"):
    rows=[]
    for line in open(f):
        try: m=json.loads(line)
        except ValueError: continue
        if m.get("type")=="assistant": rows.append(m)
    if any(want in ((r.get("message") or {}).get("model") or "") for r in rows):
        sess.append((os.path.getmtime(f),rows))
print("agent sessions on disk:",len(sess))
for i,(_,rows) in enumerate(sorted(sess,key=lambda s:s[0])[-5:]):
    for m in rows:
        msg=m.get("message") or {}; u=msg.get("usage") or {}
        kinds=[b.get("type","")+(":"+b.get("name","") if b.get("type")=="tool_use" else "") for b in msg.get("content") or []]
        print(i,m.get("timestamp"),msg.get("model"),msg.get("id"),u.get("input_tokens"),u.get("cache_creation_input_tokens"),u.get("cache_read_input_tokens"),u.get("output_tokens"),kinds)'
```

Notes on the commands:

- (c) mixes in lines that are not turn steps. `gate_judge` is logged on every `/turn`, also with gate and
  guard off (then near 0 ms, pulling its p50 down), and on `/turn/stream` only when the answer is buffered.
  `/outreach` emits `doctrine_retrieve`, `memory_read`, `agent_query` and `llm_subprocess` lines with no
  marker. Read those percentiles with the gate/guard config from (a) and the outreach count next to (c).
- (e) prints whole perf lines. Those hold only step names, numbers and flags.
- (f) must not be loosened. The bot logs every outgoing HTTP request at INFO (httpx through
  `logging.basicConfig(level=INFO)` in `telegram_bot/bot.py`), and Telegram API request URLs carry the
  bot token. A wider grep would print it.
- (g) reads session transcripts, which hold conversations, but prints only numbers, model ids, message ids,
  block types and tool names. The agent CLI and every one-shot `claude -p` run with cwd `/app`, so all
  their sessions land in the same projects directory (`/root/.claude/projects/-app/`, where the 2026-07-04
  review found them). With gate and guard on, most files there are judge and guard sessions, so (g) keeps
  only files whose assistant messages carry the agent model. If `COACH_AGENT_MODEL` is ever set to
  `claude-sonnet-4-6`, that filter no longer separates them; then keep files with more than one distinct
  message id instead. One model reply can span several lines with the same message id (one per content
  block): count round trips by distinct id. `/root/.claude` is not on a volume (compose mounts `/vault`,
  `/corpus`, `/data` and `/root/.cache` only), so only sessions since the last container recreate exist; a
  plain restart keeps them.

**Smallest logging change that would give per-stage timing per turn** (described, not made). Every item
below is a number or a flag:

- `shared/perf.py`: a `ContextVar` turn id (8 hex chars) set at the start of `turn`/`turn_stream`/`outreach`,
  appended as `turn=<id>` to every `perf_step`/`perf_count` line.
- One `perf step=turn_start endpoint=/turn|/turn/stream|/outreach channel=<live|test> chars=<len(text)>
  resumed=<0|1>` line.
- `turn_total` on `/turn/stream` too, plus `first_byte` (first `thinking` or `delta` line yielded).
- `gate_judge` only when gate or guard is on, on both paths.
- `agent_roundtrips` on `/turn` (count `AssistantMessage` in `_extract_reply_and_sources`).
- `agent_first_message` (client open → first SDK message: spawn + resume + first-token latency).
- From the SDK `ResultMessage`: `duration_api_ms`, `num_turns`, input / cache-read / cache-creation / output tokens.
- `gate_judge ... claims=<n> demoted=<n> reads=<n> failopen=<0|1>` from `run_gate`'s decisions and
  `maybe_gate`'s except branch, and `kind=judge|rewrite|guard|detect` on `llm_subprocess` (a keyword argument
  of `call_llm`).

## 4. Effect of the first-turn brief

READ FROM CODE unless marked:

- **The coach has no notion of `<activity_brief>`.** The string appears nowhere in `services/coach/`. The
  brief and the question are one `text` and go, verbatim, to the doctrine retrieval query, the mem0 search
  query, the agent prompt, the mem0 write (on `/turn`, also for `channel: "test"`), and, on live channels
  with the gate on, the validation detector, plus the inbox entry on live channels.
- **Retrieval time**: flat in brief size. The cross-encoder truncates each pair to 512 tokens (MEASURED:
  +0.25-0.3 s for any brief over ~1.5 kB, no further growth up to 8 kB). The OpenAI embedding of a longer
  input and mem0's search are UNKNOWN but take one call each regardless.
- **Retrieval quality**: the brief is treated as part of the question. BM25 and the query embedding are
  dominated by lap figures and clip text. In the rerank, a long query keeps 509 − passage tokens, at least
  ~255 (MEASURED). A question after more than ~470 tokens of brief (roughly 1.9 kB at ~4 characters per
  token, ESTIMATE) never reaches the reranker. After a brief of 255-470 tokens it reaches it only for the
  shorter candidate passages. Prod passage lengths are UNKNOWN. The doctrine principles injected for the
  turn are therefore picked mostly by the brief, not by what was asked.
- **Prompt size**: client-reported (not measured) brief size is a ~20-figure summary, one line of ~8 figures
  per lap, and clip transcripts, "several thousand characters", with no cap. At ~4 characters per token that is
  roughly 1-2.5k input tokens (ESTIMATE). Next to the system prompt (6.5 kB), five doctrine chunks (up to
  512 tokens each) and the CLI's built-in tool definitions (offered because `tools` is unset; size UNKNOWN),
  this adds little time to the first round trip. The session is resumed, so the brief is also re-sent with
  the whole history on every later turn, cached or not (UNKNOWN; §3 g shows cache-read tokens).
- **Grounding**: the brief is not checked as a question, and it is not accepted as a source either. The judge
  sees only the reply's tagged claims and the sources from `service.py:_slugs_to_sources`: `D1` = joined
  doctrine text, `M1` = joined mem0 memories from **earlier** turns. Both are cut to 400 characters each in
  `judge.py:_fmt_sources`. The claim protocol (`coach_prompt_claims.md`) tells the model to cite `M1` for what
  the user said "in this conversation", but the judge's `M1` does not contain this turn's text. A
  per-conversation `user_id` has an empty mem0 on its first turn, so `M1` is absent. `decide.decide` then
  demotes every `type=fact` claim (typed mode: a fact needs a memory source), and **each demotion is a
  sequential `claude -p` rewrite (~6.5 s, ESTIMATE)** **[6.4 s, §8 M12]**. A longer brief invites more fact claims about the run,
  so it costs time through demotions, not through tokens. On later turns, mem0 may hold facts extracted from
  the brief (written in the background after turn 1), so `M1` can ground them then, but only those within
  its first 400 characters.
- The 400-character cut also means a conceptual claim supported by the 2nd-5th doctrine principle, or a fact
  in the 2nd-5th memory, is judged against text the judge cannot see. That is another source of demotions
  (quality and latency).

## 5. Options

Savings are ESTIMATES unless the basis says MEASURED. "Ship" means a coach release via `/coach-ship-it`.

1. **The judge writes the demotion questions.** `rewriter.py:demote_to_question` sends the rewriter only
   `CLAIM: "<text>"`; its `sources` argument is unused. `judge.py:judge_claims` already receives every claim
   in one call. So the judge prompt can ask for one more field per verdict, a ready demotion question
   following the rewriter's instruction (one short open question that keeps the hypothesis and drops the
   certainty). `Verdict` gets an optional `question`. `gate.py:run_gate` uses it for a `DEMOTE` decision, and
   calls `rewrite_fn` only when it is missing or empty, and on the existing no-verdict path. `decide` is
   unchanged. Saving: N × ~6.5 s for N demotions instead of (N−1) × ~6.5 s, with no added concurrency (basis:
   per-call cost MEASURED 2026-07-04; the sequential loop MEASURED by the harness). The judge's output grows
   by roughly 20 tokens per claim, so the judge call gets slightly longer (UNKNOWN, small next to a cold start) **[6.4 s, §8 M13]**.
   Risk: a judge prompt change. Check the question quality against today's rewriter output, and re-run the
   judge calibration (`eval/grounding/score_calibration.py`), because the extra task in the same prompt can
   shift verdicts. A bigger JSON reply adds one more way to fail parsing, which fails the whole gate open.
   So parse the question leniently and fall back per claim; never fail the verdict list over it. Size:
   small-medium (`judge.py`, `types.py`, `gate.py`; tests in `tests/test_grounding_judge.py`,
   `tests/test_grounding_gate.py`). Ship: yes.
2. **Overlap CLI start with retrieval.** In `_chat_with_agent`/`_stream_agent`, enter `ClaudeSDKClient`
   (spawn + session resume + MCP connect) concurrently with `_compose_turn_prompt`, then `query()`. Keep
   `_compose_turn_prompt` awaited in the endpoint's own task (its ContextVar writes feed the judge) and put
   the client start in the side task. Then the client is opened in one task and closed in another. In SDK
   0.2.190 that works: the read loop is a detached task (`_internal/query.py:Query.start` →
   `spawn_detached`), not an anyio task group bound to the opening task. `requirements.txt` only says
   `claude-agent-sdk>=0.2.87`, so the prod version is UNKNOWN (§3 b). The work order must check it in the
   image it ships and test the cross-task close. Saving: min(compose ~2.5 s, spawn ~3.5-4 s) ≈ 2-3.5 s every
   turn (ESTIMATE: the spawn figure was measured on 2026-07-04 for `claude -p`, not for the SDK's bundled
   CLI with resume and MCP connect). Risk: none to answers. Size: small. Ship: yes.
3. **Fewer agent round trips.** `service.py:_search_vault_tool`'s description says "Call this BEFORE composing
   a reply on every turn". That contradicts `coach_prompt.md` ("usually enough ... only if it doesn't
   cover"), and the tool description is what the model reads next to the tool. Fix it. Pass `tools=[]` so the
   CLI's built-in tools are neither offered nor attempted (they are only denied today). Set `max_turns` (for
   example 3). If §3 g shows `ToolSearch` blocks, also disable the CLI's tool-search deferral. Saving: one
   round trip, ~5-12 s, on the turns that make one now (share UNKNOWN, §3 d). That is an ESTIMATE: the
   2026-07-04 round trips took ~9-12 s on `claude-sonnet-4-6` at the CLI's default effort, and the agent now
   runs `claude-sonnet-5` at `medium`. Risk: low; the deterministic pre-retrieval still grounds every turn,
   and dig-deeper on a topic shift becomes rarer. Size: small. Ship: yes.
4. **This turn's own words as a grounding source.** Pass the current user text (and, for the external client,
   the brief) to the judge as a memory-kind source (for example `M0`, tier 1), so a fact the user just stated is
   grounded instead of demoted. Raise the 400-character cut for it, and for `M1` too: today both `D1` and
   `M1` are cut to 400 characters in `judge.py:_fmt_sources`, so most of a brief, and every memory past the
   first 400 characters, would never reach the judge. Saving: N × ~6.5 s on brief turns **[6.4 s, §8 M14]**, and replies stop
   asking back facts the user just gave. With option 1 in place the saving is fewer demotions (quality), not
   calls. Risk: medium. It changes what the gate accepts, so it needs a spec decision (`agent/memory.py` says
   the coach knows facts about the person "ONLY from what that person actually said", which this message is)
   and a calibration re-check (`eval/grounding/score_calibration.py`). Size: medium. Ship: yes.
5. **Concurrent demotion rewrites** (fallback if option 1 fails its quality or calibration check). In
   `eval/grounding/gate.py:run_gate`, run `rewrite_fn` for the demoted claims in a thread pool, then apply
   the side effects in the original claim order: `out_lines`, `corpus.append` and `validations.open` must keep
   today's loop order. Saving: (N−1) × ~6.5 s **[6.4 s, §8 M15]**, ESTIMATE that assumes no CPU contention among N cold CLI
   starts in one container. Risk to the guarantee: not none. Any `LLMError` inside `run_gate` makes
   `integration.py:maybe_gate` return the whole draft ungated with tags stripped, so every claim reaches the
   user as an assertion. N simultaneous `claude -p` processes, plus the guard, on one subscription token in
   one container raise the chance of a rate limit, a timeout or a memory failure, and each such failure is a
   fail-open reply. A batched variant (one rewrite prompt returning N questions) avoids the concurrency but
   adds parse and count-mismatch failures on the same fail-open path. Size: small, tests in
   `tests/test_grounding_gate.py`. Ship: yes.
6. **`COACH_LLM_EFFORT=low`** for the `claude -p` calls. The env switch exists (`eval/llm.py:_effort`). Saving:
   ~2-4 s per call **[6.4 s, §8 M16]**, judge and guard every turn plus each rewrite (ESTIMATE from the 2026-07-04 review, never
   measured). Risk: judge calibration drift; run the calibration first. Size: config. Ship: no code ship; an
   `.env.coach` change and `docker compose up -d coach-agent` on the live stack.
7. **Persistent per-conversation `ClaudeSDKClient`** (2026-07-04 R8). Keep one connected client per `user_id`
   and call `query()` per turn. Saving: ~3.5-4 s spawn + resume per turn (ESTIMATE: spawn measured
   2026-07-04 for `claude -p`, not for the SDK). It overlaps with option 2. Risk: medium (idle processes,
   eviction, concurrent turns of one user, restart). Size: medium. Ship: yes. The same idea for the gate
   (judge, guard and rewrites through warm SDK clients instead of `claude -p`) saves ~3.5-4 s per call on the
   critical path (ESTIMATE).
8. **Streaming.** `/turn/stream` exists (§6). It cuts the perceived wait, not the total **[no thinking in prod, §6]**.
9. **Retrieve on the question.** In `_compose_turn_prompt`, take `<activity_brief>...</activity_brief>` out of
   the retrieval and mem0-search query (keep it in the prompt). Saving: <0.5 s (MEASURED CPU part), but it
   fixes the truncation problem in §4. Risk: none to the guarantee. Size: small. Ship: yes.
10. **Faster judge or guard model; prompt caching.** The judge and rewriter models are hard-coded
    (`judge.py`, `rewriter.py`, `eval/llm.py:DEFAULT_MODEL` = `claude-sonnet-4-6`). A smaller model needs
    calibration. The CLI caches prompts itself; whether later turns hit the cache is UNKNOWN until §3 g
    runs. Saving: UNKNOWN; measure before building.

Already done and not repeated here: model/effort pin, MCP servers reduced to the in-process `vault_rag`,
memory write and validation detect off the critical path, warm start, doctrine ∥ memory (2026-07-04 R1-R7).

## 6. What the calling client can change

| Change | Coach support today | Expected effect |
|---|---|---|
| **Put the question first, brief after** | yes, no coach work | The reranker always sees the question. Today a question placed after more than ~470 tokens of brief is cut from every rerank pair, and after a shorter brief from the pairs with longer passages (MEASURED: a long query keeps 509 − passage tokens, at least ~255). Better-matched doctrine. No time change. |
| **Smaller brief** (summary figures that matter, laps aggregated, clip text trimmed) | yes | Little retrieval time (flat, MEASURED). Fewer fact claims about the run → fewer demotions → ~6.5 s each avoided (ESTIMATE) **[6.4 s, §8 M17]**. Less history re-sent on every later turn. Under ~470 tokens with the question last, the question survives at least the shortest passages. |
| **`POST /turn/stream`** | yes: `service.py:turn_stream` | Same body as `/turn` (`user_id`, `text`, `language_code`, `channel`; `channel: "test"` is honoured). **In production (seen 2026-12-06, code before PR #209) no `{"thinking": ...}` line arrived:** the Claude CLI omits thinking text in a non-interactive (SDK) session unless `--thinking-display` is passed, and the coach did not pass it. So with gate or guard on, the stream sent nothing until the one answer delta after the gate, and the perceived wait was the whole turn. PR #209 (merged, **not shipped, not yet seen in production**) adds `{"stage": ...}` lines: `retrieving` as the first line of every non-crisis turn, then `generating`, then `checking` when gate or guard runs, the current one repeated every 15 s as a keep-alive while generating or checking is silent. It also passes `--thinking-display summarized` while `COACH_STREAM_RATIONALE` is on, so `{"thinking": ...}` lines can arrive when the model thinks (a turn may have none). The line contract is `services/coach/README.md` "Turn protocol". Unchanged: `{"delta": "..."}` answer text, sent as **one delta after the gate** when gate or guard is on; a final `{"delta": "\n\n— kb sources: ..."}` when `COACH_DEBUG` is on; last `{"done": true, "crisis": bool}`, plus `"error"` after a canned reply. Effect once PR #209 ships (unverified): first bytes when the turn starts, and a line at least every 15 s through generation and the gate; total unchanged. A per-read timeout on the client then measures the longest silent gap, not the turn. The `thinking` text is not gated, so it must not be shown as the answer. Note: on `/turn/stream` a test-channel turn writes no mem0 memory, so later turns of the conversation cannot ground on facts from the brief. |
| **Dedicated activity-feedback contract** (a structured `activity` field instead of free text in `text`) | no; needs a spec and coach work | The coach could keep the activity out of the retrieval query, give it to the judge as a user-data source (option 4), store it once per conversation instead of re-sending it in history, and template the summary. Expected: removes run-fact demotions (N × ~6.5 s **[6.4 s, §8 M18]**) and the truncation problem. Ship: yes. |

*2026-12-09 (C1): the `/turn/stream` row said `{"thinking": ...}` lines arrive live while the model reasons, giving first bytes after compose + CLI start + first thinking (a few seconds); changed because none reached production (CLI omits thinking without `--thinking-display`), fixed by PR #209, not shipped yet.*

Context from the client side (client-reported, from its code and docs, NOT measured): the client waits up
to its connector timeout, default 240 s (range 30-600 s), one attempt, no retry. On `/turn` the coach sends
nothing until the reply is complete, so for that endpoint a per-read timeout and a total cap behave the
same. The client therefore outlasts the 150 s generation budget and receives the coach's canned reply
rather than timing out first, but a turn whose gate runs long after generation can still pass 240 s
(worst case §2.2). The client documentation's two claims need correcting. "150 s server budget per turn":
the budget covers retrieval and generation, not the gate. "Every answer is grounded in the vault": the gate
grounds tagged claims against doctrine distilled from the vault and against mem0; untagged text passes
through, a gate error passes the whole draft through ungated, and with the gate off nothing is checked.

## 7. Recommended first order of work

1. **Gate: the judge writes the demotion questions, with a per-claim rewrite fallback; log `demoted=`,
   `failopen=` and call `kind=`.** One work order in `eval/grounding/judge.py`, `types.py`, `gate.py` +
   `eval/llm.py`. It cuts the brief first turn the most **[6.4 s, §8 M19]**, adds no concurrent `claude -p`, and leaves `decide`
   unchanged. Acceptance: the rewrite-quality comparison and the judge calibration hold. Verify the timing
   with the harness of appendix A.1, with the fake judge answering a `question` per verdict. 6 demotions
   should go from 13.0 s to ~7.0 s on `/turn` (TestClient) and from 11.0 s to ~5.0 s on `/turn/stream`, with
   1 s fakes and 2 `claude -p` calls (judge + guard) instead of 8 (judge + 6 rewrites + guard). If the calibration fails, option 5 (concurrent rewrites,
   side effects in loop order) is the fallback, with its fail-open risk stated in the order.
2. **Agent loop: overlap CLI start with compose (after checking the prod SDK version, §3 b), correct the
   `search_vault` description, `tools=[]`, `agent_roundtrips` on `/turn`.** One work order in
   `agent/service.py`. Before it, the owner runs §3 b, c, d and g so the round-trip saving is measured, not
   assumed.
3. **Spec decision, then work order: this turn's own words (and the brief) as a grounding source for the
   judge, with a larger cut than 400 characters for `M0` and `M1`.** This is what makes a brief-heavy first
   turn both faster and better. Do it after the calibration re-check that the queue item "Coach to Claude 5:
   grounding re-calibration first" already asks for.

Ship needed for this report: none.

## 8. What production showed on 2026-12-06

Taken from the coach service's timing log lines (`coach.perf`) of two production turns only, as handed to
this revision. Nothing was re-measured and no message content was read. Grounding gate and topic guard
were both ON. Production SDK: `claude-agent-sdk` 0.2.189.

| Turn | What the timing lines show |
|---|---|
| A, about 113 s | memory read 2.5 s; agent stream 53 s over 6 round trips; guard 5.3 s; the judge call hit its 60 s timeout (`COACH_LLM_TIMEOUT_S`), so the gate failed open and the reply went out without the gate check |
| B, the turn before A | agent 25.6 s; gate step 70 s; total 100.8 s |

**The report's assumption of a judge call of about 6.4 s (§2.2, MEASURED 2026-07-04) does not hold in
production.** One judge call ran into the 60 s cap, and the gate step of the turn before took 70 s. The
~6.5 s per demotion rewrite is derived from the same row (§2.2), so it is unproven too. Real per-call
durations need the `kind=` field on `llm_subprocess` (§3). Each statement below rests on that assumption
and is marked in place. Its text is unchanged; marked 2026-12-09 because of the two turns above:

- M1 (Summary): "about 6.5 s per call" for each `claude -p`.
- M2 (Summary): the ranking of options by seconds saved.
- M3 (Summary table, option 1): N × ~6.5 s saved; ~20-39 s on a brief first turn.
- M4 (Summary table, option 4): N × ~6.5 s saved on brief turns.
- M5 (Summary table, option 5): (N−1) × ~6.5 s saved.
- M6 (Summary table, option 6): ~2-4 s saved per call, scaled to calls of about 6.5 s.
- M7 (Summary, first order of work 1): "the biggest saving for the reported case".
- M8 (§2.2): `gate_judge` with one judge call, 6.4 s.
- M9 (§2.2): each extra demotion ~6.5 s.
- M10 (§2.2): a current warm turn ≈ 30-47 s, with ~6.5 s for the gate.
- M11 (§2.2): brief first turn + N × ~6.5 s (3 claims: ~50-67 s).
- M12 (§4): each demotion a ~6.5 s rewrite.
- M13 (§5 option 1): the judge's longer output is "small next to a cold start".
- M14 (§5 option 4): N × ~6.5 s saved on brief turns.
- M15 (§5 option 5): (N−1) × ~6.5 s saved.
- M16 (§5 option 6): ~2-4 s saved per call.
- M17 (§6, smaller brief): ~6.5 s avoided per demotion.
- M18 (§6, activity contract): N × ~6.5 s of run-fact demotions removed.
- M19 (§7, order 1): "cuts the brief first turn the most".

Also from these lines, for the record, without changing any option. §2.2 had the round trips per turn as
UNKNOWN; turn A made 6. §5 option 2 checked the cross-task open and close on SDK 0.2.190; production runs
0.2.189. Both turns ran before PR #209, so they say nothing about stage lines (§6).

## Appendix: harness code

Scratch code, not part of the coach. Python 3.11, the venv of §2.3. Run each from a scratch dir with
`PYTHONPATH=<repo>/services/coach COACH_API_ALLOW_OPEN=1 /tmp/coach-lat/venv/bin/python <script>.py`.
No network (the cross-encoder must already be in the Hugging Face cache, or the first run downloads it),
no secret, no model call.

### A.1 `turn_timing.py`: orchestration with fakes (runs A and B)

```python
import io, json, logging, os, re, statistics, subprocess, tempfile, time, types
TMP = tempfile.mkdtemp(prefix="coach-lat-")
os.environ.update(COACH_INBOX_ROOT=f"{TMP}/inbox", COACH_GROUNDING_CORPUS_DIR=f"{TMP}/corpus",
                  COACH_DEBUG="false")
import claude_agent_sdk
from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

DELAYS = dict(agent=0.0, retrieve=0.0, mem_read=0.0, mem_write=0.0, llm=0.0)
DRAFT = {"text": "ok"}
COUNTS = dict(llm=0, mem_add=0)

class FakeSDKClient:                      # replaces the CLI subprocess of the agent turn
    def __init__(self, options=None): self.options = options
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def query(self, q): self.q = q
    async def receive_response(self):
        import asyncio
        await asyncio.sleep(DELAYS["agent"])
        yield AssistantMessage(content=[TextBlock(text=DRAFT["text"])], model="fake")
        yield ResultMessage(subtype="success", duration_ms=0, duration_api_ms=0, is_error=False,
                            num_turns=1, session_id="sess-fake", total_cost_usd=0.0, usage={}, result="")
claude_agent_sdk.ClaudeSDKClient = FakeSDKClient

class _Node:
    def __init__(self, i): self._t, self.metadata, self.score = f"principle {i}", {"slug": f"p{i}"}, 1.0
    def get_content(self): return self._t
class FakeRetriever:
    def retrieve(self, q): time.sleep(DELAYS["retrieve"]); return [_Node(i) for i in range(5)]
class FakeMem0:                           # empty memory = first turn of a new user_id
    def search(self, user_id, query, limit): time.sleep(DELAYS["mem_read"]); return []
    def add(self, user_id, text): time.sleep(DELAYS["mem_write"]); COUNTS["mem_add"] += 1; return {}
    def delete(self, user_id): return {}

def fake_run(cmd, capture_output=True, text=True, timeout=None):   # replaces `claude -p`
    COUNTS["llm"] += 1; time.sleep(DELAYS["llm"]); prompt = cmd[2]
    if prompt.startswith("You are a grounding judge"):              # every claim ungrounded
        out = json.dumps({"verdicts": [
            {"claim_id": c, "derived_type": t, "grounded": False, "grounded_by": [],
             "contradicts": False, "rationale": ""}
            for c, t in re.findall(r"^(c\d+) \| label=(\w+)", prompt, re.M)]})
    elif prompt.startswith("Rewrite the coach"): out = "Is that how it felt?"
    elif prompt.startswith("You are a strict content classifier"):
        out = json.dumps({"on_topic": True, "offers_file": False, "reason": ""})
    else: out = json.dumps({"outcomes": []})
    return types.SimpleNamespace(returncode=0, stderr="",
                                 stdout=json.dumps({"result": out, "is_error": False}))

import eval.llm as llm
llm.subprocess = types.SimpleNamespace(run=fake_run, TimeoutExpired=subprocess.TimeoutExpired)
import agent.memory as memory, agent.retrieval as retrieval
from agent import service as svc
from fastapi.testclient import TestClient
retrieval.set_retriever_for_tests(FakeRetriever())
retrieval.set_doctrine_retriever_for_tests(FakeRetriever())
perf = io.StringIO()
logging.getLogger("coach.perf").addHandler(logging.StreamHandler(perf))   # perf lines, if wanted

def draft_with(n):                        # n fact claims citing M1 -> all demoted with empty memory
    return "\n".join([f"[[claim id=c{i} type=fact cite=M1]] You ran lap {i} faster." for i in range(1, n + 1)]
                     + ["What did the last kilometre feel like?"])

def scenario(client, name, *, gate, delays, n_claims, path, channel="test", reps):
    os.environ["COACH_GROUNDING_GATE"] = os.environ["COACH_TOPIC_GUARD"] = "1" if gate else "0"
    DELAYS.update(delays); DRAFT["text"] = draft_with(n_claims) if gate else "A plain reply."
    memory.set_client_for_tests(FakeMem0()); COUNTS.update(llm=0, mem_add=0)
    body = {"user_id": "lat-u1", "text": "<activity_brief>x</activity_brief> How did I do?", "channel": channel}
    times = []
    for _ in range(reps):
        t0 = time.perf_counter()
        if path == "/turn": client.post(path, json=body).raise_for_status()
        else:
            with client.stream("POST", path, json=body) as r:
                for _ in r.iter_lines(): pass
        times.append(time.perf_counter() - t0); svc._sessions.reset("lat-u1")
    print(f"{name:40s} {path:13s} median={statistics.median(times)*1000:8.1f} ms "
          f"claude_p/turn={COUNTS['llm']/reps:.1f} mem0_add/turn={COUNTS['mem_add']/reps:.1f}")

zero = dict(agent=0, retrieve=0, mem_read=0, mem_write=0, llm=0)
timed = dict(agent=3.0, retrieve=1.0, mem_read=0.5, mem_write=2.0, llm=1.0)
if __name__ == "__main__":
    with TestClient(svc.app) as client:
        for path in ("/turn", "/turn/stream"):             # run A: coach overhead only
            scenario(client, "A gate off", gate=False, delays=zero, n_claims=0, path=path, reps=20)
            scenario(client, "A gate+guard on, 3 claims", gate=True, delays=zero, n_claims=3,
                     path=path, reps=20)
        for path in ("/turn", "/turn/stream"):             # run B: orchestration with timers
            scenario(client, "B gate off", gate=False, delays=timed, n_claims=0, path=path, reps=3)
            for n in (0, 1, 3, 6):
                scenario(client, f"B gate+guard on, {n} demoted", gate=True, delays=timed,
                         n_claims=n, path=path, reps=3)
```

To check option 1 with it: have the fake judge add `"question": "Is that how it felt?"` to each verdict.

### A.2 `uvicorn_check.py`: the same app over real HTTP

```python
import os, socket, sys, threading, time
sys.path.insert(0, os.path.dirname(__file__))
import turn_timing as tt                  # A.1 (its runs sit under __main__)
import httpx, uvicorn
from agent import service as svc

s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
server = uvicorn.Server(uvicorn.Config(svc.app, host="127.0.0.1", port=port, log_level="warning"))
threading.Thread(target=server.run, daemon=True).start()
while not server.started: time.sleep(0.05)
os.environ["COACH_GROUNDING_GATE"] = os.environ["COACH_TOPIC_GUARD"] = "1"
tt.DELAYS.update(agent=3.0, retrieve=1.0, mem_read=0.5, mem_write=2.0, llm=1.0)
tt.DRAFT["text"] = tt.draft_with(0); tt.memory.set_client_for_tests(tt.FakeMem0())
with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60) as c:
    for path in ("/turn", "/turn/stream"):
        for _ in range(3):
            body = {"user_id": "lat-u2", "text": "How did I do?", "channel": "test"}
            t0 = time.perf_counter()
            if path == "/turn": c.post(path, json=body).raise_for_status()
            else:
                with c.stream("POST", path, json=body) as r:
                    for _ in r.iter_lines(): pass
            print(f"{path:13s} {1000*(time.perf_counter()-t0):8.1f} ms")
            svc._sessions.reset("lat-u2"); time.sleep(2.5)   # let the background mem0 write finish
server.should_exit = True
```

### A.3 `retrieval_timing.py`: the real retriever on a synthetic corpus

```python
import random, statistics, time
from llama_index.core import PropertyGraphIndex, StorageContext
from llama_index.core.embeddings import MockEmbedding
from llama_index.core.graph_stores.simple_labelled import SimplePropertyGraphStore
from llama_index.core.indices.property_graph import ImplicitPathExtractor
from llama_index.core.schema import TextNode
from vault_rag.retriever import build_retriever

random.seed(7)
WORDS = ("tempo threshold easy recovery long run interval cadence heart rate zone fatigue sleep fuel "
         "hydration taper base build race pace effort breathing hill stride mileage rest strength").split()
para = lambda n: " ".join(random.choice(WORDS) for _ in range(n)) + "."
QUESTION = "Why did my heart rate climb so much in the second half even though my pace stayed easy?"

def brief(laps, clip_chars):
    summary = "Run summary: " + ", ".join(f"figure{i} {random.randint(1, 999)}" for i in range(20))
    lap_lines = "\n".join(f"Lap {i}: " + " ".join(str(random.randint(100, 300)) for _ in range(8))
                          for i in range(1, laps + 1))
    clips = ""
    while len(clips) < clip_chars: clips += para(25) + " "
    return f"<activity_brief>\n{summary}\n{lap_lines}\nClips: {clips}\n</activity_brief>\n\n"

for n_nodes in (500, 3000):
    nodes = [TextNode(text=" ".join(para(40) for _ in range(8)), metadata={"slug": f"s{i}"})
             for i in range(n_nodes)]
    index = PropertyGraphIndex(nodes=nodes, embed_model=MockEmbedding(embed_dim=1536),
                               storage_context=StorageContext.from_defaults(
                                   property_graph_store=SimplePropertyGraphStore()),
                               kg_extractors=[ImplicitPathExtractor()], show_progress=False)
    t0 = time.perf_counter(); r = build_retriever(index, top_k=5)
    print(f"{n_nodes} chunks: build_retriever {time.perf_counter()-t0:.2f} s")
    r.retrieve(QUESTION)                  # warm torch
    for label, text in (("question only", QUESTION), ("10 laps, 500 chars clips", brief(10, 500) + QUESTION),
                        ("25 laps, 2000 chars", brief(25, 2000) + QUESTION),
                        ("42 laps, 5000 chars", brief(42, 5000) + QUESTION)):
        ts = []
        for _ in range(7):
            t0 = time.perf_counter(); r.retrieve(text); ts.append(time.perf_counter() - t0)
        print(f"   {label:28s} {len(text):5d} chars: median {statistics.median(ts)*1000:.0f} ms")
```

### A.4 `trunc_kept.py`: how much of the query the reranker keeps

```python
from sentence_transformers import CrossEncoder
ce = CrossEncoder("cross-encoder/ms-marco-MiniLM-L-6-v2")
tok = ce.tokenizer                        # max_length 512, truncation_side right
query = " ".join(["pace"] * 1100) + " why did my heart rate climb"
for n in (40, 100, 200, 254, 400):
    enc = tok(query, " ".join(["tempo"] * n), truncation=True, max_length=ce.max_length)
    print(f"passage {n:3d} tokens: query tokens kept {enc['token_type_ids'].count(0) - 2}")
for nb in (200, 400, 470):
    enc = tok(" ".join(["pace"] * nb) + " why did my heart rate climb", " ".join(["tempo"] * 40),
              truncation=True, max_length=ce.max_length)
    print(f"brief {nb} tokens, passage 40: question kept = {'climb' in tok.decode(enc['input_ids'])}")
```

## Corrections after review (PR #193)

- Concurrent rewrites (now option 5) are not risk-free: more simultaneous `claude -p` raise the chance of
  a fail-open gate. Their saving assumes no CPU contention.
- Added the judge-written question (now option 1), which replaces concurrent rewrites as the first order of
  work.
- The reranker keeps 509 − passage tokens of a long query (at least ~255), not "the first ~255".
- §3 b also prints the SDK-bundled CLI version. §3 g keeps only agent sessions and notes that the projects
  directory is not on a volume.
- §2.1 and §3 c: `gate_judge` on every `/turn`, and `/outreach` lines mixed into the percentiles.
- The bot's 240 s is a per-read timeout, not a turn cap.
- Option 2 and option 3 savings and the round-trip figure are relabelled ESTIMATE, with their basis.
- The harness code is in the appendix.
- Validation detect calls only with the gate on. `M1` is cut to 400 characters too. Option 2 depends on
  the SDK version. Caution on the §3 f grep.

## Corrections 2026-12-09

- C1, §6 `/turn/stream` row: corrected (old and new in the note under the §6 table).
- Statements that assume thinking lines reach the client, text unchanged, marked
  **[no thinking in prod, §6]**: Summary table option 8 ("live `thinking` lines within seconds"), §1.2
  (three places: thinking lines reset the bot's read timeout, stream live, and are the first thing the
  user sees), §2.2 bot timeout row, §5 option 8. Why: in production no thinking line arrived before PR #209,
  which is merged but not shipped.
- Statements resting on the 6.4 s judge call: marked M1-M19, listed in §8.
