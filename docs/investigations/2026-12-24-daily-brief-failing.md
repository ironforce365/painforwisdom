# Daily research brief: why it fails in production, and why nobody noticed

Investigation of 2026-12-24 for backlog item bl-29777225, on 639c647. Nothing was fixed or changed.
Production was read only: unit files, `journalctl --user`, `systemctl --user show/cat/list-timers`, the
crontab, and run artifacts. The run artifacts (`briefs/`, `reports/`, `data/`) are in the state root
(`~/workspace/painforwisdom/painforwisdom`), outside the live checkout (`~/workspace/painforwisdom-live`).

Labels: **OBSERVED** = seen in a log, file or command output. **CODE** = read in the source.
**INFERRED** = a conclusion from those. **UNKNOWN** = could not be determined.
Theme names are private, so the two failing source groups are called "cluster A" and "cluster B".
"The journal" is `journalctl --user -u painforwisdom-daily-brief.service`. Times are local (PST).

## Summary

- **Cause of the current failures (12-16 to 12-24): confirmed, except for one detail.** The queue holds one
  pending research row, in cluster A. Its only source cannot be fetched, so the run writes 0 briefs and exits 1.
  Nothing takes the row out of the queue automatically, so every retry and every day picks it again. The detail
  that is UNKNOWN is why the fetch fails: the code throws the real error away.
- **Immediate remedy, already built:** add the row's exact source URL to `config/fetch_denylist.txt` and ship it.
  The row is then skipped and the daily failure stops. The job's own Telegram message carries the URL. See §6.
- **Cause of 12-10 to 12-14: confirmed, and different.** The LLM account was rate limited on the two other
  clusters, while cluster A failed as above.
- **Last brief produced: 2026-12-22 06:01. Last brief published to NotebookLM: 2026-07-14.** All 21 briefs
  produced in December failed to publish, and those runs still exit 0.
- **Why it looked silent.** The job tried to send a Telegram message on every failing attempt, so "nothing was
  sent" is not supported. Whether they arrived is UNKNOWN: the send step reports success even when Telegram
  refuses the message. The independent check, the freshness watchdog, has been commented out of the crontab
  since 2026-08-15. The units have no `OnFailure=`.
- **Recommended next:** (1) make the real errors visible and unfetchable rows leave the queue without a manual ban;
  (2) turn the watchdog back on, after making it check produced and published briefs. See §6.

## 1. The error

**Where output goes.** To the user journal: `StandardOutput=journal`, `StandardError=journal`, no drop-ins, no
log file (OBSERVED: `systemctl --user show painforwisdom-daily-brief.service -p StandardOutput,StandardError,DropInPaths`).
The installed service and timer are identical to `pipeline/systemd/` (OBSERVED: `diff -q`). The unit runs
`python -m pipeline.summarize_daily --apply --mcp-publish --max-cost-usd 1.0 --count 3` directly. It does not
use `pipeline/scripts/run_daily_brief.sh`, although that script's header says it does.

**The program does log.** Python buffers its output, so lines appear in clumps, many of them when the process
ends. Each of the three attempts on 2026-12-24 (06:00, 06:05, 06:10) shows the following (OBSERVED, cluster
name removed):

```
Pending reachable rows: 1
!! Brief aborted: all 1 sources in cluster failed to fetch — no brief written
Telegram send (failure) rc=0
Done — 0/3 brief(s) produced this run.
painforwisdom-daily-brief.service: Failed with result 'exit-code'.
```

After the third attempt systemd stops with "Start request repeated too quickly" (`StartLimitBurst=3` in 2 h).

**The underlying fetch error is not recorded anywhere** (CODE). `write_brief` receives the error of each source
in `skipped`, but raises a generic `FetchError` without it (`pipeline/summarize_daily/brief_writer.py:112-117`).
The Telegram message then carries the fixed text `all-rows-failed` as the error
(`pipeline/summarize_daily/__main__.py:86-95`). It does name the source: theme, title, a link to the source URL
when the row has one, and the hint to ban the URL in `config/fetch_denylist.txt` (`__main__.py:489-518`). The
journal has only the theme, not the title or URL.

## 2. History, 2026-12-01 to 2026-12-24

The unit's journal starts 2026-11-30 10:41, so it covers every day below. All rows are OBSERVED in the journal.
"Produced" is the count from the `Done — n/3` line or the briefs written.

