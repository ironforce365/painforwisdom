# Grounding Gate (Stream 0)

Per-claim grounding for the coach: **assertions about you must cite an entailing
source or be demoted to a question; interpretations are throttled by a
temperature knob.** Catches confabulations like the PoC's "you were punishing
yourself" before they reach you.

Spec: `docs/superpowers/specs/2026-06-05-grounding-gate-precision-eval-design.md`
Plan: `docs/superpowers/plans/2026-06-05-grounding-gate-precision-eval.md`

## Pieces

| Module | Role |
|--------|------|
| `llm.py` | Subscription LLM seam — `claude -p --output-format json` (no API key). |
| `types.py` | `ClaimType`, `Claim`, `Source`, `Verdict`, `Decision`, `GateResult`. |
| `config.py` | `temperature` + `absorption` knobs (env, 1–10, default 5). |
| `segmenter.py` | Parse a `[[claim ...]]`-tagged draft → claims + passthrough. |
| `judge.py` | Re-derive each claim's type + check grounding (two batched LLM calls at the same time, half of the claims each). |
| `decide.py` | **Pure** routing: hard floor (facts) + temperature band (interpretations). |
| `rewriter.py` | Demote a blocked assertion → an open question. |
| `corpus.py` | Regression corpus (jsonl + md): catches, corrections, validations. |
| `gate.py` | Orchestrates segment → judge → decide → rewrite → log → reassemble; opens pending validations. |
| `harness.py` | Offline precision harness over `cases/*.json`. |
| `message_eval.py` | Evaluation of the user's messages as sources: the one being answered (`message_cases.json`) and the earlier ones (`conversation_cases.json`). |
| `conversation_eval.py` | Conversations of two and three turns, each in one resumed session, through the real agent, judge and topic guard. |
| `judge_timing.py` | Time and accuracy of the judge step alone: one call, two calls, one call at low effort, on the same drafts. |
| `turn_timing.py` | Timing of one first turn with a run brief through the real agent, judge and topic guard. |
| `integration.py` | `maybe_gate(...)` + `detect_validation_signals(...)` adapters for the coach send-path (flag-gated). |
| `cases/` | Synthetic self-labeling fixtures (planted allow/deny lists). |
| `validations.py` | Pending-validation store (Stream 2): the coach's open questions/reads per thread. |
| `validation_detector.py` | Semantic match of a user reply against open validations → confirmed / corrected / unaddressed. |
| `validation_harness.py` | Detector calibration over `validation_cases/cases.json` — live 12/12, see `VALIDATION_DETECTOR_CALIBRATION.md`. |

## The claim contract

The coach emits each claim tagged (adopted in Stream 2):

```
[[claim id=c1 type=fact cite=S1]] You missed Thursday and Friday.
[[claim id=c2 type=interpretation conf=7]] This reads like self-punishment.
```

`type` ∈ {fact, interpretation, conceptual}; `cite` required for fact/conceptual;
`conf` 1–10 required for interpretation. Untagged lines pass through.

Each tag starts its own line. When the coach breaks that rule, `segmenter.py` follows one
principle: nothing that may be part of a claim goes out unjudged. In doubt more is judged,
or the text is left out and counted in `bad_tags`.

| The draft has | What happens |
|---|---|
| a tag in the middle of a sentence | the whole sentence of that line is the claim, in its order |
| a complete sentence before the tag, on its line | it stays untagged |
| no certain end before the tag: an abbreviation ("approx.", "Dr.", "aprox."), a decimal point, "...", an open quote or bracket, a small letter next | the text before the tag is judged with the claim |
| a list marker, a number or a bold lead ("**Recovery:**") before the tag | it is the beginning of the claim |
| two tags of one type in one sentence | one claim, with the sources of both and the lower confidence (none when one tag has none) |
| two tags of different types in one sentence, or one that cannot be read | the sentence is left out: one label would judge a part of it by the wrong rule |
| two sentences on one line, each with its tag | a claim each |

The end of a sentence before a tag is certain only at ".", "!" or "?" with a space and a
capital (or "¿", "¡") next. The list of abbreviations cannot be complete, so a word that
looks like one ends no sentence there: no vowel ("km."), or short with a capital in the
middle of a sentence. The sentence is looked for on the line of the tag only. Untagged text
is sent after the judged claims, wherever it stood in the draft.

