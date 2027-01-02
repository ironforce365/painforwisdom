# Virtual coach (Stack C)

Telegram-fronted endurance coach over Gonzalo's Obsidian vault. See spec at
`docs/superpowers/specs/2026-05-24-virtual-coach-design.md` and plan at
`docs/superpowers/plans/2026-05-25-virtual-coach-stack-c.md`.

## Architecture

```
Telegram → telegram-bot (allowlist + Whisper) → HTTP → coach-agent → ClaudeSDKClient
                                                          │
                                                          ├─ MCP: vault_rag (LlamaIndex PropertyGraph)
                                                          ├─ MCP: user_memory (per-user scratchpad)
                                                          └─ MCP: mem0 (long-term facts)
                                                          │
                                                          └─ post-turn → /vault/_inbox/<user>/<ts>.md
                                                                          └─ sidecar → Notion review queue
```

## Setup

1. `cp .env.template .env.coach` and fill secrets, including `COACH_API_TOKEN` (`openssl rand -hex 32`, see API authentication below).
2. `claude setup-token` on your laptop → copy `CLAUDE_CODE_OAUTH_TOKEN` into `.env.coach`.
3. **Do NOT** set `ANTHROPIC_API_KEY` in `.env.coach` — it silently shadows OAuth.
4. Copy `access.json` to a place outside the repository, add the allowed Telegram numeric user IDs there,
   and set `COACH_ACCESS_HOST_PATH=<its absolute path>` in `.env.coach` (it is not in the template).
   `VAULT_HOST_PATH` and `COACH_CORPUS_HOST_PATH` must be absolute paths too.

### Run a local build

Production never builds: it runs published images (`RELEASE.md`). `docker-compose.build.yml` adds the
builds for local work. From `services/coach`:

```bash
export COACH_IMAGE=coach:dev COACH_MEM0_IMAGE=coach-mem0:dev
dc() { docker compose -p coach-dev --env-file .env.coach \
         -f docker-compose.yml -f docker-compose.build.yml "$@"; }
dc build
dc up -d --no-build
dc exec coach-agent python -m vault_rag.rebuild_cron   # first-time vault index build
```

Then send a Telegram message to verify.

- Keep `-p coach-dev`. The project name decides the volume names, and `coach` is production's.
- Compose refuses to start without the two image names; they name what is built.
- Beside a running coach on the same machine, also set `COACH_AGENT_PORT` and `COACH_MONITOR_PORT` to
  free ports, and use another bot's token: Telegram gives a bot's updates to one poller only.

### Which version runs

```bash
curl -fsS http://127.0.0.1:8800/health   # {"status":"ok","version":"X.Y.Z"}
readlink ~/.coach-releases/current       # the deployed release, on the production host
```

A local build answers `0.0.0`; the agent outside an image answers `dev`.

### Onboarding new users

You no longer need to edit `access.json` by hand. New users:

1. Add `TELEGRAM_COACH_ALERT_CHAT_ID=<your-numeric-chat-id>` to `.env.coach`. To find it: DM `@userinfobot` on Telegram.
2. Run the bot.
3. When someone new DMs the bot, you (admin) get a Telegram message with their info and Approve/Deny buttons. Tapping Approve writes them into `access.json` atomically — the bot picks it up immediately, no restart needed.

## API authentication

`coach-agent` (port 8800) drives the owner's Claude subscription, so every route
except `GET /health` and `GET /health/deep` (liveness only, polled by the host
watchdog and `deploy-live.sh`) requires one shared secret (`agent/auth.py`):

```
Authorization: Bearer $COACH_API_TOKEN
```

- Missing/wrong token: `401` with `WWW-Authenticate: Bearer`. Constant-time compare.
- No `COACH_API_TOKEN` in the environment: the agent **refuses to start**, so a
  lost token can never silently re-open the API. `COACH_API_ALLOW_OPEN=1` runs it
  open (logged as a warning): local development only.