| Day | Result | Attempts | Produced | Why briefs were lost |
|---|---|---|---|---|
| 12-01 | succeeded | 1 | 1 | 2 clusters: fetch abort |
| 12-02 | failed every attempt | 3 | 0 | clusters A and B: fetch abort |
| 12-03 | failed, then succeeded on retry (twice) | 4 | 1 + 3 | 06:00: A fetch abort, other cluster `ReadTimeout`. 21:14, after a reboot: 3 x expired OAuth token |
| 12-04 | succeeded | 1 | 3 | |
| 12-05 | succeeded | 1 | 3 | |
| 12-06 | failed every attempt | 3 | 0 | LLM rate limit; `claude -p` reported the weekly limit |
| 12-07 | failed every attempt | 3 | 0 | same as 12-06 |
| 12-08 | succeeded | 1 | 3 | |
| 12-09 | succeeded | 1 | 3 | |
| 12-10 | failed every attempt | 3 | 0 | 2 clusters: LLM rate limit; A: fetch abort |
| 12-11 | failed every attempt | 3 | 0 | same as 12-10 |
| 12-12 | failed every attempt | 3 | 0 | same as 12-10 |
| 12-13 | failed every attempt | 3 | 0 | same as 12-10 |
| 12-14 | failed every attempt | 3 | 0 | same as 12-10 |
| 12-15 | succeeded | 1 | 3 | |
| 12-16 | failed every attempt | 3 | 0 | only pending row is A: fetch abort |
| 12-17 | failed every attempt | 3 | 0 | same as 12-16 |
| 12-18 | failed every attempt | 3 | 0 | same as 12-16 |
| 12-19 | failed every attempt | 3 | 0 | same as 12-16 |
| 12-20 | failed every attempt | 3 | 0 | same as 12-16 |
| 12-21 | failed every attempt | 3 | 0 | same as 12-16 |
| 12-22 | succeeded | 1 | 1 | A: fetch abort; one other row was pending and worked |
| 12-23 | failed every attempt | 3 + 4 after the reboot | 0 | same as 12-16 |
| 12-24 | failed every attempt | 3 | 0 | same as 12-16 |

Totals: 7 days succeeded, 1 failed then succeeded, 16 failed every attempt, 0 did not run, 0 without data.
"Succeeded" here means exit 0: every brief produced in December has a failed publish step.

**Last produced:** 2026-12-22. The newest brief files are dated 06:00-06:01 that day, and the last row of
`reports/daily-summarizer-runs.jsonl` is 2026-12-22T06:02:03 (OBSERVED).
**Last published:** 2026-07-14T06:11:11, the last run-log row with a non-empty `notebooklm_url`. In the 49
rows after it that field is empty (OBSERVED). The log has no separate "published" field: `notebooklm_url` stays
empty when publishing fails (CODE: `__main__.py:125,147,196-210`).

This also answers two open entries in `docs/os/not-verified.md:8-13`: production has produced briefs since
PR #136, and the daily-brief timer is enabled and active.

## 3. Cause

### 12-16 to 12-24, including 12-23 and 12-24: CONFIRMED (the fetch reason is UNKNOWN)

1. The only pending row belongs to cluster A, and its one source fails to fetch (OBSERVED, all 28 failing attempts).
2. With 0 briefs produced the process exits 1 (CODE: `__main__.py:296-301`).
3. The abort path returns before the row is marked in Notion (CODE: `__main__.py:86-95`), so the row stays
   pending. Cluster A aborted on 12-01, 12-02, 12-03, 12-10 to 12-14 and 12-16 to 12-24.
   That it is the same Notion row each time is INFERRED: same cluster, one source, but no page id is logged.
4. The failure is permanent, not a network fault (INFERRED): connection, DNS and timeout errors are not
   `FetchError` and appear as "Brief crashed" instead, as on 12-03. On 12-22 another source was fetched in the
   same run.

**Leading candidate for the fetch reason, not confirmed.** The conda env the unit uses lacks `pypdf` and
`youtube-transcript-api` (OBSERVED: `importlib.util.find_spec` in `painforwisdom-poc`). `pipeline/requirements.txt`
has listed both since 9d83d81 (2026-11-06), but `shipit.sh` and `deploy-live.sh` contain no `pip install`.
Without them, every web PDF and every YouTube source fails (CODE: `fetcher.py:186-205`). The other candidates
are a missing local file, a non-200 page, or a page with under 200 characters of text. Deciding needs the
row's source URL. It is in production Notion, which was outside this task's limits, and in the job's "ABORTED"
messages in the daily-summary Telegram chat, if they were delivered. This task did not read that chat.