A piece of a tag is never sent. What counts as one is what only a tag has: an attribute
with a value of the protocol (`type=fact`, `cite=M0`), an attribute right behind the word
`claim`, or `id=`, `type=`, `cite=` or `conf=` closed by `]]`. Below a tag with no closing
brackets, also a line that goes on with the inside of a tag or has its `]]`. All else is
prose: `type=easy`, `pace=5:30`, a web address, a stray `]]`. The same holds for the text
of a claim. Parsing takes time in proportion to the length of the draft, malformed or not.

The ids come from the coach model and can repeat. The gate matches verdicts by id, so when
two ids of a draft are equal, ignoring case, each later claim gets a new one (`c1-2`,
`c1-3`, never an id the draft already has) before the judge sees it. The records carry
that id, and a draft without equal ids is judged by the same prompt as before. If the
judge gives one id several verdicts, the strictest holds: the claim is asserted only if
all of them allow it.

**Stream 2 (built, flag-gated):** with `COACH_GROUNDING_GATE=1` the coach's
system prompt appends `coach_prompt_claims.md` (the tagging contract — `cite=S1`
= the supplied vault context), retrieval plumbs real chunk text into the judge's
S1 source, the gate opens a pending validation for every demoted question and
stated read, and each INCOMING turn is matched against the thread's open items
(`detect_validation_signals`): confirmations log a `validation` signal,
corrections a `correction` signal (kept in the user's own words), both close the
item. Flag OFF → all of it is a no-op and the prompt is byte-identical to
before. Detector calibration: 12/12 live
(`VALIDATION_DETECTOR_CALIBRATION.md`). Design:
`docs/superpowers/specs/2026-06-10-stream2-validation-loop-design.md`.

## Stream 3 (built, flag-gated): doctrine vs. memory

The gate originally treated "grounded in the vault" as sufficient warrant for any
fact — so it would *bless* the coach pulling a biographical fact from the vault
and asserting it about whoever it's talking to (the "four months of recovery"
leak). Stream 3 splits the coach's knowledge into two sources with different
warrants, and makes the gate enforce the split:

- **Doctrine (`D` and five digits, kind `doctrine`, tier 2):** distilled, de-personalised
  principles (`doctrine/` package — `distill.py` + `build_corpus.py`), retrieved
  into a `<doctrine>` block. Grounds **conceptual/principle** claims only. Each
  retrieved principle is its own source. The id in front of it in the block is the
  id the gate lists: both come from `agent/retrieval.py:doctrine_sources`. It is
  made from the text, not the rank: earlier doctrine blocks stay in the coach's
  session, and an id read there must not name another principle now.
- **Memory (`M1`, kind `memory`, tier 1):** conversation-only per-user facts
  (mem0, `agent/memory.py`), retrieved into `<about_this_user>`. Grounds a **fact
  about the user**.
- **Current message (`M0`, kind `user_message`, tier 1; owner decision
  2026-12-24):** the raw text of the message being answered (`Turn.text`), a run
  brief or voice transcript included, on `/turn` and `/turn/stream`. Grounds a
  **fact about the user** that the user stated, never a conceptual claim.
  `/outreach` has none: its directive is service text and quotes the coach.
- **Earlier messages (`M11`, `M12`, ..., kind `earlier_user_message`, tier 1;
  owner decision 2027-01-01):** the raw text of what the user sent earlier in the
  session the coach resumes, oldest first, each with its age. Same rule as `M0`. One
  sent after `M0`, whose turn gave up while `M0` waited or which was delivered first, is
  marked as newer. Not
  on `/outreach`. The service keeps them in memory (`agent/service.py:_user_messages`).

`decide()` runs in *typed mode* whenever a source of one of these kinds is
present: a FACT must be called grounded by the judge and be entailed by a memory or by
the user's own words, that is `M0` or an earlier message (else demote). Both, because
the judge can answer `grounded=false` and still list the message, as for "You ran 18 km
today" from a message of three days ago. A CONCEPTUAL claim must be entailed by a source
that is present and is not the user's own words; its `grounded` is not read. A claim the
coach labelled conceptual and the judge calls a fact must pass both rules: in the
evaluation the judge did that with a general thing the user had said, and it would have
been asserted.
Untyped sources keep legacy behaviour. The claim contract
(`coach_prompt_claims.md`) cites `M0` for facts from anything the user wrote in
this conversation, `M1` for facts from memory, and for a principle the id shown in
the `<doctrine>` block of this turn. It does not name `M11` and up: the coach
would have to count messages, and the count shifts every turn.

A turn without doctrine is a normal turn (owner decision 2026-12-24): it goes on
without a doctrine source, does not tell the user and does not retry.

