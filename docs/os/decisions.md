# Decisions

Newest first. Only decisions with evidence; date = PR merge or spec date. PR links are to
`https://github.com/ironforce365/painforwisdom/pull/<n>`. `kn-…` ids: `jarvis learn show <id>`.
Add new entries at the top, same shape.

## 2026-12

- **2026-12-07 The coach runs one turn per user at a time, on `/turn/stream` and `/turn` alike (`agent/service.py:_user_turns`). A turn takes its user's lock before any work (compose, retrieval, generation) and keeps it until it has stored its session and written its inbox entry and memory, or failed; turns of one user run in arrival order, turns of different users never wait on each other. The wait counts against the waiting turn's own budget (`COACH_STREAM_BUDGET_S`); when it runs out the turn ends as a budget expiry (canned delta, `done` with error `budget_exceeded`). While waiting, `/turn/stream` repeats `{"stage": "retrieving"}` as a keep-alive; no new line type. A user's lock entry exists only while one of their turns holds or waits for it; a detached memory write keeps the lock at most `MEMORY_HOLD_S` (30 s).** Why: since the stream body runs on after its client leaves (decision 2026-12-05, PR 209), a second turn of the same user could start while the first still ran. Both resumed the same agent session in two CLI processes, the inbox got B before A, and A's session id was stored last, so B's exchange dropped out of the conversation the next turn resumes. Not cancelling the running turn instead: that loses the first exchange, which the user already sent and may have partly seen. Not one global lock: turns of different users share no session, inbox entry or memory, and a global lock would make every user wait behind the slowest turn. Waiting line: a repeated `retrieving` rather than a new `waiting` stage, so client rules do not change (same line types, keep-alives already allowed); the wait can last up to the whole budget, and a silent stream that long is what made an external client take the coach for halted. `/outreach` does not take the lock (out of scope). Source: task t-8f7e6697 (cluster k-7dba2fa9), `services/coach/tests/test_agent_turn_serialization.py`, `services/coach/tests/test_agent_turn_locks.py`.
- **2026-12-07 The Telegram reader closes its /turn/stream connection itself at the 240 s whole-turn limit (`coach_client.stream_turn`: a timer shuts the socket down, then closes the response) and the turn is recorded exactly once in the turn metrics, as `timeout`. After its own deadline the bot waits for the worker thread's read to return (at most `_STREAM_CLOSE_GRACE_S` = 5 s, after the user already has the timeout reply) and throws `TurnTimeout` into the stream generator so a turn abandoned on a chunk is recorded too.** Why: before, the limit was only checked when a line arrived, so after the bot gave up the worker thread stayed blocked in the read until the coach sent its next line, and a generator the bot abandoned after a chunk was garbage collected without any metrics record. The coach server now keeps running a turn after the client leaves, so the reader must leave cleanly and promptly. The socket is shut down, not only closed: closing a socket from another thread does not wake a `recv()` blocked on it on Linux (a test without the shutdown stays blocked); the mock transports in tests have no socket and use the response close. A stream stopped by the caller before the limit still records nothing, as before; line handling is unchanged. Source: task t-3c6ff6bf (cluster k-7dba2fa9), `services/coach/tests/test_coach_client_stream.py`, `services/coach/tests/test_coach_client_stall_socket.py`, `services/coach/tests/test_telegram_stream.py`.
- **2026-12-06 Every coach retrieval emits one perf line with `chunks=<n>` and, when it failed, `error=<ExceptionClass>`: `doctrine_retrieve` (pre-retrieval, gate on), `vault_retrieve` (pre-retrieval, gate off; new) and `search_vault` (each agent tool call; new). Numbers and class names only. `_retrieve_doctrine_timed` also catches anything the retrieval call raises, including a `TypeError` from a function without the `stats=` parameter, and degrades to no doctrine.** Why: review of the final cluster PR (point 6) found the `stats=` call outside the never-raises guard, so such a function would crash the turn instead of degrading, and found the failure fields only on the doctrine path; a raw-vault or tool-call failure was still visible only as a traceback. The two new lines are emitted from `agent/retrieval.py` (`retrieve_for_turn_rich`, `search_vault_warm`) so every caller gets them. What a turn does on failure is unchanged (answer without the context; the tool returns `[]`). Source: task t-0230c692 reopen 1 (cluster k-888c31cf), `services/coach/tests/test_agent_doctrine_retrieval_loop.py`.
- **2026-12-05 `POST /turn/stream` reports progress with `{"stage": "<name>"}` lines: `retrieving` (first line, before any retrieval work), `generating` (retrieval done, model starts), `checking` (only when the grounding gate or the topic guard will run), in that order; while generating or checking runs and nothing else was sent for 15 s, the current stage line is repeated as a keep-alive. Thinking, delta and done lines keep their shape and order; stage lines carry no text and are never the answer. The streaming agent turn also passes `--thinking-display summarized` to the CLI while `COACH_STREAM_RATIONALE` is on.** Why: an external client saw nothing for 113 s on a /turn/stream turn and took the coach for halted (retrieval 2.5 s, generation 53 s over 6 model round trips, then the gate, answer buffered for the gate). Thinking text is not a reliable progress signal: the CLI bundled with claude-agent-sdk 0.2.189 (Claude Code 2.1.332) asks the API for thinking display "omitted" on every request of a non-interactive (SDK) session unless the session starts with an explicit `--thinking-display`, so thinking blocks came back as signature only and `_walk_stream` had no text to send (the sanitiser never saw any); and even with summarized display, adaptive thinking at effort medium lets the model skip thinking. Only the display flag was added: model, effort and thinking mode are unchanged. The stage contract and an example stream: `services/coach/README.md` "Turn protocol". Also: the rationale sanitiser no longer holds back text after a "<" that cannot become a protocol tag ("pace < 5:00"), which delayed all later thinking to the end of the stream. Reopened (review of the final PR): the stream body runs as a task of its own and hands lines to the response without waiting for the client. A budget expiry therefore always lands inside the body's `asyncio.timeout` and ends with the canned delta and `done` with error `budget_exceeded`; the first version parked the body outside that timeout after each line and cut the stream. A client that goes away stops only the sending, and the turn still runs its gate, session store, inbox entry and memory write. Any exception raised during generation (a CLI that does not start included) now ends as a caught failure, `done` with error `agent_failed`. The SDK floor is now 0.2.189, which production runs; the lowest SDK whose bundled CLI accepts `--thinking-display` is 0.1.58 (CLI 2.1.97). Source: task t-7b9091da (cluster k-888c31cf), `services/coach/tests/test_agent_stream_stages.py`, `services/coach/tests/test_agent_stream_integration.py`.
- **2026-12-05 The coach's vault and doctrine retrievers run llama_index fully synchronous (`vault_rag/retriever.py:build_retriever` passes `use_async=False` to the property-graph retriever); the coach calls them only from worker threads (`asyncio.to_thread`). `nest_asyncio` is not used.** Why: llama_index's `PGRetriever` defaults to `use_async=True`, so each sync `retrieve()` ran `asyncio.run` on a new event loop inside the worker thread and closed it, while the index's `OpenAIEmbedding` kept one `AsyncOpenAI` client whose pooled keep-alive connection stayed bound to the closed loop. The next retrieve on the same retriever failed in milliseconds, before any network I/O, with "Event loop is closed", which llama_index's `asyncio_run` re-raises as "Detected nested async"; `retrieve_doctrine_for_turn` and `search_vault_warm` swallowed it, so every second doctrine retrieval in the process (pre-retrieval on /turn, /turn/stream and so Telegram, and the `search_vault` tool) returned nothing. The sync path uses the thread-safe sync OpenAI client and no event loop. `nest_asyncio.apply()` would patch the global loop and hide the fault. Also: the `doctrine_retrieve` perf line carries `chunks=<n>` and, when retrieval failed, `error=<ExceptionClass>` (`perf_step` yields its fields dict so a step that swallows its failure can still report it). What a turn does when retrieval fails was not changed: [Not verified](/not-verified.md). Source: task t-0230c692 (cluster k-888c31cf), `services/coach/tests/test_agent_doctrine_retrieval_loop.py`.
- **2026-12-05 The coach grounding judge writes a demotion question for each claim it marks not grounded, contradicted or interpretation (none for a grounded fact or grounded conceptual claim), in a plain-text `QUESTIONS:` block after its verdict JSON (one `<claim_id>: <question>` line each), not inside the JSON. A demoted claim uses that question when it is usable (one line, exactly one `?` at the end, at least 3 words, at most 200 characters, no claim tag, no angle-bracket markup, no source id like `M1`/`D3`/`S1`, none of the words claim, source(s), grounded, verdict) and its claim id is not repeated in the draft; otherwise, and for a claim with no verdict, the gate calls the rewriter as before, one `claude -p` per claim.** Why: each rewrite was one more sequential cold `claude -p` (about 6.5 s each, measured 2026-07-04), and the rewriter sees only the claim text, which the judge already has (investigation `docs/investigations/painforwisdom-253-coach-turn-latency.md`, option 1). The block sits outside the JSON so a question can never break the verdict parse: a parse error inside the gate returns the whole draft ungated (`integration.maybe_gate`), and a question in a JSON string fails on one unescaped quote. The verdict JSON is cut at the first `QUESTIONS:` line after the first `{` and parsed exactly as before; only when that parse fails does a second parse decode the first complete JSON object and ignore what follows (a question with a brace written without the marker). The question block is parsed leniently and never raises. The 200-character cap is new: the rewriter's output has no length check in code, only the prompt's "ONE short" question. `decide` and the fields it reads are unchanged. Not chosen: running the rewrites concurrently (more simultaneous CLI calls, each failure an ungated reply). Calibration before and after was not run by the worker (no `claude` CLI call is allowed from a cluster worker); see [Not verified](/not-verified.md). Changed after the client review of PR #204 (decided 2026-12-06): (1) a repeated claim id never takes a judge question, each such claim gets its own rewrite, because ids come from the coach model and a question keyed by id cannot be told apart between two claims sharing one (the first line would have served both); (2) the stricter usability rules above, because a question that names a source id, markup or the judging, or is too short to be a question ("?", "N/A?"), would reach the user, and the judge prompt now says the question is addressed to the user, in the language of the claim, never about sources, ids or the judging; (3) questions only for claims that may be demoted, because the gate is on in production and a judge call already hit its 60 s timeout, which sends the whole draft out ungated, so the reply is kept short; a grounded fact that `decide` still demotes (typed mode: grounded only by doctrine) goes to the rewriter fallback. `decide` is unchanged. The gate step line also carries `failopen=0|1`. Source: PR #195 and its follow-up PR.
- **2026-12-05 A flaky console browser test is fixed by waiting on the page state it depends on (a DOM state, a network answer, a rendered frame), never by a sleep, a retry or a longer timeout; when the page itself is at fault, the test still waits for the settled state and the console fault is written down as an open point, not fixed in the same PR.** Why: two tests failed at random in CI. The DT-N4 zoom test read the graph's fitted zoom at first paint, but the run cards fill in afterwards and the graph refits to its smaller box, so Fit later gave another zoom (2.121, not 2.242, CI run 47296079490); the graph tests now wait for the run cards' package and result answers and the frame after (`pipeline/ui/e2e/graph-settled.js`). The publish test saved while package reads started by Prepare were still in flight; one answered after the save, rebuilt the form from the older package and erased "Saved" (CI run 47571971136, reproduced by delaying that read); the test now edits only once those reads are answered. The console fault (Output view package reads have no ordering, so a stale answer replaces a newer form) is an open point. Source: PR #192 (CI runs 47296079490, 47571971136).
- **2026-12-05 A web_search turn Anthropic pauses (`stop_reason: "pause_turn"`) is continued, then failed: `call_llm` continues it at most `MAX_PAUSE_CONTINUATIONS` = 3 times, and a turn still paused after that is an `LLMPausedError` (an `IncompleteStreamError`, so it fails like a cut stream). Partial text is never returned as success.** Why: litellm 1.83 maps the unknown `pause_turn` to `finish_reason="stop"` (with an "Unmapped finish_reason" warning), so the research node took a reply paused mid-search, sometimes one opening sentence, as finished. Returning the partial text with a warning was ruled out: half a research reply is unusable. The real stop reason is read from the raw provider events: `call_llm` shadows `chunk_parser` on that one stream's `CustomStreamWrapper.completion_stream` (litellm's Anthropic `ModelResponseIterator`), which receives each SSE event dict before litellm maps it; the `message_delta` event carries `delta.stop_reason`. The continuation is Anthropic's documented one: the paused assistant content, rebuilt from the same raw events in Anthropic's shape (`text`, `server_tool_use` with its full input, `web_search_tool_result`), goes back as the assistant turn with the same tools. Bound 3: each request already runs up to ~10 server tool iterations, so 4 requests cover far more searching than research asks for (2-4 angles); and all of them share one `PIPELINE_LLM_DEADLINE_S` deadline per attempt, not one per request. Tokens, `cost_usd` and web_search requests of every continuation are summed. Billed requests are never dropped from the accounts: a failed attempt's `error` record in `usage.jsonl` carries the usage of the requests it completed, and when `call_llm` retries (a 429 on a continuation) the returned result includes the earlier attempts' completed requests, so the stage's tokens and cost cover the whole call while each `usage.jsonl` record keeps only its own attempt (summing the log does not double count). Whitespace-only text blocks are not sent back (litellm rstrips them to empty, a 400), and a `server_tool_use` input that is not whole JSON fails as `IncompleteStreamError`. The result field is `provider_stop_reason` (with `continuations` and `web_search_requests`), not `stop_reason`: existing tests pin `stop_reason` to litellm's mapped value (`stop`, `length`) and the exact key set of a faked stream, so the new keys appear only when the raw events were read. A web_search call whose raw events cannot be read (a litellm upgrade that moves the parser) fails closed with a RuntimeError. Calls without web_search and replies that end normally are one request, as before. Source: task t-328a28da.
- **2026-12-05 In the non-post guard a request for material after a ":" or ";" in its sentence is AMBIGUOUS (it flags only when the text is not a finished post) when no earlier clause of that sentence holds an apology word or a word about the writing or the asking (write, post, question, ask, escribir, entrada, pregunta, ...) and the request names no transcript, prompt or instructions; otherwise, and when it opens its own sentence, it is STRONG. A "write a post" refusal that flags only through its apology is AMBIGUOUS, except after a real apology when it points at the requester's input at the end of its clause ("about this", "from this", "based on what you've shared", "sobre esto"; not "this week"), which is STRONG.** Why: the final review of PR #172 found two false positive classes that stopped finished posts: "My physio, last week: could you give me more details about where it hurts?" and "Sorry, I can't write a cheerful post this week." (and Spanish twins). Of the two options for the quoted request (gate the rule behind the finished-post check, or stop reading quoted speech as a request) this gates it. The rule does not recognise quoting or reported speech; it keys on the colon or semicolon and on the words in the lead-in, so "Note: could you share more details?" before a full post passes, and "I was afraid of one question from my physio: could you ...?" still flags. Ignoring every request after a colon would have let the writer's own "Before I write this: could you share more details?" through, and gating every request would have let "Could you provide more details?" followed by 60 words pass. The first version (PR #182) treated any lead-in as quoted speech and every apology-only refusal as AMBIGUOUS; the client review found that six writer requests ("Quick question: ...", "Antes de escribir: ...") and six apology refusals pointing at the input ("I'm sorry, but I can't write a blog post about this.") then passed in finished form, and PR #186 narrowed both. Residual misses and false positive classes: [Not verified](/not-verified.md). Source: PR #182, PR #186.
- **2026-12-04 A non-post false positive is overridden per run from the CLI (`python -m pipeline.post_override --run-dir <rd> --reason "..."`), never by a global switch or env var; the override holds only for the exact accepted text.** Why: after the guard flagged a real post there was no way out, and a retry only reran the model. The command accepts the kept `rejected_output.md` only when the non-post guard alone rejected it, records who, when, why, the detector reason and text fingerprints in `painforwisdom-writer/non_post_override.json`, and the run continues through the existing Retry; the writer, `bv_wordpress`, the blog package build, `validate_fields` and `run_target` honour it only for matching fingerprints, so an edited text is checked again. No console work. Source: PR #175.
- **2026-12-04 Writer output that is not a post (a refusal, or a reply to the requester instead of the reader) fails writer validation and is refused at blog package build and at publish, so it never ends a run PASS and is never published.** Why: six prod runs ended done/PASS with the writer model's refusal sentence as the post, and one such post was public on the blog for about two hours on 2026-11-20. The writer prompt change in PR #164 made refusals unlikely, but nothing recognised one as a non-post. One pure detector, `pipeline/post_guard.py:non_post_reason`, is used in three places: `pipeline/nodes/writer.py:_check_post` (before the shape and length checks; the run ends `failed`, raw output kept), the `bv_wordpress` core finding `blog_post.md is a post` (a run resumed past the writer gets FAIL), and `pipeline/publish/package.py:non_post_errors` (no blog package built, `run_target` refuses blog and WordPress before the adapter). Conservative on purpose because a false positive blocks a real post: a refusal verb alone never flags (the author writes "I cannot run today"); it flags an assistant opener that names a text or the requester's material, or a reply that addresses the requester. Length is not a signal: real posts of 60 to 190 body words are valid, and a short reflection looks like a long refusal by word count. Source: PR #168, PR #169, PR #170.
- **2026-12-03 Blog publish and unpublish proceed only when the profile's `blog.mode` is `manual` or `auto` (`publishing_config.PUBLISH_MODES`, checked in `pipeline/publish/blog.py:_site_config`); `off`, a typo or a missing mode refuses before the deploy-key check, clone, push or any HTTP request.** Why: the sandbox profile overrides only `blog.mode` and inherits prod's `repo_url` and `url_template`, and `off` was honoured only where a package is built. So `python -m pipeline.publish --profile sandbox --target blog` on an existing package would have pushed to the prod site repo and probed the prod host whenever the sandbox env held `BLOG_DEPLOY_KEY`; without it `_deploy_key()` refused before cloning. Smoke and manual runs on sandbox must never reach prod. Source: PR #166.
- **2026-12-03 Every v1 pipeline LLM call streams (`pipeline/llm.py:call_llm`).** Why: since about
  16:45 local on 2026-12-03, Anthropic closes a non-streaming Messages request that has sent no response
  bytes after ~60 s ("Server disconnected without sending a response"); earlier the same calls ran up to
  101 s. kb_curator (one Opus call, 75-100 s) failed 12 of 12 attempts on run `2026-12-03_164608_ui`. A
  trivial ~75 s non-streaming request failed at 61 s, also with TCP keepalive every 15 s; the same
  request streamed succeeded; no status-page incident. `call_llm` sends `stream=True` with usage and
  rebuilds one response (`litellm.stream_chunk_builder`), so callers, cost (also web_search) and
  `usage.jsonl` see the same fields as before. Guards, each tested through the real litellm against a
  local fake server (`tests/test_llm_stream_real.py`):
  - A reply counts as finished only when the provider itself sent its stop reason (litellm's wrapper
    `received_finish_reason`): litellm 1.83 invents `finish_reason="stop"` when the body ends early, so
    the chunks alone cannot tell. Otherwise `IncompleteStreamError` (a `ConnectionError`, so the node
    RetryPolicy retries it); partial text is never returned. If a litellm upgrade drops that attribute,
    every call fails closed and the test shows it.
  - Errors after the first chunk are unwrapped from litellm's `MidStreamFallbackError` (a class
    `graph._is_transient` does not know). litellm 1.83 turns every mid-stream SSE `error` event into
    `InternalServerError` (500), whatever its type: a mid-stream `rate_limit_error` gets the node
    RetryPolicy's retries, not `call_llm`'s backoff, and a mid-stream `invalid_request_error` is
    retried as transient too. `IncompleteStreamError`/`LLMDeadlineError` never count as rate limits.
  - Wall-clock deadline per call, default 600 s (`PIPELINE_LLM_DEADLINE_S`, must be a positive finite
    number, else the default with a stderr warning; longest call seen ~101 s), because pings keep every
    read alive; per-read timeout 120 s. Past it: `LLMDeadlineError` (a `TimeoutError`, retried by the
    node RetryPolicy) and the HTTP client is closed (always, `try/finally`). Closing ends the reading
    thread only while bytes keep arriving; on a silent connection that daemon thread lives until the
    120 s read timeout.
  - A failed stream's `usage.jsonl` error event carries `stream_chunks` and `stream_chars` (how far it
    got); its tokens are not counted (litellm reports usage only at the end).
  - A cost that cannot be computed (API-key billing) is logged to stderr, not swallowed.

  Same PR: extract's budget 2000 -> 4000 tokens, because 5 of 14 prod reports used all 2000 and lost
  their trailing Themes/Frameworks fields; a cut report is logged (warn only). The v2 engine goes
  through the Claude Agent SDK, which streams already. Source: PR #165.