- Callers: the Telegram bot, `coach-eval` and `synthetic` read `COACH_API_TOKEN`
  from `.env.coach` via compose (`telegram_bot/coach_client.py` sends it). The
  follow-along "Coach" connector (navigation project) sends the same token from
  its Console -> Connectors -> Coach -> Token field.
- Manual call: `curl -H "Authorization: Bearer $COACH_API_TOKEN" -H 'content-type: application/json' -d '{"user_id":"me","text":"hi","channel":"test"}' http://127.0.0.1:8800/turn`

Network: the port is published on `127.0.0.1` (host callers) and on the docker0
gateway `172.17.0.1` (`COACH_AGENT_BRIDGE_IP`), which is where
`host.docker.internal:host-gateway` points for containers of other compose
projects (the follow-along backend). It is no longer published on the LAN or
tailnet addresses. A `127.0.0.1`-only publish would cut the follow-along
container off (checked with throwaway containers, docker 29.3). If the host ever
has no docker0 bridge at that address, set `COACH_AGENT_BRIDGE_IP` in
`.env.coach`, or the agent container will fail to bind.

## What a reply is checked against

With `COACH_GROUNDING_GATE` on, each claim of a reply is checked against the sources of its turn before it
is sent (`agent/service.py:_slugs_to_sources`; details in `eval/grounding/README.md`):

| Source | What it is | Can ground |
|---|---|---|
| `M0` | The message being answered, a run brief or a voice transcript included. Not on `/outreach`. | Facts about the user that the user stated |
| `M11`, `M12`, ... | What the user wrote earlier in this conversation, oldest first. Not on `/outreach`. | Facts about the user that the user stated |
| `M1` | Memories from the user's earlier messages | Facts about the user |
| `D` and five digits | Doctrine retrieved for the turn, one source per principle (up to `COACH_DOCTRINE_TOPK`, default 5) | General principles, never facts about the user |

The ids of the doctrine are the ones the coach reads in its `<doctrine>` block; both come from
`agent/retrieval.py:doctrine_sources`. An id is made from the text of the principle, so a principle keeps
it on every turn, whatever its rank. A claim citing an id that was not offered on this turn is not
asserted, also when an earlier turn offered it.

The coach cites `M0` for anything the user wrote in the conversation: it is not told the ids `M11` and up,
and a fact counts whichever of the user's messages states it.

Earlier messages (owner decision 2027-01-01) are kept only with the gate on, and only in the memory of the
process (`agent/service.py:_user_messages`), each with the time it was sent and the time it was received, until a `/reset` or a
restart, which drop the session too. A message is kept as its turn starts, so a turn that fails keeps it as
well: a correction sent in it counts. Their order is that of the send times; a message without one
stands before all that arrived after it. The same text sent again within six hours takes the place of
the first one, so a retry fills no room. A turn that reports another session id than the one it resumed drops the older
messages. A session the CLI no longer finds is not dropped: every turn fails until a `/reset` or a
restart. Per user at most 21 messages of at most 6,000 bytes each (126,000 bytes). Never kept: coach
replies, the outreach directive, the composed prompt, a message the crisis filter answered.

The judge is told how long ago each earlier message was sent, and the words in it that are bound to a time
count from then: "I ran 18 km today" of three days ago does not ground "you ran 18 km today" now, but it
does ground "you ran 18 km". The time zone of the user is not known, so an age leaves two days possible and a
"today" or "yesterday" of the coach about an earlier message becomes a question, or the coach leaves the word
out. Exceptions: up to two hours after the message a day word may be repeated as the user wrote it, which can
be wrong around midnight (accepted by the client), and "yesterday" holds for a message of exactly 24 hours ago.