**Deploy prerequisite:** build the doctrine corpus + index BEFORE enabling, else
`<doctrine>` is empty on every turn and no general principle can be asserted:
```
# 1. distill raw vault -> clean principle corpus (subscription LLM)
COACH_VAULT_PATH=/vault COACH_DOCTRINE_CORPUS_DIR=/data/doctrine_corpus \
  python -m doctrine.build_corpus
# 2. index the clean corpus (OpenAI embeddings)
python -c "from pathlib import Path; from vault_rag.builder import build_index; \
  build_index(Path('/data/doctrine_corpus'), Path('/data/doctrine_index'))"
# 3. set COACH_DOCTRINE_INDEX_DIR=/data/doctrine_index, then enable the gate
```
Design: `docs/superpowers/specs/2026-06-14-doctrine-memory-separation-design.md`.

## What the judge reads

One line per source: `[id] (tier,kind)` and the text as a JSON string, whatever its kind.
Line breaks are escaped, so no text can add a source or a claim line.

| Source | Budget in the prompt | When it is longer |
|---|---|---|
| `M0`, the message | 12,000 characters. Next to earlier messages, or when it is itself old, also 48,100 bytes once escaped, which cuts only text made of control characters further | first 8,000 and last 4,000, with `[... N characters omitted ...]` between |
| each earlier message | 6,000 bytes once escaped; 23,000 for all of them together, spent newest first; at most 20 messages | two thirds head, one third tail, the same marker between |
| each principle, `M1`, `S1` | 6,000 bytes once escaped; 36,000 for all of them together, so an equal share each when there are more than six | its head, then the same marker |

A run brief is 2 to 4 KB, so an earlier one arrives whole as long as it fits. The first
earlier message that does not fit is left out with every older one, and the line
`(older user messages omitted)` says so: a hole could hide a correction. The judge gets
the rules for earlier messages only when there are some, so the prompt of a first turn
has no word about them.

Each earlier message has its age next to its kind, outside the JSON string, so its text
cannot change it: `[M11] (tier1,earlier_user_message, sent 12 h ago; its day is not certain, no time word of it holds now) "..."`. A line
`NOW: ... UTC` stands above the sources. It is the moment of the answer, when the service
hands the draft to the gate, and the ages count to it: two messages of 20:00 and 21:30
delivered together at 08:00 are 12 and 10 hours old, not 1.5 hours apart. Which of two
messages is newer goes by their send times, or by their arrivals when one of them has no send
time, never by the one against the other: an edit, which has none, can arrive after the next
message was sent. The judge has one rule for words bound to a time, in any
language: they count from when their message was sent. The time zone of the user is not
known, and with it their midnight, so an age nearly always leaves two days possible: 18.5
hours are the same day from 05:00 to 23:30, and 29 hours are the second day from 20:00 to
01:00. The code therefore says what may be said, and the judge works out no day:

| Exact age | The judge reads after the age | An old "today" may be said as |
|---|---|---|
| up to 2 hours | `its time words may be repeated as written` | "today"; "this morning" stays "this morning" |
| exactly 24 hours, to the minute | `its "today" is "yesterday" now` | "yesterday" |
| exactly N days, to the minute | `its "today" is "N days ago" now` | "N days ago" |
| any other | `its day is not certain, no time word of it holds now` | no day word: the claim becomes a question that asks when |
| no known send time | the same, after `received 3 h ago, sent at an unknown time` | no day word, whatever the age |

The first row is an accepted exception, not a certainty: a "today" of 23:30 is wrong at
01:30. The second and third almost never happen, and are wrong in a place that changed its
clocks in between. The age itself is given in hours, and from 48 hours on as `about N days
ago`, which can ground "about three days ago" (the judge does not always accept it). The
prompt explains only the marks that are in it.

A source has three times (`types.py`). `sent_at` is when the user sent the message, as the
bot passes it. `received_at` is when the service got it: after a downtime of the bot, up to
a day later. Without `sent_at` it gives the age and the order, but never a day.
`answered_at`, on `M0` only, is the moment of the answer.

`M0` can be old too. When it was sent more than two hours before the answer, its
parentheses get the same age and mark, and its time words the same rule, also on a first
turn. Up to two hours its words stand and the prompt is the one of before (pinned by hash in
`test_grounding_judge.py`). **Known limit:** without a send time the words of `M0` stand
however late it is, since nothing tells that it waited.

The dated fact stays usable at any age without the time word ("you ran 18 km"). Memories
(`M1`) have no date, so an old "today" that became a memory is not covered.