- **2026-12-03 The blog writer chooses a post shape from the material: story, reflection, lesson or
  technical note; length follows the material.** A ~100-word transcript gives a ~120-300-word post; the
  story keeps 400-600 words when the transcript holds a full scene. The writer names the shape on a
  `**Shape:**` line that `node_writer` removes before `blog_post.md` (result key `blog_post_shape`);
  code limits per shape (`SHAPE_LIMITS`: one 60-body-word floor, also stated in the prompt, and an upper
  bound per shape) replace 400-1000 words / 6-9 paragraphs / 200-word floor. The extractor reports "no
  story" as a `Shape Hint`, not as Weak. Why: owner's ask 2026-12-03 (queue item 113): since 2026-11-06
  the writer produced 0 posts out of 8 runs (7 refusals, 1 crash on "word count 112") on 100-215-word
  transcripts, because the only shape was a scene-based story. What stays, now one explicit hard rule:
  nothing he did not say (no event, place, time, person, quote, number, sensation, nor claim, opinion,
  motive, admission, conclusion or answer; open questions stay open); and declining unusable input (no
  claim/feeling/observation, under ~40 words or too thin for 60 honest words, not him in first person,
  noise). "No story" and "rated Weak" are not grounds to decline. Also: the writer may not mention or
  link earlier posts, because nothing resolves `[[link:]]`; a marker fails the writer output and blocks
  publishing (`pipeline/publish/package.py:marker_errors`). The blog package body is the post alone.
  Source: PR #164 and its review.
