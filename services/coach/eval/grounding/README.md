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
| `judge.py` | Re-derive each claim's type + check grounding (one batched LLM call). |
| `decide.py` | **Pure** routing: hard floor (facts) + temperature band (interpretations). |
| `rewriter.py` | Demote a blocked assertion → an open question. |
| `corpus.py` | Regression corpus (jsonl + md): catches, corrections, validations. |
| `gate.py` | Orchestrates segment → judge → decide → rewrite → log → reassemble; opens pending validations. |
| `harness.py` | Offline precision harness over `cases/*.json`. |
| `message_eval.py` | Evaluation of the message being answered as a source (kind `user_message`), over `message_cases.json`. |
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

- **Doctrine (`D1`..`Dn`, kind `doctrine`, tier 2):** distilled, de-personalised
  principles (`doctrine/` package — `distill.py` + `build_corpus.py`), retrieved
  into a `<doctrine>` block. Grounds **conceptual/principle** claims only. Each
  retrieved principle is its own source. The id in front of it in the block is the
  id the gate lists: both come from `agent/retrieval.py:doctrine_sources`.
- **Memory (`M1`, kind `memory`, tier 1):** conversation-only per-user facts
  (mem0, `agent/memory.py`), retrieved into `<about_this_user>`. Grounds a **fact
  about the user**.
- **Current message (`M0`, kind `user_message`, tier 1; owner decision
  2026-12-24):** the raw text of the message being answered (`Turn.text`), a run
  brief or voice transcript included, on `/turn` and `/turn/stream`. Grounds a
  **fact about the user** that the user stated, never a conceptual claim.
  `/outreach` has none: its directive is service text and quotes the coach.

`decide()` runs in *typed mode* whenever a `doctrine`/`memory`/`user_message`
source is present: a FACT must be entailed by a MEMORY or USER_MESSAGE source
(else demote); a CONCEPTUAL claim by a source that is present and is not
USER_MESSAGE. Untyped sources keep legacy behaviour. The claim contract
(`coach_prompt_claims.md`) cites `M0` for facts from the message being answered,
`M1` for facts from memory, and for a principle the id shown in `<doctrine>`.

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
| `M0`, the message | 12,000 characters | first 8,000 and last 4,000, with `[... N characters omitted ...]` between |
| each principle, `M1`, `S1` | 6,000 bytes once escaped; 36,000 for all of them together, so an equal share each when there are more than six | its head, then the same marker |

The doctrine index cuts at 512 tokens, about 2,500 characters of prose, so a principle
arrives whole.

Size of the whole judge prompt without the claims, with five principles, `M1` and `M0`:

| Content | Characters | Bytes |
|---|---|---|
| fixed text only | 3,164 | 3,164 |
| five principles and memories of 2,500 characters, message of 12,000 | 30,164 | 30,164 |
| all at their budget, plain prose | 51,187 | 51,187 |
| all at their budget, only characters that escape to six bytes | 111,187 | 111,187 |

The prompt is one process argument and may have 131,071 bytes, so even the last row leaves
over 19,000 bytes for the claims, which are not bounded. More principles do not change the
last two rows by more than their line prefixes.

The 60 s limit: on 2026-12-31 the judge took 14.0 to 25.1 s on 51,128 characters of prose
with nine claims (five calls). Most of its time is reasoning, not reading.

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

- `--without-user-message` drops the `user_message` sources: what the judge got
  before the gate accepted them.
- `--repeat 3`, `--temperature 5` (the expected actions are for 5), `--workers 3`
  (judge calls at the same time, one CLI process each).

Good to know:

- The bar: no false accept in any case, no false demotion in cases 09 to 11.
- A failed judge call is counted apart, never as accepted.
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
rewrites, judge calls, `failopen`, the duration of each judge call (`TIMEOUT` when it was
cut at 60 s), the length of the judge prompt, and the output tokens of the judge with the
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

- Only a run with status `ok` is in the medians. A failed turn, a reply sent ungated and
  a topic guard that failed or blocked the reply are shown as such, and the exit code is 1. The judge call figures
  cover every run.
- Run nothing else at the same time: each turn starts three or more CLI processes.
- `COACH_*` settings of the shell are ignored, so both sides run on the code's defaults.
- It measures the host, not production: memory and doctrine cost nothing here.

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

When on, `/turn` gates the reply and `/turn/stream` buffers → gates → sends. Any
gate error falls back to the ungated reply (never breaks a live turn).
**Do not enable in prod until** the coach emits the claim contract (Stream 2) and
the human calibration set (`CALIBRATION_TODO.md`) validates the judge on
borderline cases.