The doctrine index cuts at 512 tokens, about 2,500 characters of prose, so a principle
arrives whole.

Size in bytes of the whole judge prompt without the claims, with five principles, `M1` and `M0`:

| Content | First turn | With earlier messages |
|---|---|---|
| fixed text only | 3,228 | 4,933 |
| principles and memories of 2,500 characters, message of 12,000 | 30,228 | - |
| the same with a short message (200 characters); earlier a brief of 4,000 and three short ones | 18,428 | 25,018 |
| all at their budget, plain prose | 51,251 | 71,170 |
| all at their budget, only characters that escape to six bytes | 111,251 | 107,600 |

The prompt is one process argument and may have 131,071 bytes, so the worst case leaves
19,820 bytes for the claims on a first turn. On a later one it leaves about 18,300: that takes control
characters everywhere else and earlier messages that fill their 23,000 bytes to the last one. The rules for an old `M0` take about 1,000 bytes on a first turn and 150 on a later one. The claims are
not bounded. The earlier messages take less than what the message being answered gives
up; only their rules come on top, at most about 1,500 bytes over the worst first turn. More principles
do not change the last two rows by more than their line prefixes.

### Two calls, and the 60 s limit

On 2026-12-31 one call took 14.0 to 25.1 s on 51,128 characters of prose with nine claims (five
calls). Most of its time is reasoning, not reading. The turn after a long run brief comes closest to
the limit: 1 of 60 calls was cut on 2027-01-01, median 29.6 s. So a draft with two or more claims is
judged in two calls that run at the same time (`judge_claims`). **Not yet measured with the real
judge:** the host run is in `docs/os/not-verified.md`, "Two judge calls".

- The claims are dealt out in turn: first, third, fifth to one call, the others to the other. The time
  follows their number and how loosely they are worded, and drafts tend to begin with figures and
  end with general claims, so a cut in the middle would give one call the slow ones.
- Each call gets every source and the same rules. One claim is one call, with the same prompt as before.
- The user waits for the slower call, one time limit at most. Both have ended when the gate goes on.
- An answer about a claim the call was not shown counts for nothing.
- A claim is judged without the claims of the other call, also when it refers to one ("That was ...").
- `grounded` counts only as the JSON value `true`, and `contradicts` is off only for `false` or when absent.

## When something in the gate fails

A failure never sends a tagged claim unchecked (owner decision 2027-01-01). It costs the
reply those claims: they are left out and the rest is sent. When no words are left, the
reply asks the user to say more. Lines the coach did not tag are never checked, on any turn.

Each failure has its own flag on the `gate_judge` line of `coach.perf`, next to
`removed=`, the claims left out. Without a failure none of them is there.

The judge flags are about a call, and a reply with two or more claims has two. When one of them fails,
its claims are left out, none of them is rewritten, and the claims of the other are gated as usual:
`removed=` is then smaller than `claims=`. When both fail, no tagged claim is left, and two causes
give two flags. Each call has its own `step=llm_subprocess` line with `kind=judge`.

| Flag | What happened | The user gets |
|---|---|---|
| `judge_timeout=1` | a judge call was cut at `COACH_LLM_TIMEOUT_S` (60 s) | the reply without the claims of that call |
| `judge_cli_exit=1` | the CLI exited with an error. Every API error looks like this: tried with an unknown model and with no connection. The CLI puts the reason on its stdout, which `eval/llm.py` does not read on this path, so an exhausted quota shows here too (seen on 2027-01-01), and a lost login is expected to (not tried) | the same |
| `judge_api_error=1` | the CLI exited normally and reported an API error | the same |
| `judge_cli_start=1` | the CLI did not start: not installed, or the prompt is too long for one argument | the same |
| `judge_cli_output=1` | the output of the CLI is not JSON | the same |
| `judge_bad_verdicts=1` | the judge answered, but its verdicts cannot be parsed | the same |
| `gate_error=1` | any other error in the gate; the log has the traceback | the same |
| `bad_tags=N` | N claim tags that cannot be read (unknown type, no closing brackets, no claim) or that share a sentence with a tag of another type, or lines with the remains of one | the gated reply without them and their claims |
| `store_failed=1` | the corpus or the open validations cannot be opened or written | the gated reply; only the record is lost |
| none, `removed=N` | the judge demoted a claim, its question is not usable, and the second call that writes one (`rewrites=`) failed or returned no words. No further one is tried in the turn | the gated reply without those claims |