### 12-10 to 12-14: CONFIRMED

Two clusters per attempt crashed with `RateLimitError` ("This request would exceed your account's rate limit"),
and cluster A aborted on fetch (OBSERVED). Runs worked again on 12-15. Which limit was hit is UNKNOWN. The weekly
limit is named only on 12-06 and 12-07 ("resets Dec 7, 8pm").

### The suspects

| Suspect | Result | Evidence |
|---|---|---|
| Dependency not up after the reboot or at 06:00 | **Ruled out** for the December failures | On 12-23 three attempts had already failed from 06:00, before the reboot (old boot ends 11:40, new one starts 12:11). After it, Notion loaded and the same abort followed. It was real on 11-30, when three starts right after boot failed on DNS. |
| Expired or missing credential | **Ruled out** for all three bursts | An expired OAuth token appears once, 12-03 21:14, and the retry worked. `NOTION_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` and `TELEGRAM_DAILY_SUMMARY_CHAT_ID` are set in production (names checked, values not read). For the NotebookLM login, see below. |
| Cost cap | **Ruled out** | `--max-cost-usd` is parsed (`__main__.py:226`) and never used. It cannot stop a run, so there is also no working cost cap. |
| Publish step instead of summarise step | **Ruled out** as the cause of exit 1; **broken separately** | Failing runs never reach publishing. A failed publish is caught, and the brief still counts as produced. |
| Change in `pipeline-v0.1.19..v0.1.23` | **Ruled out** | In the brief's path only `pipeline/llm.py` changed (fc6d5d7, 1c53093: rate-limit and deadline handling). Cluster A aborted from 12-01 and rate limits hit on 12-06, both before v0.1.19 went live (12-07 20:48). v0.1.23 went live after the 12-24 failures. |

**Publishing.** All 21 December briefs failed at `nlm notebook create` or `nlm source add` (OBSERVED). The
reason is UNKNOWN: the logged error text is empty, because the code reports only stderr and drops stdout
(`notebooklm_publisher.py:101,125`). An expired NotebookLM login is possible but was not checked.

## 4. Reproduction

**The abort was reproduced with synthetic sources. The production row itself was not**, because it exists only in
production Notion. `summarize_daily` has no `--profile` option, so sandbox means pointing it at the sandbox tables.

**a) Sandbox dry run.** Checked first in the code: `--dry-run` returns after the Notion read and the cluster
pick (`__main__.py:243-259`), before any fetch, LLM call, Notion write, publish or Telegram message. A small
wrapper took the Notion values from `pipeline.dry_run.sandbox_notion()`, which refuses production table ids,
removed all `TELEGRAM_*` and `ANTHROPIC_*` variables, and set `PAINFORWISDOM_STATE_ROOT` to an empty temp
directory. From this task's worktree it ran the equivalent of:

```
~/miniconda3/envs/painforwisdom-poc/bin/python -m pipeline.summarize_daily --dry-run --count 3
```

Result: exit 0, 62 pending reachable rows, a two-row cluster picked, no file written. This shows that the Notion
read and the pick work. It cannot show the failure, because it stops before fetching. Without `--dry-run` the
command requires `--apply`, which was not allowed.

**b) The abort, offline.** `_run_one_brief(cluster, mcp_publish=False)` was called with a made-up one-row cluster,
in the same conda env, with no credentials and with the Telegram send replaced by a stub:

| Source | Real error | Result |
|---|---|---|
| YouTube URL | `youtube-transcript-api not installed` | return code 1, same "Brief aborted" line as production |
| PDF URL | `pypdf not installed` | same |
| Missing local file | `local-file missing: …` | same |

In all three, neither the output nor the message contained the real error.

**c) A refused Telegram message.** `./telegram_io.sh send test` with dummy credentials and a stub `curl` that
answers `{"ok":false}` printed a warning and exited 0. Nothing was sent.

## 5. Why nobody was told, and what should have