- **2026-12-02 PR #78 closed as superseded by #87.** Why: #87 holds the same commit rebased; every change,
  including the coach model/effort pin, is on main. Source: PR #78 closing comment.
- **2026-12-02 Owner's standing calls.** The lead may merge PRs that passed tests, CI and a reviewer pass.
  The blog will live at `blog.painforwisdom.com`, the apex stays the owner's master page (not switched yet:
  the site serves from the pages.dev host until the custom domain is attached). Comment-delete requests on
  the blog privacy page go to `privacy@painforwisdom.com`; the Telegram moderation copy of a comment is not
  deleted on request, and the privacy page says so. Source: owner, in the lead session 2026-12-02.
- **2026-12-02 The coach ship of v0.1.18 also put PR #161 (console engine choice) live with no
  `pipeline-v*` tag.** Why: both release lines move one live checkout, and a coach deploy restarts the
  console. The pipeline line's last tag is still `pipeline-v0.1.15`. Source: release v0.1.18, `git tag`,
  `OPERATIONS.md` §9.
- **2026-12-02 The coach agent API requires a Bearer token since coach v0.1.18.** `COACH_API_TOKEN` in the
  coach env file; the agent refuses to start without it; port 8800 is published only on 127.0.0.1 and the
  docker bridge address (`COACH_AGENT_BRIDGE_IP`, default 172.17.0.1); `/health` stays open. Why: the port
  was reachable from the LAN and tailnet without auth. The bind is defence in depth, the token is the
  protection. Deploy preflights (G4, token, bridge address) run before the live checkout moves.
  Source: PR #158, release v0.1.18.