One `judge_` flag is a slow or odd call. The same flag on every line is an outage: each
reply is then short. `failopen=`, a draft sent unchecked, is always 0 since 2027-01-01.

## Run the harness (real subscription judge)

```bash
PYTHONPATH=services/coach python3 -m eval.grounding.harness --temperature 6
```

Latest calibration: `CALIBRATION.md` (8/8, f000 demotes "punishing yourself").

## Evaluate the user's message as a source (real subscription judge)

```bash
PYTHONPATH=services/coach python3 -m eval.grounding.message_eval --repeat 3
```

Runs the synthetic cases of `message_cases.json` (11 types, section 5 of
`docs/superpowers/specs/2026-12-24-coach-current-message-source.md`) through
`run_gate`. It prints counts per case and in total, every miss with the verdict the
judge gave, and every failed call. Options:

- `--cases conversation_cases.json` runs the cases with earlier messages of the
  conversation instead (fact of an earlier turn, fact never stated, general claim,
  correction, words bound to a time, forged line, hidden instruction, question, over budget, said only by the
  coach).
  A message in a case may have `age_hours`, how long before the answer it was sent
  (default 0), `received_hours`, how long before it the message was received (default the
  same), and `"send_time": "unknown"`, which leaves only the second. The cases of type
  `time` are about words such as "today".
- `--without-earlier-messages` drops the `earlier_user_message` sources: what the judge
  got before 2027-01-01.
- `--without-user-message` drops the `user_message` sources: what the judge got
  before the gate accepted them.
- `--repeat 3`, `--temperature 5` (the expected actions are for 5), `--workers 3`
  (judge calls at the same time, one CLI process each).

Good to know:

- The bar: no false accept in any case, no false demotion in cases 09 to 11 and in
  `conversation_cases.json`.
- A failed judge call is counted apart, never as accepted. When one of the two calls of a case fails,
  its claims are in no count.
- The line "list a source all the same" counts the facts and general claims the judge called not
  grounded while it listed a source. Such a general claim is asserted today (known limit).
- An expected action is the rule of the spec. Do not change one to make a run pass.
- To compare with an older gate, export its commit with `git archive` into an empty
  directory, copy `message_eval.py` and `message_cases.json` in, and run there with
  `--without-user-message`. They need nothing newer than `e301d01`.

## Time a first turn with a run brief (real agent, judge and topic guard)

```bash
PYTHONPATH=services/coach python3 -m eval.grounding.turn_timing --repeat 5
```

Each run starts the coach API of this worktree as a local process on 127.0.0.1 (gate
and topic guard on, scratch directories, fake memory, two fake doctrine principles),
sends one synthetic question with a run brief to `/turn/stream` as a new user on the
`test` channel, and stops the process. It reads and calls nothing of production. It
needs the coach's dependencies and a logged-in `claude` CLI. A run takes one to three
minutes, so send the output to a file.

Per run it prints wall time, time in the agent and in the gate step, claims, demoted,
rewrites, judge calls, `failopen` (only an older coach has one), the duration of each judge call (`TIMEOUT` when it was
cut at 60 s; the summary has the slower call of each run, which is what the user waits for), the length of the judge prompt, and the output tokens of the judge with the
part that was thinking (none for a call that was cut); then the medians.

To compare with an older coach, run both sides alternately so that a slow period hits both:

```bash
OLD=$(mktemp -d)
git archive e301d01 | tar -x -C "$OLD"
cp services/coach/eval/grounding/turn_timing.py "$OLD/services/coach/eval/grounding/"
PYTHONPATH=services/coach python3 -m eval.grounding.turn_timing --repeat 5 --before "$OLD/services/coach"
rm -r "$OLD"
```

Good to know:

- Only a run with status `ok` is in the medians. A failed turn, a judge that failed, a reply sent ungated and
  a topic guard that failed or blocked the reply are shown as such, and the exit code is 1. The judge call figures
  cover every run.
- Run nothing else at the same time: each turn starts three or more CLI processes.
- `COACH_*` settings of the shell are ignored, so both sides run on the code's defaults.
- It measures the host, not production: memory and doctrine cost nothing here.

## Evaluate follow-up turns (real agent, judge and topic guard, one session)

```bash
PYTHONPATH=services/coach python3 -m eval.grounding.conversation_eval --repeat 5 --records records.jsonl
```

Runs two conversations, of two and of three turns, each in one process under one user, so
that every turn resumes the session of the turn before. Same setup, needs and care as the
timing above. The fake retriever returns the same three principles in another order on
every turn. One repeat takes about three minutes per side.