| Monitoring today | State | Why it did not help |
|---|---|---|
| Telegram message from the job, per aborted brief | Active. 29 sends logged from 12-16 to 12-24, all `rc=0` (OBSERVED) | `rc=0` does not prove delivery: `telegram_io.sh:66-68` only warns on a refusal, and `pipeline/telegram.py` captures that warning without logging it. If delivered, the message names the theme, title and source URL and says how to ban the URL, but gives the reason only as `all-rows-failed`. It does not say how many days have passed without a brief. Delivery and reading are UNKNOWN. |
| Telegram run verdict ("0/3 produced", days without a brief) | Active, last recorded 12-14 (OBSERVED: `reports/daily-brief-alert-state.json`) | It is sent only `if crashes:` (`__main__.py:294`), and a fetch abort is not counted as a crash. None since 12-16. |
| Freshness watchdog, `pipeline/scripts/check_daily_brief_freshness.sh`, cron 09:00 and 21:00 | **Disabled.** Its crontab line is commented out, with a note dated 2026-08-15 to re-enable it with the brief. Last log entry 2026-08-15 21:00, an alert (OBSERVED) | The timer came back (enable symlink dated 2026-11-02) but the watchdog did not. |
| systemd `OnFailure=` | Empty on service and timer (OBSERVED) | Nothing reacts to the failed state. |
| `painforwisdom-coach-watchdog.service` | Enabled | Covers only the coach. |

**Re-enabling the watchdog unchanged is not enough** (CODE and OBSERVED). It reads the age of the newest brief
*directory*, and a run that crashes in the LLM step has already created one (`pipeline/scripts/poc_brief_v2.py:610`).
Empty directories exist for 12-06, 12-07 and 12-10 to 12-14, so it would have stayed quiet on those days. It
would have fired during 12-16 to 12-21 and on 12-23 and 12-24. It never looks at publishing.

**Proposal: one alert, from the existing watchdog.**

- **Signal:** age of the newest row in `reports/daily-summarizer-runs.jsonl` (written only when a brief is
  produced), and separately the age of the newest row whose `notebooklm_url` is not empty
  (that is the only publish marker in the log).
- **Threshold:** 25 hours for either, checked at 09:00 and 21:00 as before. A failed 06:00 run then alerts at
  09:00 the same day, when the last brief is about 27 hours old. Keep the 12-hour dedupe.
- **Channel:** the existing daily-summary Telegram chat, through `telegram_io.sh`, which must exit non-zero when
  Telegram refuses a message.

A day with an empty queue also produces no brief, so the message should give the number of pending rows.

## 6. Recommended fix (not implemented)

**Immediate remedy, with what exists today.** `config/fetch_denylist.txt` holds URLs the picker must skip.
`fetch_pending_rows` drops any row whose URL matches a line exactly (CODE: `clusterer.py:66`; documented in
`OPERATIONS.md:247`). With cluster A's URL listed, its row is no longer picked. If the queue is then empty, the
run prints "Research queue empty" and exits 0 (CODE: `__main__.py:244-246`), so the daily failure stops.

- Take the URL from the latest "ABORTED" message in the daily-summary chat, or from the row in Notion. If the row
  has an alternative URL, that is the one to list. The message links the right one.
- Production reads the file from the live checkout (CODE: `fetcher.py:51`), which is pinned to a release tag. The
  entry therefore takes effect only after a merge and a pipeline ship. "No restart needed" in `OPERATIONS.md` is
  true, but an edit in the dev folder alone does nothing.
- The repo is public, so the URL becomes public too.
- If the URL is a PDF or a YouTube link, installing the two missing packages (§3) may make it work. Try that
  before banning a usable source.
- This only stops the failure. An empty queue still means no brief, and publishing stays broken.

The two follow-up orders:

**Order 1: Daily brief: show the real errors and retire unfetchable rows automatically**
Put each source's fetch error in the log and the Telegram message, and after repeated permanent failures take the
row out of the queue without the manual denylist entry and ship. Log `nlm` stdout on failure, install the two missing packages in the production env,
and make shipping keep that env in step with `pipeline/requirements.txt`.

**Order 2: Daily brief: working watchdog on produced and published briefs**
Change `check_daily_brief_freshness.sh` to the signal in §5, make `telegram_io.sh send` fail on a refusal, and
re-enable the cron line. Do this after the publish failure is understood, or it will alert every day.

## What could not be checked

- The source URL and type of the cluster A row, and so its exact fetch error. The URL can be found in production
  Notion or, if delivered, in the job's messages in the daily-summary Telegram chat. Neither was read.
- Whether any Telegram message arrived or was read.
- Why `nlm` fails, and the state of the NotebookLM login.
- Two of my shell commands were refused by an automated check. For the first, the lead allowed plain reads of
  the state-root files by literal path. The second was a syntax rule on a scratch copy of the journal, and I
  redid that analysis as a Python script. Neither left a gap in this report.