- **2026-12-02 The console can launch a run on v2 (sessions), marked experimental; v1 (LangGraph) stays the
  default.** Engine choice in the Start popup beside Dry run; `POST /api/runs` takes `engine`
  (`langgraph` | `sessions`); v2 runs carry a `v2` badge. Why: owner's call 2026-12-02 (bl-04b935fd), on an A/B
  of 12 pairs: PASS v1 6/12 vs v2 8/12, wall time 126.6 s vs 126.1 s, prompt tokens 148k vs 101k, two pairs
  invalid; the engines were never formally decided between. Supersedes spec `2026-11-09-session-pipeline-v2.md`
  §1 "launching v2 from the console" out of scope. Left out on purpose: Retry and Restart for v2 runs (still
  blocked, the banner says v2 does not support them yet; Restart never relaunches through v2), and remembering
  the engine between launches (the popup starts on v1 each time). Source: this PR.
- **2026-12-02 The blog site has a real 404 page; unknown paths answer 404.** Why: the build had no
  top-level `404.html`, so Pages fell back to `index.html` and answered 200 with the home page.
  `scripts/check-links.mjs` in the site repo fails the build if `404.html` is missing. Pipeline:
  `_wait_gone` in `pipeline/publish/blog.py` already accepts 404/410; `_wait_live` can no longer be
  ended early by the home-page fallback. Still verify a post by page text. Source: site PR 11, bl-8b9778e9.