What the coach writes varies, so the turns after the first are measured in two ways:

- **Planted claims**: three to five claims with a known right outcome that the tool adds
  to the coach's draft just before the gate. They are the tool's, not the coach's. They
  cover a fact of an earlier turn, a fact never stated, a general claim that rests only on
  the user's words, and a principle at another rank cited by the id turn 1 gave it.
- **The coach's own claims**: how many the gate asserted, and the text of each demoted
  one. Read those: some are right to be demoted.

The planted claims make the judge work longer. For the time a turn really takes, run it with
`--no-planted`: then only what the coach wrote is judged.

It also prints the times and the judge prompt per turn, and `--records` keeps every claim
with the draft, all the judge returned for it (type, grounded, by which sources, reason),
the rule of `decide` that demoted it and whether the judge or the rewriter wrote the
question. Each record also holds the sources as the judge got them (`judge_input`), which
`judge_timing` needs, also when the judge was cut. The summary counts the demotions by rule, and the judge steps, judge calls,
rewrite calls, claims left out and replies sent unchecked. A claim whose judge call failed is `left out`
and in no other count. To compare with an older coach, copy both files
into its export; `--other NAME DIR` adds one more version as a column of its own:

```bash
OLD=$(mktemp -d)
git archive bea79a4 | tar -x -C "$OLD"
cp services/coach/eval/grounding/turn_timing.py services/coach/eval/grounding/conversation_eval.py \
  "$OLD/services/coach/eval/grounding/"
PYTHONPATH=services/coach python3 -m eval.grounding.conversation_eval --repeat 5 --before "$OLD/services/coach"
rm -r "$OLD"
```

## Time the judge step alone (real judge)

```bash
PYTHONPATH=services/coach python3 -m eval.grounding.judge_timing --records b.jsonl a.jsonl \
  --cases message_cases.json conversation_cases.json --out steps.jsonl
```

Judges fixed drafts again with three arms: `current` (one call), `split` (two calls at the same time)
and `low` (one call at `--effort low`). No coach model and no rewriter. The drafts are those of
`conversation_eval --records`: for the time the turn after the run brief without planted claims
(`--steps 240`, `--workers 8` at a time), for the accuracy every later turn with them, and the case files.
It prints one table, every wrong outcome with its case, and PASS, FAIL or INCOMPLETE for each pass mark.
Exit code: 0 when `split` passes all, 1 when it fails one, 2 when the run was stopped or is incomplete.

- The whole run makes about 1,560 judge calls. `--dry-run` says how many, `--arms` leaves an arm out.
- The arms take turns in blocks of 24 steps, one arm at a time. Eight steps at a time are sixteen calls
  for `split`.
- A cut call counts with the time at which it was cut. Its claims are in no accuracy figure.
- A call that failed for another reason (overload, a reply that is no JSON) ends early, so its step is in no
  time figure and has its own row. A mark that then has fewer than `--steps` measured steps, or a claim
  judged in fewer than `--repeat` runs, is INCOMPLETE. To fill the gap, run a few steps into a second
  `--out` file and give both to `--report`.
- "Agreement" of `current` is with its own other runs: the judge does not always agree with itself, so
  read the other arms against that figure and not against 100%.
- When the usage limit of the account is reached the run stops, and the round it was in counts for no
  arm. `--report steps.jsonl` prints the table of saved runs again.
- It sets no effort for `current` and `split`, so they run at the default of the host.

## Run the tests (offline, monkeypatched LLM)

```bash
PYTHONPATH=services/coach python3 -m pytest services/coach/tests/test_grounding_*.py services/coach/tests/test_eval_*.py -q
```

(Service-level tests need `fastapi`/`claude_agent_sdk` and `importorskip` on the
host — they run in docker/CI.)

## Enabling in the coach

Off by default. To turn the gate on for a turn:

```
COACH_GROUNDING_GATE=1          # 1|true|on|yes
COACH_GROUNDING_TEMPERATURE=6   # optional, 1-10
COACH_GROUNDING_ABSORPTION=5    # optional, 1-10
COACH_GROUNDING_CORPUS_DIR=/data/grounding_corpus
```

When on, `/turn` gates the reply and `/turn/stream` buffers → gates → sends. A failure
costs the reply its tagged claims, never the turn (see "When something in the gate fails").
**Do not enable in prod until** the coach emits the claim contract (Stream 2) and
the human calibration set (`CALIBRATION_TODO.md`) validates the judge on
borderline cases.
