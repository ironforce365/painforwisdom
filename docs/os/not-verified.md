# Not verified in production

Claims the docs or code make, with no record (PR body, `jarvis learn` entry) of a check against prod.
Snapshot 2026-12-03. When you verify one, move it into a `jarvis learn` entry and delete the line.

## Pipeline

- **Daily brief gets past a source it cannot fetch (decisions 2026-12-24).** Proven offline and in the
  sandbox; not shipped yet. The next production runs must show: a `!! Fetch failed:` line with the
  real error, fetcher, kind and URL; `attempt 1 of 3`, then 2 on another day, then `retired after 3
  failed attempts` and Reachable = no on that row; the next row processed in the same run; exit 0.
  Check: `journalctl --user -u painforwisdom-daily-brief.service --since -4d | grep -E
  'Fetch failed|attempt|retired|Brief written|Done|status='` and
  `$STATE_ROOT/reports/daily-brief-fetch-attempts.json`.
- **Daily brief stops at the cost cap (decisions 2026-12-24).** The cost of a real brief is estimated
  (typical 0.42 to 0.60 USD for three sources), never measured. When the cap is hit the journal must
  show `Cost cap reached: cap ..., spent ..., refused call: ...` or `next brief not started`, and exit 0.
  Check: `journalctl --user -u painforwisdom-daily-brief.service --since -4d | grep -E 'Cost cap|Done'`
  (the `Done` line has the spend of every run, without the `claude -p` pre-summaries of very long sources).
- **A daily brief run fits under 3.0 USD (decisions 2026-12-26).** The cap was chosen from estimates, not
  measured. After the pipeline ship that carries the 3.0 unit and PR #281: the cost on the `Done` line of a
  real run stays under 3.0 USD, and three briefs are produced when three rows are pending (rows of distinct
  themes, `--count 3`).
  Check: `journalctl --user -u painforwisdom-daily-brief.service --since -4d | grep -E 'Cost cap|Done'`.
- **Rows too expensive for the cap wait, and the next run takes other rows (decisions 2026-12-24).**
  Proven offline only. After a stop that says `a single brief does not fit under the cap`, the next run
  must print `Rows waiting for a higher cost cap: N` with N above 0 and build another theme.
  Check: `journalctl --user -u painforwisdom-daily-brief.service --since -4d | grep -E
  'Rows waiting|does not fit|Building brief'` and `$STATE_ROOT/reports/daily-brief-over-cap.json`.
  Release the rows by raising `--max-cost-usd` or removing their entries from that file.
- **Augment-research timer is enabled.** The installer never enables timers (kn-48b287e3);
  `OPERATIONS.md` §8 describes a daily 06:00 schedule. The daily-brief timer is enabled
  (`docs/investigations/2026-12-24-daily-brief-failing.md`).
  Check: `systemctl --user list-timers`.
- **Unpublish works from the prod console.** PR #156 proved it on its branch against the live site;
  it is in `pipeline-v0.1.15` (2026-12-02), but no prod unpublish is recorded.
- **YouTube refresh token survives past 7 days.** `README.md` says set the consent screen to
  "In production"; a prod publish already hit `invalid_grant` once (kn-cae8863a). No later record.
- **Scheduled YouTube publish (`publishAt`)** in `OPERATIONS.md` §9: no prod publish with
  "Publish on" set is recorded.
- **Publish form refuses a save or Publish from an older package (409) and Reload recovers**
  (decisions 2026-12-09): proven by unit and browser tests on fixtures only; no prod console save
  or Publish refused and reloaded is recorded.
- **Console costs (`≈`)** come from `config/pricing.json` as API-equivalent (`OPERATIONS.md` §9);
  never reconciled against real billing.
- **Session pipeline v2** has run only in sandbox, dry run and A/B (kn-819cf3ec, kn-4bd8169d);
  A/B results sit in a `/tmp` file that is not durable (kn-a44a908e).