## 2026-11

- **2026-11-23 Unpublish a blog post from the console.** Why: a writer-refusal post (run
  `2026-11-19_170856_ui`) went live and had no way down (finding `no-unpublish`, io-8fc1eff4).
  Unpublish keeps Notion Status as is (Neo Q4932). Source: PR #156.
- **2026-11-20 Publish needs an explicit acknowledge when readiness warns** (writer declined, weak
  extraction). Why: the confirm path read no content signal. Source: PR #155, kn-3425dc1b, kn-be852727.
- **2026-11-20 Writer has a first-class `declined` outcome** (`WRITER_DECLINED:` first line).
  Why: a writer refusal was being parsed as a post and could be published. Source: PR #149, kn-25b3cbba, kn-c74d9a76.
- **2026-11-20 WordPress publishing retired in prod** (`wordpress.mode` `off`). Why: the blog moved
  to the own site. Source: PR #150, `config/publishing.json`.
- **2026-11-20 Blog target preflights, then verifies the page is live after push, by text not status.**
  Why: Pages answers 200 with the home page for any unknown path (superseded by 2026-12-02). Source: PR #151, kn-4eb798b5.
- **2026-11-20 Record the billing mode per run.** Source: PR #148.
- **2026-11-19 Blog goes live in prod, `blog.mode` `manual`** (owner publishes from the console).
  Source: PR #147, PR #153, kn-4eb798b5.