**When the user sent it.** Telegram keeps what is sent while the bot is down and delivers it afterwards, so
the bot passes the send time of each message (`sent_at` in the turn body, Telegram's `date`) and ages count
from there to the moment of the answer. A message that is itself more than two hours old when it is answered
follows the same rule for its time words, also on a first turn. `sent_at` is optional and never fails a turn:

| `sent_at` | What the service does |
|---|---|
| up to 2 minutes ahead of its own clock | counts as now: Telegram's clock may run ahead |
| up to 48 hours old | used as it is. Telegram keeps an undelivered message 24 hours; the rest is for one that waits in the bot behind a backlog |
| missing, without a zone, not ISO 8601, further ahead or older | no send time; a value that was there is logged as ignored |

Without a send time the arrival gives the age, and the message is ordered by its arrival against the
arrival of the others, never against a send time. No day word of it is ever repeated to the user later,
not within two hours either. The facts in it stay usable. While such a message is
itself being answered its words stand, however late it came: a known limit. The bot sends no time for an
edited message, because its words can be of the first text or of the last change.

Bot and agent ship together. A new bot with an old agent changes nothing, since the old agent ignores the field. A new
agent with an old bot gets no send times: no day word of an earlier message is repeated, everything else
works.

A claim that is not grounded becomes one question, written by the judge in the same call. When that
question is not usable, a second model call writes it; when that one fails, the claim is left out and the
rest of the reply stays checked. The judge works in two calls at the same time, each with half of the claims.
When one of them times out or fails, its claims are left out; when both do, every tagged claim is, and
the user gets the rest. No failure sends a tagged claim unchecked. What the coach does not tag is never
checked, on any turn. The `gate_judge` line of `coach.perf` says what failed (`eval/grounding/README.md`,
"When something in the gate fails").

A turn without doctrine, because none was found or the retrieval failed, is a normal turn: the coach
continues the conversation, does not mention it and does not retry.

## Turn protocol: `POST /turn/stream`

Same body as `POST /turn`: `{"user_id", "text", "language_code"?, "channel"?, "sent_at"?}` (`channel: "test"`
writes no inbox entry and no memory; `sent_at` is when the user sent the message, ISO 8601 with a zone, see
"When the user sent it" above). The reply is NDJSON (`application/x-ndjson`), one JSON
object per line (`agent/service.py:turn_stream`). The line types:

| Line | Meaning |
|---|---|
| `{"stage": "retrieving"}` | Retrieval (doctrine, memory) starts. First line of every non-crisis turn, sent before any retrieval work and before waiting for the same user's previous turn (see "One turn per user at a time" below). |
| `{"stage": "generating"}` | Retrieval is done and the model starts. |
| `{"stage": "checking"}` | Generation has ended and the grounding gate or the topic guard will run. Sent only when one of them is on (`COACH_GROUNDING_GATE`, `COACH_TOPIC_GUARD`). It goes out when generation ends, before the turn waits for validation detection (up to 60 s) and before the gate starts. |
| `{"stage": "<same name>"}` again | Keep-alive: while generating or checking runs, or while the turn waits for the same user's previous turn (then it is `retrieving`), and no other line was sent for 15 s (`STAGE_KEEPALIVE_S`). |
| `{"thinking": "<text>"}` | Zero or more, live, while the model reasons (unless `COACH_STREAM_RATIONALE=0`). Summarized reasoning, not gated: never show or store it as the answer. A turn may have none at all (the model decides whether to think). |
| `{"delta": "<text>"}` | Answer text. With gate or guard on: one delta, after the gate. With both off: token by token as generated. Also the canned reply of a crisis or a failure, and the debug footer. |
| `{"done": true, "crisis": <bool>}` | End of the turn. After a caught failure it also has `"error"`: `"api_unreachable"` (the CLI's API error text came back as the reply), `"budget_exceeded"` (the 150 s budget fired, or the turn waited for its user's previous turn longer than its 150 s wait bound), `"agent_failed"` (the agent raised, e.g. its CLI did not start, or composing the prompt failed) or `"max_turns"` (the model reached its round-trip bound before writing any answer text; see "What bounds a turn"). |

Rules for clients:

- There is no separate error line: `error` is a field of the `done` line.
- The Telegram bot shows the canned reply of a failed turn like any answer, but records the turn in
  its metrics (`telegram_bot/metrics.py`) by the `error` value, not as `ok`: `budget_exceeded` as
  `timeout`, `api_unreachable`, `agent_failed` or any other value as `down`
  (`coach_client.done_error_outcome`).
- Stage lines only report progress. They carry no text and are never answer text. They come in
  the order retrieving, generating, checking, each repeated only as a keep-alive.
- No keep-alive is sent while retrieving (except while the turn waits for the same user's previous
  turn), after generation when gate and guard are off, or after the gate.
- Ignore keys you do not know: new line types may be added.
- A stream that ends without a `done` line is a failed turn. That still happens when:
  - something outside generation raises and nothing catches it, for example writing the inbox
    entry fails (the gate leaves claims out, the guard and validation detection fail open; none counts);
  - the coach process stops mid-turn (deploy, restart, crash);
  - the connection breaks between the coach and the client.
- A client that disconnects once its turn has started (holds its user's lock, see below) stops only
  the sending. The turn runs to its end anyway: gate, guard, session store, inbox entry, memory
  write. A client that disconnects while its turn still waits for the same user's previous turn
  drops that turn: it never starts, leaves the queue and writes nothing (no agent run, no inbox
  entry, no memory write). Resend the message if you still want an answer.
- A client that reads slowly or stops reading does not slow the turn: the lines it has not read yet
  are queued, up to 256 lines and 64 KiB (`STREAM_QUEUE_MAX_LINES`, `STREAM_QUEUE_MAX_BYTES`).
  Past that bound the oldest queued `thinking` lines are dropped first, and with gate and guard
  off a new answer delta is merged into the one queued before it. Stage lines, answer deltas and
  `done` are never dropped (answer text is never cut, so it alone may take the queue past
  64 KiB). So a slow reader may get fewer thinking lines, or fewer and larger answer deltas;
  joining the deltas always gives the same answer. Line types and order do not change.
- One turn per user at a time, on `/turn/stream` and `/turn` alike (`agent/service.py:_user_turns`).
  A turn whose user already has a turn running (also one whose client has left) waits until that
  turn has stored its session and written its inbox entry, or has failed; then it resumes that
  session. It does not wait for that turn's memory write: the write (about 6 s) runs on without
  the lock, so no hold is left after the inbox entry. A memory read made while the previous
  write runs can only miss that newest exchange, which the resumed session already holds; it
  cannot fail the turn. Memory writes of one user still land in turn order. Turns of one user run
  in arrival order; turns of different users never wait on each other. On `/turn/stream` the
  waiting turn has sent `{"stage": "retrieving"}` and repeats it as a keep-alive while it waits;
  no other line type is involved. The wait does not draw on the turn's budget
  (`COACH_STREAM_BUDGET_S`): the budget starts once the turn holds the lock, so a turn that
  waited and then generated within its budget ends normally. The wait has a bound of its own, as
  long as the budget (150 s); if it runs out, the turn ends as case 5 with error
  `budget_exceeded`, having done nothing (`/turn` answers the canned connection-trouble reply).
  A crisis reply never waits.
- `/turn` (not streaming) keeps its behaviour when its client leaves, waiting or not: the turn
  still waits for the lock, runs to its end and writes session, inbox entry and memory; the
  reply is lost.
- `POST /outreach` takes the same lock and always yields to its user:
  - While a turn of that user runs or waits, the outreach is skipped, not queued: HTTP 409 with
    `{"detail": "a turn of this user is running; outreach skipped"}`, and no agent run.
  - Otherwise it holds the lock while it runs. A `/turn` or `/turn/stream` of that user that
    arrives meanwhile cancels it and does not wait for its generation; the turn waits only until
    the cancellation has landed (the agent client's teardown, see "What bounds a turn"). The
    cancelled outreach answers HTTP 409 with `{"detail": "a turn of this user arrived; outreach
    cancelled"}`. A `/reset` of that user cancels it the same way (`"this user was reset;
    outreach cancelled"`).
  - A cancelled outreach leaves nothing behind: the outreach runs on a fork of the user's agent
    session (`fork_session`), so the session the user's turns resume is never written by it,
    and the user's stored session is put back as it was before the outreach. A finished
    outreach stores the fork as the user's session, but the user's grounding thread (the key
    of pending validations and corpus records) stays the one from before the fork
    (`agent/service.py:_grounding_thread`), so items opened by earlier turns are still found. An outreach never
    writes an inbox entry or memory. Not covered: a cancellation that lands while the grounding
    gate runs cannot stop the gate's worker thread, which may still write its corpus and
    pending-validation records for the nudge that was never sent.
  - The Telegram scheduler (`telegram_bot/bot.py:scan_and_outreach`) reads any 409 as
    `OutreachSkipped`: one info log line, nothing sent, no attempt recorded, and it decides again
    on a later tick (a user who just messaged is no longer due then). It also drops a nudge
    whose user was reset by `/restart` while it was generated: the bot clears the user's
    outreach state before it calls `/reset`.
- `POST /reset` answers at once and never makes its caller wait for a turn: the bot awaits it
  inline and handles updates one at a time, so a wait would stall every user. With no turn,
  outreach or memory write of that user in flight it drops the session and deletes the memory
  under the lock and answers `{"status": "reset", "user_id": ...}` (unchanged). Otherwise it
  answers `{"status": "reset", "user_id": ..., "pending": true}` and resets in the background
  (a running outreach of the user is cancelled first, so the reset lands as soon as it has let
  go of the lock):
  it has already joined the lock queue, so it runs after the running turn (and turns queued
  before it) and its memory write, and before any message sent after the reply. A reset never
  lands mid-turn. The background wait is bounded by `RESET_WAIT_S` (180 s); past it the reset
  goes ahead without the lock (logged as a warning).

The line sequence per case:

A turn dropped because its client left while waiting sends nothing more; it is not one of the
cases below.

1. Crisis (the pre-filter matched):
   1. `{"delta": "<canned crisis reply>"}`
   2. `{"done": true, "crisis": true}`
2. Gate or guard on (production):
   1. `{"stage": "retrieving"}`
   2. `{"stage": "generating"}`
   3. zero or more `{"thinking": ...}` and `{"stage": "generating"}` keep-alives, interleaved
   4. `{"stage": "checking"}`
   5. zero or more `{"stage": "checking"}` keep-alives
   6. `{"delta": "<the answer after the gate and guard>"}`, exactly one
   7. with `COACH_DEBUG` on: `{"delta": "\n\n— kb sources: ..."}`
   8. `{"done": true, "crisis": false}`
3. Gate and guard both off:
   1. `{"stage": "retrieving"}`
   2. `{"stage": "generating"}`
   3. `{"thinking": ...}`, `{"delta": ...}` (the answer, token by token) and `{"stage": "generating"}`
      keep-alives, interleaved
   4. with `COACH_DEBUG` on: the debug footer delta
   5. `{"done": true, "crisis": false}`
4. Caught failure during generation (`api_unreachable`, `budget_exceeded`, `agent_failed`,
   `max_turns`):
   1. `{"stage": "retrieving"}`
   2. `{"stage": "generating"}`
   3. whatever was sent before the failure: thinking, generating keep-alives and, with gate and
      guard off, answer deltas
   4. `{"delta": "<canned connection-trouble reply>"}`
   5. `{"done": true, "crisis": false, "error": "<cause>"}`

   No checking line, no debug footer, no inbox entry and no memory write. With gate and guard
   off, the answer deltas already sent come before the canned delta.
5. Caught failure before generating (no generating line was sent):
   1. `{"stage": "retrieving"}`, then zero or more `{"stage": "retrieving"}` keep-alives while the
      turn waits for the same user's previous turn
   2. `{"delta": "<canned connection-trouble reply>"}`, exactly one
   3. `{"done": true, "crisis": false, "error": "<cause>"}`

   The cause is `budget_exceeded` when the wait for the lock or the budget runs out (the budget
   during retrieval), and
   `agent_failed` when composing the prompt (retrieval included) raises. No inbox entry and no
   memory write.

What bounds a turn:

- `COACH_STREAM_BUDGET_S` (150 s) covers retrieval and generation, counted from when the turn
  holds its user's lock. When it fires, the turn ends as case 4 (or case 5 while retrieving).
- The wait for the same user's previous turn has its own bound, as long as the budget (150 s);
  past it the turn ends as case 5. So one turn takes at most about 150 s waiting, 150 s
  generating, then the checking stage. Through the Telegram bot a turn normally finds no
  previous turn running, as the bot handles updates one at a time and waits for each reply; the
  wait matters when the bot gave up on the previous turn at its 240 s limit and that turn still
  runs, and for callers other than the bot.
- A running outreach of the same user is cancelled rather than waited for: the turn waits until
  the cancellation lands, which is the Agent SDK's client teardown (up to 5 s for the CLI to exit
  after its input closes, then SIGTERM and SIGKILL steps of 5 s each, plus a few seconds if a
  vault tool call is running; the SDK states about 20 s at worst). With fakes it is about
  0.03 s; the time with a real CLI is not measured yet.
- `COACH_AGENT_MAX_TURNS` (3) bounds the model round trips of one turn (the agent CLI's
  `--max-turns`). A turn that reaches it with answer text ends as a normal turn (case 2 or 3) with
  that text as its answer, gated as usual. One that reaches it with no answer text ends as case 4
  with error `max_turns`.
- `COACH_LLM_TIMEOUT_S` (60 s) covers each single LLM call of validation detection, the gate and
  the guard. A call that times out fails open, except in the gate, which leaves the claims of that call out.
  The two calls of the judge run at the same time. It is not a limit on the checking stage as a whole.
- The Telegram bot's stream reader has a 240 s wall-clock limit on the whole turn, independent of
  keep-alives. Keep-alives reset a per-read timeout, so a client cannot rely on one to end a
  stuck turn. At the limit the bot closes the connection itself (it does not wait for the next
  line), answers the user with its timeout reply and records the turn once as `timeout` in its
  turn metrics. On the coach side that is a client leaving: the turn still runs to its end.

How the agent runs a turn (`agent/service.py:_stream_agent`, `_chat_with_agent`), with no change
to the lines above:

- The agent client (CLI process, session resume, MCP connect) starts when the turn takes its
  user's lock, while retrieval runs, not after it. The generating line still goes out when
  retrieval ends; answer output can follow sooner. A turn dropped while it waits for the lock
  never starts a client. The client is closed before the turn releases the lock, whatever ends
  the turn (failure, budget, a client that left).
- The CLI gets no built-in tools (`--tools ""`). The model's only tool is `search_vault`, for
  excerpts beyond those retrieval already put in the message.
- Timing lines: `perf step=agent_stream` (`/turn/stream`) and `perf step=agent_total` and
  `step=turn_total` (`/turn`) carry `agent_roundtrips=<n>`, the model round trips of the turn
  (distinct model message ids), and `max_turns_hit=1` when the bound stopped it.

Example (gate and guard on, the model sent no thinking text; from a test run with fakes and the
keep-alive shortened to 1 s):

```
 0.02s  {"stage": "retrieving"}
 0.53s  {"stage": "generating"}
 1.54s  {"stage": "generating"}
 2.55s  {"stage": "generating"}
 3.04s  {"stage": "checking"}
 4.04s  {"stage": "checking"}
 5.05s  {"stage": "checking"}
 5.54s  {"delta": "Keep the easy days easy."}
 5.54s  {"done": true, "crisis": false}
```

## Cron sidecars

See `crontab.example`. Its lines need a deployed release on the host. Add them with `crontab -e` (loading
the file with `crontab crontab.example` replaces the whole crontab), or wire them via systemd timers.

## Quota notes

- From 2026-06-15 the Agent SDK draws a separate monthly credit bucket on the Max plan.
- `quota_monitor.py` reads `total_cost_usd` from agent JSONL and alerts Telegram at 80%.
- Authoritative billing is at https://console.anthropic.com — the SDK number is a client-side estimate.

## Single-user OAuth ToS

The OAuth subscription token is authorized for one principal (Gonzalo). Pilot users send messages
that the coach processes ON BEHALF OF Gonzalo — they are addressees, not principals.