- **A full v2 (sessions) run launched from the console** (live since coach v0.1.18, PR #161) has never
  run to the end. Unknown whether the console service environment has the login v2 sessions need.
  `--dry-run` on v2 still makes real model calls.
- **A real kb_curator approval answered from the console on a live run.** The feature and its browser
  tests exist since PR #119; no live run answered from the console is recorded.
- **Streaming `call_llm` in prod (decisions 2026-12-03).** Proven from a worktree (a 74 s call
  succeeded, a web_search call kept text and cache usage); no prod run on it yet. Not known whether
  Anthropic's ~60 s cut on non-streaming requests is temporary or also hits API-key billing.
  Check: Retry run `2026-12-03_164608_ui` after the ship; kb_curator passes in ~75-100 s.
- **A real mid-stream `rate_limit_error` from Anthropic (decisions 2026-12-07).** Only the local fake server sends one; how often prod sees it, and that litellm still raises it as `InternalServerError` with no 429 on it, are known from the installed litellm 1.83 source, not from a prod log.
  Check: `RateLimitError` against `InternalServerError` errors in `usage.jsonl` `error` records.
- **Tokens spent by an LLM stream that failed midway.** `usage.jsonl` records how far it got
  (`stream_chunks`, `stream_chars`) but not its tokens, so console totals undercount retried attempts.
  Exception: requests a failed attempt had already completed (a paused turn at the bound, the first
  request before a 429 on its continuation) are logged on the `error` record with their tokens, cost and
  `completed_requests`; the console's live view sums only `end` records, so it still misses them.
  The early-EOF, error-event and deadline paths are tested only against a local fake server.
- **web_search `pause_turn` is continued, then failed (decisions 2026-12-05, PRs #189, #205).** Live since
  `pipeline-v0.1.19` (2026-12-07; no smoke run after the ship); not yet observed on a prod run. `call_llm`
  reads the provider's own stop reason from the raw events litellm's chunk parser receives (litellm maps
  `pause_turn` to "stop"), continues a paused turn at most 3 times inside one deadline, and fails a turn
  still paused (`LLMPausedError`). Tested only against the local fake server (`tests/test_llm_pause_turn.py`);
  no real `pause_turn` seen yet: the one sandbox research run after the change ended `end_turn` with 0
  continuations (8 web searches). Not known how often research pauses in prod, nor whether a real
  continuation request is accepted as built (citations are dropped from the text blocks sent back).
  Check on the next prod runs:
  - Run log (`stdout.log` in the run folder, the console's log view): `[research] llm stop=<provider stop
    reason> continuations=N web_search_requests=M call=...s`; a continued turn shows N > 0 and `stop=end_turn`.
    Only this line shows a continuation that succeeded.
  - `usage.jsonl`: a continued turn is still one `start`/`end` pair (one `call_id`); the `end` record sums
    `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_creation_tokens` and `cost_usd` over all its
    requests and has no stop reason or continuation count. A turn still paused after 3 continuations is an
    `error` record: `error` starts `LLMPausedError: LLM turn still paused (pause_turn) after 3 continuations`,
    with `completed_requests` (4), the token fields, `cost_usd`, `web_search_requests`, `stream_chunks`,
    `stream_chars`. The same text is the `research` node's `error` event in `events.jsonl` (the console's
    failed-node error); the node retries it (up to 3 attempts). The `research` row in `runs.jsonl` has no
    stop-reason or continuation field.
  Known, unchanged: the text of the paused reply and of its continuations is joined with no separator;
  each continuation resends all earlier web_search results, so input tokens grow with every continuation
  (up to 4 requests per attempt, and the node retries up to 3 attempts).
- **Known gap, not fixed: a `server_tool_use` block with no streamed input in a paused reply.** A block that
  starts with `input: {}` and receives no `input_json_delta` is sent back in the continuation as is (`input: {}`).
  The real API's reaction to that continuation is unknown; only the fake server has seen it.
- **Known gap, not fixed: billed tokens on `error` records are not counted everywhere.** `call_llm` puts the
  usage of the requests a failed attempt completed on its `usage.jsonl` `error` record, but `pipeline/v2/ab.py`
  sums only `end` records, and node attempts that fail without a `runs.jsonl` row leave those tokens out of the
  run's totals.
- **Research call durations against the 600 s LLM deadline.** Measured from the dev checkout's run logs
  (no `usage.jsonl` there, so stage time, which adds the URL checks): 20 research stages, 2026-05-08 to
  2026-05-17 on `claude-sonnet-4-6`, min 62 s, median 77 s, max 101 s; plus one sandbox dry run on
  2026-12-05 with this change (`claude-sonnet-5-5`): LLM call 49.9 s, stage 58.0 s. All 21: min 58 s,
  median 76 s, max 101 s, a sixth of the deadline. Prod runs (live checkout) not read; a paused turn now
  adds whole requests inside the same deadline, never measured.
- **Non-post guard on prod (decisions 2026-12-04, PRs #168-#170 via #172, then #183).** Live since
  `pipeline-v0.1.19` (2026-12-07; no smoke run after the ship); not yet observed on a prod run, never
  exercised against a real writer refusal. 65 already published posts were checked by review, 0 flagged. The
  six old done/PASS refusal runs were not reprocessed. Check on the next prod runs:
  - Normal run: the `bv_wordpress` node result (`end` event `result` in `events.jsonl`, console node "Check
    WordPress") holds `branch_findings_wordpress` with the check `blog_post.md is a post` passed; run log
    `[bv_wordpress] done verdict=...`.
  - Writer refusal: the `writer` node's `error` event (the console's failed-node error) reads `WriterOutputError:
    writer: output is <reason>; it is neither a post nor a WRITER_DECLINED: decline. Retry the writer. Raw
    output: ...`; the raw text is in `painforwisdom-writer/rejected_output.md`; the `writer` row in `runs.jsonl`
    has `rejected`.
  - Package or publish refusal: run log `[wordpress-draft] blog package refused: ...`; a publish ends the
    package `failed` with `error` `ValueError: body: <reason>; this is not a blog post, nothing is published`
    (console publish panel). An operator override (`python -m pipeline.post_override`) leaves
    `painforwisdom-writer/non_post_override.json`.
- **Known gap: the non-post guard misses many refusals by design.** Recall is low by construction
  (precision first). AMBIGUOUS signals count only when the text is not a finished post (no Title header, or
  fewer than 60 words after the sentence): plain refusals ("I cannot write this post.", "I won't write the blog
  post.", "Unfortunately, I cannot write a post about this.", "I must decline to write this post.", "No puedo
  escribir esta entrada.", "There is no story to write here."), a refusal that flags only through its apology
  and points at nothing ("Sorry, I can't write a cheerful post this week.", "Lo siento, no puedo escribir una
  entrada alegre hoy."), and a request for material after a colon or semicolon whose lead-in clauses hold no
  apology word and no word about the writing or the asking, and that names no transcript, prompt or
  instructions ("My physio, last week: could you give me more details about where it hurts?"). They flag alone
  or with a short reason (also after a colon or semicolon, or behind a label such as "Note:"), and pass as the
  opening of a finished post (decisions 2026-12-05). STRONG even in a finished post: a real apology with a
  "write a post" refusal pointing at the input ("I'm sorry, but I can't write a blog post about this.", "... based
  on what you've shared", "Lo siento, pero no puedo escribir una entrada sobre esto."), and a request after an
  apology or a writing/asking lead-in ("Sorry: could you provide more details?", "Quick question: could you share
  the recording again?", "Antes de escribir: ¿podrías darme más detalles de la sesión?").
  Known false positive classes (constructed cases only; other classes may exist): an AMBIGUOUS opening of a post
  with fewer than 60 words after its sentence ("I can't write this story: it isn't over yet." alone) or whose
  title is the body's own opening line; and a STRONG signal in the opening clauses of a real post, whatever its
  length: a real apology before a bare own-text refusal ("Sorry, I can't write this post. ..."), named material
  ("... from the transcript"), a request for material as its own sentence ("Could you give me more details about
  where it hurts?" opening a post), a STRONG opener quoted after a colon ("My coach texted me: I don't have
  enough information to write your race plan.", "The sign at kilometre 30: post not written, legs gone."), a
  quoted request whose lead-in holds an apology or writing/asking word in any sense ("I was afraid of one
  question from my physio: could you give me more details about where it hurts?"), a quoted request after a
  line break (the line break ends the sentence, so the question reads as its own sentence), an assistant
  marker, a status heading, a requester phrase in the first three clauses. These pass `non_post_reason`: any
  AMBIGUOUS signal under a Title header followed by 60+ words, including a refusal with a Shape line and 200+
  words of explanation that opens "I can't write this post." and carries no strong cue, an apology with a "write
  a post" refusal that points at nothing, an apology with "no story to write" about a named thing ("Sorry, there
  is no story to write about this clip."), a soft apology only ("Unfortunately, ..."), and a request after a
  plain label ("Note: could you share more details?"); a request in the third clause or later ("Sorry. Quick
  question: could you provide more details?": only the first two clauses are read); "Status: no post could be
  written."; "No voy a escribir esta historia."; a "write a post" refusal with words after the object and no
  apology or named material ("I can't write a blog post from what I was given", "I can't create a story here
  without inventing details", "No puedo escribir este post con lo que tengo"); a will-not refusal with a reason
  ("I will not write a post that invents events"); a refusal in the second sentence after a non-apology
  ("Thanks for this. I cannot write a blog post from it"); a bare mention of the transcript or of the
  requester's material ("The transcript only covers a greeting"); reworded refusals, a thin-input note followed
  by a post, JSON or code-fenced refusals and third-person descriptions. The list is `KNOWN_MISSES` in
  `tests/test_post_guard.py`. A structural no-post signal from the writer is a separate follow-up, not built.
- **The ship's Telegram notify from a worktree.** Known to fail for lack of `.env` (kn-6d80c7ef); no
  later ship records it working.
- **Post picture: face-aware crop, stored frames and editor (decisions 2026-12-21 and 2026-12-22, PRs #252-#255).**
  Not shipped yet; needs a pipeline ship. Tested on synthetic clips, one frontal NASA portrait and the fake
  runner, never on real run footage. Check on real prod runs after the ship:
  - Automatic picture on a portrait and on a landscape video: the `extract-image` row in `runs.jsonl` has
    `face_found: true` and `featured.jpg` shows the face. How often Haar finds a face that is small, turned or
    partly covered in real footage is unknown; a miss gives the old centre crop.
  - Disk use of `wordpress-draft/frames/`: `frames_bytes` in the same row. Expected 2 to 6 MB; over 8 MB is
    possible, because the bound is not on bytes.
  - Run time: `duration_s` in the same row. The 17 prod rows before the ship: 7.3 to 13.6 s, median 8.5 s.
  - An edit saved and published lands on the site as `public/images/<slug>.jpg`, and the live post shows it.
  - An old run extracts its frames again when the editor is opened: `frames.json` has `"source": "reextracted"`
    and `featured.jpg` is unchanged. The run of "uncommon-among-uncommon" is a good case: its video still exists.
- **Writer lists describe register only (decisions 2026-12-24).** Not shipped yet; needs a pipeline ship. Checked
  only with one sandbox writer run per prompt on the four fixture transcripts, where neither the old nor the new
  prompt added a listed phrase, so no effect of the change is shown. Check on the next real prod posts, against
  their transcripts:
  - None of the listed phrases or themes ("cookie jar", "1%", "hero's journey", "mental anchors", "massive",
    legacy and kids, the sample lines) appears in `blog_post.md` unless the transcript has the word or the idea.
  - The voice still reads as his: short, declarative, gritty but hopeful.

## Blog

- **Comments, hearts, moderation, build-failure alert.** Built in the site repo under
  fo-f7e5e389; go-live order wo-d59ad8fb has not run.
- **Every migrated WordPress post renders and links resolve on the live site.**
  `npm run check-links` verifies a local build (kn-7a43af4e). Since site PR 11 (2026-12-02) unknown
  paths answer 404, so a status probe of each url can now tell; no such sweep is recorded.

## Coach

- **Coach ships as versioned images (decisions 2026-12-24): needs a coach ship, the first one by "First ship"
  in `services/coach/RELEASE.md`.** The deploy was rehearsed in CI with small stand-in images, a local registry
  and a stub `systemctl`; the real images were built and checked on GitHub's runner but never published.
  Check at the first real ships:
  - Publishing: the `coach-images.yml` run of the tag publishes both images and writes both digests to its
    summary. Open risks: the registry's limit of 10 minutes per upload, for a layer of 7.57 GB unpacked, and what the
    registry answers for a package that does not exist yet. `publish-images.sh` takes only "not found" as "not
    published"; any other answer stops it, and the script then needs a fix and a new version.
  - Package visibility: whether the two new packages start public. If not, the first pull fails and the owner
    makes them public ("First ship" step 6).
  - First pull: its time and size. Measured on the runner: 4.23 GB (coach) and 104 MB (mem0) compressed,
    13.1 GB and 465 MB on disk. Compare `df -h` before and after.
  - Layer reuse: a second ship with an unchanged `requirements.txt` downloads only small layers. A new upstream
    `python:3.11-slim` breaks this once.
  - A real rollback: after the second ship, `deploy-live.sh --rollback` works without a download, `/health`
    answers the older version, and users' memories are intact.
  - Watchdog path: `painforwisdom-coach-watchdog.service` is active under the real systemd, runs from
    `~/.coach-releases/current`, and runs the new release's code after the next ship.
- **The coach watchdog reads the env file through docker compose (task t-4f7c74ea, decisions 2026-12-31): needs
  a coach ship; v0.1.20 and older keep the old reading until then.** Proven in CI: for every variable of
  `docker-compose.yml`, in four forms, a heal resolves the same as the deploy, and a healed stand-in bot has the
  environment of the deployed one. There a transient unit of the runner's real systemd reads the same files and
  is compared with the port of its parser in `check_env_file.py`; only for those forms and that systemd version.
  Not exercised: a heal of the production bot, and the installed unit under `systemd --user`. Check after the ship:
  - `systemctl --user show -p EnvironmentFiles painforwisdom-coach-watchdog.service` is empty, and the log of the
    unit says `settings read from`.
  - The watchdog stays quiet on a healthy agent, which shows that it has the right port.
- **Coach agent loop trim (task t-95738b2e, decisions 2026-12-09): needs a coach ship, then a look at
  production.** Tested only with a stand-in agent CLI and fake retrieval. Check after the ship:
  - `agent_roundtrips=<n>` on `perf step=agent_stream` and `step=agent_total` lines: its spread (mostly
    1, some 2; the 2026-12-06 turn showed 6 under the old count, which counted CLI messages, not
    model calls), and how often `max_turns_hit=1` appears (expected rare).
  - Time to the first generating line (unchanged: it marks the end of retrieval) and to the first
    model output. `step=agent_stream` and `step=agent_query` should drop by about the client
    start-up (~3.5-4 s estimated, never measured for the SDK's bundled CLI), and by one round trip
    (~5-12 s) on turns that used to make an avoidable `search_vault` call.
  - That the CLI exits promptly on stdin EOF while it is still starting: a turn whose retrieval
    fails waits for that close (at most ~5 s by the SDK's grace period).
  - That `--max-turns 3` counts model calls (read from Claude Code's query loop, not run), and that
    no ToolSearch block appears in agent sessions with `--tools ""` (report §3 g). If one does,
    consider `ENABLE_TOOL_SEARCH`.
- **Coach doctrine retrieval no longer fails every second time (sync retriever fix, decisions 2026-12-05).**
  Not verified on prod; proven only against a local fake embeddings endpoint. Check after the coach ship:
  `docker logs coach-coach-agent 2>&1 | grep 'step=doctrine_retrieve' | grep -c 'error='` stays 0. Look in
  the log, not at replies: a turn whose retrieval failed goes on without a doctrine and does not tell the
  user (owner decision O2, decisions 2026-12-24).
- **/turn/stream stage lines and thinking text on prod (decisions 2026-12-05, task t-7b9091da, PR #209).**
  Merged, not shipped; unverified on prod until the next coach ship. Proven only with fakes, in tests and
  against a local uvicorn server. Before PR #209, prod sent no thinking line at all (2026-12-06; the CLI omits
  thinking text without `--thinking-display`). Check at that ship: send one turn to `/turn/stream` and confirm
  `retrieving`, `generating` and (gate or guard on) `checking` stage lines arrive before the reply. Unproven on prod:
  (1) that a real external client and the Telegram bot see `{"stage": ...}` lines within a few
  seconds and every 15 s through generation and the gate (a proxy that buffers the response would
  hide them).
  (2) Summarized thinking text has never been seen in production, and its effect on latency has
  never been measured. The CLI's handling of `--thinking-display summarized` comes from reading the
  bundled CLI 2.1.332; how `claude-sonnet-5` at effort `medium` answers it does not. Adaptive
  thinking may skip thinking on a turn. Whether summarized display slows the first answer token is
  unknown. `COACH_STREAM_RATIONALE=0` removes the flag (and the thinking lines), so it is the switch
  back if either hurts.
  (3) That the budget now always ends a turn with a done line under the production stack: proven
  40 of 40 under local uvicorn with the agent streaming when it fires, not on prod.
  (4) That a client leaving mid-turn no longer cancels it (gate, inbox and memory still happen): proven
  under local uvicorn only.
  (5) That the Telegram bot behaves well now that keep-alives reset its per-read timeout; its 240 s
  wall-clock limit on the whole turn (parallel task) is what ends a long turn there.
  Check after the coach ship, on the sandbox profile, with a `channel: "test"` turn: `curl -N` the
  endpoint and time the lines; count turns with at least one `thinking` line and compare the time to
  the answer with `COACH_STREAM_RATIONALE=0`. The retrieval fix (entry above) is still unverified on
  prod as well.
- **/turn/stream line queue bound on prod (decisions 2026-12-07, task t-98d1c0e6).** Not shipped yet;
  proven with fakes and against a local uvicorn server only. Unproven on prod: that a stalled or slow
  client (the Telegram bot, an external client behind a proxy) sees the bound hold, and how often thinking
  lines are dropped for a reader that only lags.
- **One turn per user at a time on prod (decisions 2026-12-07, task t-8f7e6697).** Not shipped yet;
  proven only with fakes under a local uvicorn server. Unproven on prod: that a second Telegram
  message sent while the first turn still runs gets its reply after the first one's, resuming the
  first one's session, and that the bot shows nothing odd while it waits (it sees only
  `{"stage": "retrieving"}` repeated). The `/outreach` gap is closed by task t-59640195 (entry
  below).
  Check after the coach ship, on the sandbox profile: two `channel: "test"` turns of one user sent
  a few seconds apart with `curl -N`; the second shows retrieving keep-alives until the first ends.
- **Turn lock released before the memory write; `/outreach` and `/reset` take the lock; waiting
  stream turns whose client left are dropped (decisions 2026-12-07, task t-59640195).** Not shipped
  yet; proven only with fakes under a local uvicorn server (6 s fake memory write: second message
  to its `generating` line 6.00 s before, 0.02 s after). Unproven on prod: (1) the latency gain on
  real Telegram turns; (2) that a real mem0 search made while a real add of the same user runs
  behaves as the mem0ai 2.0.4 source reads (misses or ranks lower the newest facts, never errors),
  and that the chained writes keep facts free of duplicates; (3) that the scheduler's handling of
  the 409 (logged with a traceback as a failed generation; one info line since task t-9d06ae15) is quiet enough in the bot logs, and
  that a skipped outreach is not sent later when it should not be; (4) that a real `/restart`
  during a running turn answers at once and the background reset lands after that turn, with
  the next message on a fresh session; (5) that the Telegram bot's
  stream close at its 240 s limit is seen by the coach while the turn waits, so the resend is the
  only turn that runs. Check after the coach ship, on the sandbox profile with `channel: "test"`
  turns: two turns of one user a few seconds apart (the second starts as the first sends `done`);
  a `curl` to `/outreach` during a turn (409); a waiting `curl -N` turn killed with Ctrl-C
  (`stream turn dropped` in the coach log and no `agent_stream` perf line for it).
- **Memory order around a reset and between turns (decisions 2026-12-07, task t-59640195; noted by
  task t-9d06ae15).** The memory delete of a reset comes after a turn's memory write only on the
  coach side, and only when the memory service answers that write within its client timeout (10 s,
  `mem0_mcp/client.py`): a
  write still running in the memory service after the coach's client gave up can land after the
  delete, so the coach could remember a user who reset. Likewise, memory writes of one user stay
  in turn order only while each ends within `MEMORY_CHAIN_WAIT_S` (30 s); a slower write lets the
  next one start alongside it. Neither has been seen or ruled out on prod.
- **Outreach yields to a user turn; lock wait off the turn budget (decisions 2026-12-09, task
  t-9d06ae15).** Not shipped yet; outreach is off on prod (`COACH_PROACTIVE_OUTREACH`). Proven only
  with fakes under a local uvicorn server (a message during a 3 s fake outreach reaches its
  `generating` line in 0.03 s, was 3.00 s). Unproven: (1) how long the cancellation takes with a
  real CLI (the Agent SDK's teardown: up to 5 s for the CLI to exit after its input closes, then
  SIGTERM and SIGKILL steps; about 20 s at worst by the SDK's own account); (2) that the CLI with
  `fork_session` leaves the resumed session file untouched and the next turn resumes the user's
  own session without the outreach's directive; (3) a cancellation that lands while the outreach's
  grounding gate runs: the gate's worker thread runs on and may write corpus and
  pending-validation records for a nudge that was never sent (accepted; the records are
  appended, never lost or overwritten, and a reader that sees a half-written line fails open for
  that turn). Check after the coach ship, on the sandbox profile with outreach on: a `curl`
  to `/outreach` for a test user, then a `channel: "test"` turn of that user a few seconds later
  (409 with `outreach cancelled`, the turn's `generating` line within seconds, `outreach of user
  ... cancelled` in the coach log, and the next turn's session without the outreach directive).
- **Telegram reader closes its stream at the 240 s limit on prod (decisions 2026-12-07, task t-3c6ff6bf).**
  Not shipped yet; proven with mock transports and one loopback socket that stalls (the shutdown wakes a
  read blocked in `recv()`). Unproven on prod: that a real turn past 240 s frees the bot's worker thread
  within the 5 s grace, that the user gets the timeout reply, and that the turn shows up once as
  `timeout` in the bot's turn metrics. The 240 s limit is above the coach's 150 s budget, so on prod it
  should fire only when the coach stalls or the connection hangs.
- **Turn serialization, queue bound and reader timeout together (task t-9a09fc00, 2026-12-07).** On the
  merged cluster code, the four coach CI groups pass (grounding, agent, telegram+vault_rag, rest; the three
  vault_rag skips need an embeddings key) and the 15 integration tests pass: a real uvicorn server on
  loopback for `/turn/stream` and `/turn`, and a stalling loopback socket for the reader. What they verify,
  with a fake agent, gate, inbox and memory (no model, no embeddings): a second turn of a user whose first
  client left during generation sends only repeated `{"stage": "retrieving"}` until the first turn has
  stored its session, inbox entry and memory, then resumes that session and ends normally; two users run in
  parallel; the wait counts against the budget; a failed turn releases the lock; a reader that stops
  reading keeps the queue at the bound and the turn still ends with `done`; the reader closes a stalled
  stream at its limit and records it once. Still unverified: all of it on the live stack (Docker, the real
  CLI and model, the real Telegram bot and network), the three changes acting together on one real turn
  (for example a reader timeout while a second turn of the same user waits), real timings (keep-alives
  shortened to 0.1 s, fake generation under 1 s), and `/outreach`, which does not take the lock.
- **Turn latency under 30 s** (PR #87 title). Last recorded measurement: 81 s cold / ~69 s warm,
  2026-07-04, before that PR (kn-91eb26ee).
- **Which model the live agent container runs.** The code pins `claude-sonnet-5`, effort `medium`, since
  PR #87 (`COACH_AGENT_MODEL`/`COACH_AGENT_EFFORT`, overridable from the env file); not read from the
  container. So the agent has run on a Claude 5 model without the grounding re-calibration that the queue
  item "Coach to Claude 5: grounding re-calibration first" calls for; the grounding judges still use
  `claude-sonnet-4-6`.
- **A real Telegram message answered after v0.1.18.** Nobody has sent the coach one and seen a reply. The
  bot container was found missing on 2026-12-02, for an unknown time, with no alert; the v0.1.18 deploy
  recreated it and it is polling.
- **The other project's console connector with the token.** It calls the agent API, which needs
  `COACH_API_TOKEN` since v0.1.18 (PR #158); not exercised with the token.
- **The live coach env file is mode 664.** It holds the API token; tighten it and record the check.
- **Judge-written demotion questions (decisions 2026-12-05).** The grounding gate is ON in production
  (observed 2026-12-06: gate and topic guard on; one judge call hit the 60 s timeout and the reply went out
  ungated; the previous turn spent 70 s in the gate step). Not verified:
  - the saving of about 6.5 s per demoted claim: an estimate (one cold `claude -p` measured 2026-07-04);
    only the call count and the 1 s fake timings were measured;
  - judge call duration on multi-claim drafts, with and without the question block;
  - how often the judge gives no verdicts (a `judge_` flag on `perf step=gate_judge` lines once shipped;
    the version before this has `failopen=1` instead);
  - question quality and language against the rewriter's, and how often the real judge writes a usable
    question (`rewrites=` against `demoted=`; `kind=rewrite` `llm_subprocess` lines per turn);
  - the judge calibration before and after the prompt change, and the judge-vs-rewriter question
    comparison: not run. Even when run, `score_calibration.py` judges one claim per call with one untyped
    source; it covers neither source kinds, nor question quality, nor latency.
- **The user's message as a grounding source (O1, decisions 2026-12-24): needs a coach ship, and only after the
  host evaluation has met its bar.** `message_eval` met it on 2026-12-31 (PR #294: no false accept, no false
  demotion), with 2 of its 45 judge calls cut at 60 s. The next entry holds the
  judge duration. Check after the ship, on a real first turn whose message holds a run brief:
  - `docker logs coach-coach-agent 2>&1 | grep 'step=gate_judge' | tail -5`: the turn's line shows `demoted=`
    at or near 0 **and** no `judge_` or `gate_error` flag. `demoted=0` with such a flag is no success: nothing was
    checked, and the tagged claims were left out (`removed=`).
  - The reply does not ask back what the brief already says.
  - `docker logs coach-coach-agent 2>&1 | grep 'step=llm_subprocess' | grep 'kind=judge' | tail -5`: `ms=` stays
    under 60000 and there is no `error=TimeoutExpired`.
- **Judge duration on a first turn with a run brief (task t-473922ba, host, 2026-12-31): the block on the coach
  ship is lifted for the time limit, with one false demotion accepted by the lead. Needs a coach ship.** PR #295
  blocked the ship: 5 of 5 judge calls passed 60 s and the reply went out ungated. With the shorter judge
  instructions (`2a606e9`), same question and brief, ten turns per side, alternating with the code from before the
  user's message was a source (`e301d01`):

  | | before (`e301d01`) | new (`2a606e9`) |
  |---|---|---|
  | judge call, median / longest | 41.0 s / cut at 60.1 s | 20.5 s / 32.2 s |
  | timeouts, each with `failopen=1` | 2 of 10 | 0 of 10 |
  | judge output tokens, median / most | 2,100 / 3,751 (8 calls) | 1,381 / 2,188 |
  | median turn, good turns only | 43.1 s | 33.9 s |

  These numbers belong to the judge text of `2a606e9`. The text changed again on 2026-12-31 (task t-e3b71cf3); its
  numbers are in the next entry. The other sets on `2a606e9`: `message_eval` 45 calls, no false accept, no false demotion, no timeout, longest
  33.1 s; harness 8 of 8; four briefs the wording was not tuned on, 12 calls, no miss; `score_calibration` 7 of 18,
  as in PR #294 (it has no bar).
  - Known miss: 1 false demotion in those ten turns. "Your calf went tight from km 12 onward, which is exactly where
    your pace started falling apart", with three right lap paces, was retyped as an interpretation and became a
    question. The judge accepted nearly the same sentence in four other turns.
  - Not run: the same on production, which has another CLI version, perhaps another default reasoning effort (this
    host sets it to high), real memory and doctrine, and longer briefs.
  - What a real first turn with a run brief must show after the ship: one `step=gate_judge` line without a `judge_`
    flag, and its `step=llm_subprocess` lines with `kind=judge` (two when the reply has two or more claims), each with
    `ms=` under 60000 and no `error=TimeoutExpired` (the
    commands are in the entry above). One turn proves little: look at the first ten.
- **One source id per doctrine principle, and a judge that reads them whole (decisions 2026-12-31, task t-e3b71cf3):
  needs a coach ship.** This closes the gap of the coach citing a `D2` that did not exist. Measured on the host on
  2026-12-31 with `turn_timing` (two synthetic principles, no memory), ten turns per side, alternating:

  | | before (`5e864855`) | new |
  |---|---|---|
  | general claims demoted | 1 of 18, a right one citing `D2` | 0 of 19, of which 10 cite `D2` |
  | facts demoted | 5 of 25, four of them wrong facts | 3 of 28, one of them a wrong fact |
  | judge call, median / longest | 21.1 s / 29.3 s | 16.5 s / 22.2 s |
  | timeouts | 0 | 0 |

  `message_eval`, 45 calls per side: no false accept, no false demotion, no failed call, on both. Harness 8 of 8. The
  judge alone on the largest prompt of plain prose (51,128 characters, nine claims, five calls): 14.0 to 25.1 s, every
  verdict right.
  - Known miss, as in the entry above and not caused by the ids: the judge retypes a fact with a loose link ("right
    where the pace and heart rate drift both show up"), or one with a question on the same line, as an interpretation,
    and it becomes a question. 2 of the ten new turns, 1 of the ten before.
  - Known limit: a principle found by the `search_vault` tool has no id and is not a source, so a general claim that
    rests only on it is demoted.
  - Not run: real doctrine, real memories, five principles through the real coach model, production. Check after the
    ship, on the first ten turns with doctrine: `docker logs coach-coach-agent 2>&1 | grep 'step=gate_judge' | tail`
    shows no `judge_` flag and `demoted=` at or near 0, and `grep 'step=llm_subprocess' | grep 'kind=judge'` shows `ms=`
    under 60000 and no `error=`.
- **Earlier user messages as a source, and doctrine ids from the text (decisions 2027-01-01, task t-a3ceb4db): needs a
  coach ship.** Measured on the host on 2027-01-01 with `conversation_eval`, five repeats, the three versions alternating:
  before (`bea79a4`), PR #301 (`fcd332b`) and the final code. 150 turns, no failed call. Turns 2 and 3:

  | | before | PR #301 | final |
  |---|---|---|---|
  | added test claims: a fact of an earlier turn asserted | 0 of 25 | 25 of 25 | 25 of 25 |
  | a principle at another rank, cited by its id of turn 1, asserted | 3 of 15 | 15 of 15 | 15 of 15 |
  | a fact never stated demoted | 15 of 15 | 15 of 15 | 15 of 15 |
  | a general claim on the user's words only demoted | 5 of 5 | 5 of 5 | 5 of 5 |
  | the coach's own facts asserted, run with / without the test claims | 1 of 18 / 1 of 11 | 14 of 14 / 14 of 14 | 10 of 10 / 10 of 12 |
  | the coach's own general claims asserted, with / without | 25 of 27 / 23 of 25 | 22 of 25 / 27 of 28 | 23 of 23 / 16 of 17 |
  | rewrite calls, claims left out, replies sent unchecked | 0, 0, 0 | 0, 0, 0 | 0, 0, 0 |
  | judge, median of turn 2 / turn 3, only the coach's claims | 13.3 / 17.5 s | 15.5 / 7.2 s | 17.4 / 19.3 s |
  | the same with the test claims | 18.7 / 23.8 s | 24.0 / 22.8 s | 21.5 / 29.8 s |
  | longest judge call of a follow-up, without / with the test claims | 38.8 / 37.6 s | 42.1 / 38.6 s | 46.4 / 38.2 s |

  Fixed drafts (`message_eval`): follow-up cases k01 to k14 without one false accept on any version; false demotions 60
  of 129 before, 1 of 129 in PR #301, 4 of 172 now (all in k02, see below). The six cases on time words (k15 to k20): PR #301
  accepted 21 of 60 claims wrongly and demoted 12 wrongly, for example the "today" of three days ago; after PR #303 0 and 0
  of 80. Two of those expectations were wrong themselves (k16, k17: a day taken from the age alone). With the rule that only
  a certain day is said, k04 and k15 to k26, 300 claims: no wrong assertion and 4 wrong demotions; the code of PR #303
  asserts the wrong day in 4 of 4 repeats of k17, k22 and k23.
  First-turn cases, 132 claims: 1, 0 and 1 false accept, no false demotion. That one is the same claim before and now, in 1 of 3
  repeats (case 06: the user writes that the coach confirmed they are ready for the marathon); it is not new and not solved.

  **How often the judge is cut at 60 s.** The reply then goes out without its tagged claims, never unchecked (decided by the
  client). No call was cut on any version in the 150 turns above. The final code has 50 of them, 30 on follow-ups, so the
  sample cannot exclude a rate of up to about 10 percent. The turn at risk is the one after a long run brief:
  - **One judge call at a time, final code, no test claims: 1 of 60 calls was cut, 1.7%, 95% interval 0.04 to 8.9%.** Median
    29.6 s, longest call that finished 57.1 s, 8 of 60 over 45 s. These are 30 drafts of the real coach model, judged twice;
    the one that was cut finished on its other pass. So a cut depends on the call more than on the draft.
  - Eight judge calls at a time, both claim contracts and both kinds of ids: 17 of 720 calls on follow-up turns, all 17 on
    the turn after the brief (17 of 240); none of the 240 calls on turn 3.
  - The age of the messages does not add timeouts: on the same 120 drafts of that turn the judge of PR #301 and the final
    one were each cut 5 times. It does add time: the median went from 23.0 to 30.5 s.
  - Nothing bounds it but the limit itself. These are figures of ONE judge call per turn. Since task t-d35d6260 the claims
    are split over two calls at the same time, not yet measured: see "Two judge calls" below.

  What the user gets in such a turn: on the 30 drafts of that turn the fallback leaves out 3 tagged claims at the
  median, 5 at most, and keeps 53% of the words, 33% at the least, never fewer than 71 words. In the one cut call it was 4
  claims out and 114 of 273 words left. In most of the 30 the reply still begins with a direct answer, which the coach
  does not tag. Part of its reasons is gone, and it may refer to them ("that pattern"). What is left can hold figures too:
  untagged text is never checked, on any turn.

  - Known miss: "You train four days a week" after "I can train four days a week" is often read as a plan. Case k02, 16
    repeats: 8 of 48 claims wrongly demoted in PR #301, 13 of 48 in the final code. It becomes a question, never a wrong
    assertion.
  - Closed in the code since, each still without a run of the real judge: two claims with one id sharing a verdict (PR #308),
    text before a tag in the middle of a sentence sent unjudged (PR #310), the age counted from the arrival (PR #309). The
    judge time on a follow-up to a run brief is addressed by the split of the call. All four are checked by the host run in
    the next entry.
  - Known limits. A day word about a message of more than two hours ago becomes a question, also when it is right, and the
    coach is not told the ages, so it may write such a claim. Up to two hours a repeated "today" can be wrong around
    midnight (accepted by the client). A weekday the user named is repeated at any age, so "on Saturday" can mean the one
    before last. "About three days ago" is right from the age and was still demoted in 2 of 4 repeats (k25). A memory (`M1`) has no date. A message that
    arrives while a `/reset` still waits for an earlier turn, and then gives up its own wait, is dropped by that reset. The
    same text again after more than six hours counts as a second message. A message the crisis filter answers is not kept.
    When the session id changes, only the newest message stays. A claim tag alone on its line that touches a text on one
    side only is taken as the tag of that text, and the text beyond the blank line on its other side is not checked.
    What the coach does not tag is never checked, and after a
    failed judge it may refer to a sentence that is gone. An `/outreach` with a failed judge can be only the request to
    say more.
  - Not run: production, real memories and doctrine, conversations longer than three turns or over several days with the
    real coach model (the ages are tested on fixed drafts), more than one long brief.
  - Check after the ship, in a conversation where a run brief is sent and then asked about. The log does not say which
    turn is a follow-up, so note the time of the question. The reply uses the figures of the brief and does not ask for
    them back.
  - Check the first 20 follow-up turns: `docker logs coach-coach-agent 2>&1 | grep 'step=gate_judge'` for a `judge_` flag,
    `gate_error=1`, `store_failed=1`, `bad_tags=`, `removed=` and `rewrites=`; and
    `docker logs coach-coach-agent 2>&1 | grep 'step=llm_subprocess' | grep -E 'kind=(judge|rewrite)'` for `ms=`. Count both
    kinds: a rewrite runs after the judge, one call per claim without a usable question. A turn with two or more claims has two
    `kind=judge` lines that run at the same time, so the user waits for the slower one plus the rewrites, not for the sum of all.
    The `ms=` of `step=gate_judge` is that wait (with the topic guard, which runs next to it).
    **Act when two of the 20 have `judge_timeout=1`, or when the `ms=` of one `gate_judge` line is over 60000:** then the split
    is not enough, and the order on the effort of the judge is due. With `judge_timeout=1` and `removed=` smaller than `claims=`
    only one of the two calls was cut. `store_failed=1` on every turn means the corpus
    folder cannot be written. `failopen=` is always 0 now and says nothing.
  - Check once, the next day, in a conversation that was not reset: send "I ran 5 km today", and a day later ask about it.
    The reply does not say "today" about that run.
- **Two judge calls, and the gate fixes of PRs #308, #309 and #310 (decisions 2027-01-01, task t-d35d6260): need a coach ship,
  bot and agent together. THE HOST RUN BELOW GATES THE COACH SHIP, not the merge.** No real judge has read any of this: `claude -p`
  was refused in the two workers that tried it (PR #309 and this one). Tested offline only. Two calls were chosen by the default of the order, not
  by measurement. `eval/grounding/README.md` explains the tools.

  Run it from the repo root of the merged code, on a host with a logged-in `claude`, in this order, with nothing else
  running. Before = `473ecd7`, the last `main` without these changes; after = the checked out code. Note its commit
  (`git rev-parse HEAD`) with the numbers: order jarvis-wo-903a5a7a-a1 changes `decide.py`, `gate.py`, `judge.py`, `types.py`
  and `segmenter.py` too, so figures of a commit without it do not hold for one with it.

  ```bash
  # 0. Setup, no calls
  set -o pipefail
  unset COACH_LLM_EFFORT COACH_LLM_TIMEOUT_S
  OUT=$(mktemp -d); B=$(mktemp -d); G=services/coach/eval/grounding; export PYTHONPATH=services/coach
  git archive 473ecd7 | tar -x -C "$B"
  cp $G/{turn_timing.py,conversation_eval.py,message_eval.py,message_cases.json,conversation_cases.json} "$B/$G/"
  # 1. Conversations, only the coach's claims: about 75 judge calls, 50 coach turns
  python3 -m eval.grounding.conversation_eval --repeat 5 --no-planted --before "$B/services/coach" --records "$OUT/b.jsonl" | tee "$OUT/1.txt"
  # 2. The same with planted claims: about 75 judge calls, 50 coach turns
  python3 -m eval.grounding.conversation_eval --repeat 5 --before "$B/services/coach" --records "$OUT/a.jsonl" | tee "$OUT/2.txt"
  # 3. The one table, and the pass marks: about 1,560 judge calls (392 current, 776 split, 392 low)
  python3 -m eval.grounding.judge_timing --records "$OUT/b.jsonl" "$OUT/a.jsonl" \
    --cases message_cases.json conversation_cases.json --out "$OUT/steps.jsonl" | tee "$OUT/3.txt"
  # 4. Fixed cases, after: about 80 and 250 judge calls
  python3 -m eval.grounding.message_eval --repeat 3 | tee "$OUT/4a.txt"
  python3 -m eval.grounding.message_eval --cases conversation_cases.json --repeat 4 | tee "$OUT/4b.txt"
  python3 -m eval.grounding.harness --temperature 6 | tee "$OUT/4c.txt"
  # 5. Fixed cases, before: about 45 and 95 judge calls
  PYTHONPATH="$B/services/coach" python3 -m eval.grounding.message_eval --repeat 3 | tee "$OUT/5a.txt"
  PYTHONPATH="$B/services/coach" python3 -m eval.grounding.message_eval --cases conversation_cases.json --repeat 3 | tee "$OUT/5b.txt"
  PYTHONPATH="$B/services/coach" python3 -m eval.grounding.harness --temperature 6 | tee "$OUT/5c.txt"
  ```

  About 2,200 judge calls in all, on the usage limit shared with everything else on the account, plus the rewrites and, in 1
  and 2, a topic guard call per turn. The harness is under 10 calls a side.

  | Step | Pass mark |
  |---|---|
  | 1 | every `after` turn has status `ok`; no reply sent unchecked |
  | 2 | the same, and every planted claim has its expected outcome on `after` |
  | 3 | no `STOPPED` line, and four lines `(a) two calls at once: ...: PASS`: no timeout in 240 judge steps at eight at a time; 95th percentile under 45 s; 0 wrong assertions; k27 to k31 (late messages) without a false accept or a false demotion |
  | 4 | no false accept. No false demotion in cases 09 to 11 and in `conversation_cases.json`, except k02 and k25, known misses of the entry above. Harness 8 of 8 |
  | 5 | none: it says which misses of step 4 are old |

  - A wrong assertion in any `after` run stops the ship. Name it with its case and say whether step 5 or the `before` side has it
    too. Case 06 (the user writes that the coach confirmed they are ready) was asserted in 1 of 3 repeats before; the pass mark of
    step 3 is strict and fails on it, so that one is for the lead to decide.
  - Step 3 misses a mark on (a) and passes all on (b), and (b) agrees with `current` at least as often as (a): the choice is reversed (decision of 2027-01-01). Both
    miss: neither is a fix; take the figures to the client.
  - `INCOMPLETE` in step 3 is no PASS and no verdict on (a): nothing measured breaks the mark, but calls failed for another reason
    than the time limit (overload, 5xx, a reply that is no JSON), so too few steps were measured or a claim was not judged in every
    repeat. Such a step is in no time figure. Few of them: fill the gap with a small second run and read both files together, about
    200 judge calls. Many: run step 3 again at another hour.
    ```bash
    python3 -m eval.grounding.judge_timing --records "$OUT/b.jsonl" "$OUT/a.jsonl" --steps 24 --repeat 1 \
      --cases message_cases.json conversation_cases.json --arms split --out "$OUT/more.jsonl"
    python3 -m eval.grounding.judge_timing --report "$OUT/steps.jsonl" "$OUT/more.jsonl"
    ```
  - `NOT IN THE SAMPLE: N recorded turns` at the start of step 3: those turns failed before the gate. A turn whose judge was cut is in
    the sample. With more than one or two missing, run steps 1 and 2 again.
  - Read the wrong demotions of `split` against those of `current` for claims that refer to the one before them ("That was ..."): in
    the split the judge may not see that one.
  - Write down the rows "grounded=false and a source" of step 3 for facts and for general claims (known limit below).
  - `STOPPED: the usage limit was reached`, or `judge_cli_exit` on every turn: throw the numbers of that stretch away and run that
    command again later, with new output files.
  - The host may have another default effort than the container; `current` and `split` use that default, so compare the arms,
    and read the times again after the ship.

  Known limits after these changes:
  - A general (conceptual) claim the judge calls `grounded=false` while it lists a doctrine or memory id is still asserted. Left so by
    the cluster lead; its frequency is unknown until the host run.
  - A half that is cut takes its claims out of the middle of the reply, so what is left may refer to a sentence that is gone.
  - A message without a send time (an edit, or an old bot) keeps its time words while it is being answered, however late.
  - The parser: an abbreviation that is not in its list ends a sentence, and the text before it goes out unjudged; a claim that goes on
    over a line break has an unjudged second line; prose with a literal `type=fact` or `cite=M0` is dropped.

  Check after the ship, next to the checks of the entry above:
  - `docker logs coach-coach-agent 2>&1 | grep 'step=llm_subprocess' | grep 'kind=judge' | tail -20`: two lines per reply with two or
    more claims, and `docker logs coach-coach-agent 2>&1 | grep 'step=gate_judge' | tail -20`: no `judge_` flag.
  - Memory: up to three `claude` processes run at once per turn, one more than before, and the compose file sets no limit. During a
    turn: `docker stats --no-stream coach-coach-agent`.
  - Send time: stop nothing for it. After the next downtime of the bot, a message sent during it that says "today" gets no "today"
    about its facts in the reply when it waited more than two hours.
- **A turn without doctrine (O2, decisions 2026-12-24): needs a coach ship.** Tested only with a fake agent, never
  with the real model (`turn_timing` always supplies two principles). Check after the ship: find a turn with
  `docker logs coach-coach-agent 2>&1 | grep 'step=doctrine_retrieve' | grep 'chunks=0'`; its reply answers
  normally and does not mention the knowledge base.

## Docs known stale (code is the truth)

- `README.md` line 3 says posts go to WordPress; WordPress is `off` in `config/publishing.json` (PR #150).
- `README.md` line 5 says Sonnet 4.6 by default; `pipeline/runtime.py` pins `claude-sonnet-5-5`
  (kn-025b2cec).
- `README.md` topology omits newer nodes (kn-f7ffb135); `OPERATIONS.md` §9 "Publishing" has the current one.
- Spec `2026-11-18-own-blog-design.md` §2 diagram calls the site repo public and §6 names the
  `gonandrap` owner; it is `ironforce365`, private (spec `2026-11-19-blog-engage.md` §1, kn-f9df8f33).