- **2026-11-19 Blog engage: one Cloudflare Worker + D1 for hearts and comments, Turnstile, Telegram
  moderation, Pages build-failure alert.** Why: no server of ours faces the internet.
  Source: spec `2026-11-19-blog-engage.md`, PR #152.
- **2026-11-18 Move the blog off WordPress.com to a static Astro site on Cloudflare Pages, published by
  `git push`.** Why: free plan blocks REST writes (no post since 2026-04-16); paying fixes publishing
  only, likes and comments stay behind a WordPress account; audience to lose is small.
  Source: spec `2026-11-18-own-blog-design.md` §1-2, decision order do-a6b948a0, PR #142.
- **2026-11-18 Refuse to re-release a commit already tagged `pipeline-v*`.** Source: PR #140.
- **2026-11-17 Daily brief sends one Telegram run verdict, not a ping per crashed brief.**
  Source: PR #137, kn-fe9a3b6d.
- **2026-11-09 Session pipeline v2 beside v1: transport swap only, orchestrator is plain code.**
  Why: same prompts and parsers so an A/B measures transport, not orchestration luck.
  Source: spec `2026-11-09-session-pipeline-v2.md` §1 (user via Neo Q3876), PR #127-#133.
- **2026-11-07 The run starts the playable preview copy of a phone video itself, without waiting.**
  Why: HEVC does not decode in Chrome. Source: spec `2026-11-07-preview-at-run-end-design.md`, PR #126.
- **2026-11-06 Dry run: whole pipeline at real cost, keeps nothing outside `processed/<id>/`.**
  Why: rerun one video to judge output without touching the vault. Source: spec
  `2026-11-06-pipeline-dry-run-design.md`, PR #125.
- **2026-11-05 Every branch of a run has a console action; Telegram is a second channel only.**
  Source: spec `2026-11-05-console-end-to-end.md`, PR #119.
- **2026-11-05 The pipeline gets its own release line `pipeline-vX.Y.Z`, no release branch, script
  named `shipit.sh` so the release gate matches it.** Source: PR #117, kn-68429a8a.
- **2026-11-04 Prod console runs as a systemd user service, installed by every ship.**
  Source: PR #109, kn-c0e5bf54.
- **2026-11-04 Publishing core: a target writes a package, the owner publishes it; WordPress first,
  YouTube next.** Source: spec `2026-11-03-console-operability.md` §6, PR #113, PR #114.
- **2026-11-03 Pipeline state (`.env`, vault) resolves via `PAINFORWISDOM_STATE_ROOT`.** Why: code runs
  from a tag-pinned folder. Source: PR #106, kn-48b287e3.

## 2026-10

- **2026-10-31 Pipeline code runs from a tag-pinned live folder.** Source: PR #89, kn-48b287e3.
- **2026-10-31 Coach releases port the Jarvis `shipit` method: `release/X.Y.Z` per version, main never
  bumped.** Source: PR #88, kn-e1b49f3a.
- **2026-10-31 Pipeline on Claude 5 models; coach stays on Sonnet 4.6 until grounding is re-calibrated.**
  Source: PR #86, kn-025b2cec, bl-89f83eb6. Superseded the same day for the coach agent (corrected
  2026-12-03): PR #87 pins it to `claude-sonnet-5`, effort `medium` (`services/coach/agent/service.py`
  `_agent_model`/`_agent_effort`, `COACH_AGENT_MODEL`/`COACH_AGENT_EFFORT` in
  `services/coach/docker-compose.yml`). Grounding judges (`services/coach/eval/grounding/`) and doctrine
  distillation (`services/coach/doctrine/distill.py`) stay on `claude-sonnet-4-6`.
- **2026-10-31 Split into Jarvis projects needs one clone per project** (a subdir cannot be a project).
  Source: PR #90, `docs/superpowers/plans/2026-10-31-project-split.md`, kn-74d74b26.
- **2026-10-31 Build a local pipeline console; processing unchanged except observability.**
  Source: spec `2026-10-31-pipeline-console-ui.md`, PR #91.
- **2026-10-31 Slim harness: pointer-only `CLAUDE.md`, stage prompts under `pipeline/agents/`, retire
  Claude auto-memory into the Jarvis KB.** Source: spec `2026-10-30-harness-housekeeping.md`, PR #83, PR #84.
- **2026-10-30 GitHub Actions CI runs all tests in parallel jobs.** Source: PR #79.

## 2026-03 to 2026-06

- **2026-06-14 Coach separates doctrine (distilled from the vault) from memory (only what the user
  said).** Why: the coach asserted a vault fact about the user. Source: spec
  `2026-06-14-doctrine-memory-separation-design.md`, PR #66.
- **2026-06-05 Coach replies pass a grounding gate, with a precision eval.** Source: spec
  `2026-06-05-grounding-gate-precision-eval-design.md`, PR #62.
- **2026-05-24 Coach stack: Agent SDK + LlamaIndex PropertyGraph + Mem0, Notion inbox for review.**
  Source: spec `2026-05-24-virtual-coach-design.md`, PR #44.
- **2026-05-09 LangGraph is the only pipeline orchestration path.** Source: PR #11, PR #12.
- **2026-03-17 Vault moved to a git submodule (separate repo).** Why: vault history apart from code.
  Source: PR #7, `README.md` Repositories.
