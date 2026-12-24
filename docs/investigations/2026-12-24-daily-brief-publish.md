# Daily research brief: why it is not published to NotebookLM, and a watchdog spec

Investigation of 2026-12-24 on e301d01. Nothing was fixed or changed. It continues
[the first report](2026-12-24-daily-brief-failing.md), which explains why briefs are not *produced*.

Labels: **OBSERVED** = seen in a log, file or command output. **CODE** = read in the source.
**INFERRED** = a conclusion from those. **UNKNOWN** = could not be determined.
Times are local. "The journal" is `journalctl --user -u painforwisdom-daily-brief.service`. "The run log" is
`reports/daily-summarizer-runs.jsonl` in the state root. `nlm` is the command-line tool that talks to NotebookLM.
Theme names are private and left out.

## Summary

- **What fails: confirmed.** Every publish since 2026-07-15 has failed: 49 briefs out of 49. In the 21 December
  cases the very first call to `nlm` is refused. The tool is installed and runs, but exits with an error.
- **Why it is refused: likely, not confirmed.** The most likely cause is that the saved Google login of `nlm`
  is no longer accepted. The other open candidate is that `nlm` itself is too old (0.6.7, installed 2026-05-10,
  never updated). The real reason was never recorded: `nlm` prints it on one output stream and our code
  logs only the other.
- **Nothing on our side changed around 2026-07-14**: not the code, not the version of `nlm`.
- **No brief is lost.** All 21 December briefs, and the 28 before them, still have the files publishing needs.
  But there is no command to publish them again; a small one must be built (§3).
- **Why it stayed quiet.** A failed publish does not fail the run, so it exits 0. The job did try to send
  "(publish failed)" in the title of every December brief message. Whether those messages arrived is UNKNOWN:
  the send step reports success even when Telegram refuses a message.
- **No ship needed** for this report.

**Your next step (about 5 minutes, on the production host):**

```
~/.local/bin/nlm login --check -p painforwisdom
```

- If it reports an authentication error or a missing profile, log in with the Google account that owns the
  notebooks, then run the check again:

  ```
  ~/.local/bin/nlm login -p painforwisdom
  ~/.local/bin/nlm login --check -p painforwisdom
  ```

  If the check now passes, the login was the cause. The next brief produced should publish by itself.
- If the first check passes, the login is not the problem. Go on with orders 1 and 2 in §6.

The check prints your account email, so do not paste its output in a public place. When it passes, it also rewrites
the saved login, which is why this task did not run it. If `.env` in the state root sets `NLM_PROFILE`, use that name
instead of `painforwisdom`.

## 1. Why publishing fails

### The path (CODE)

1. The unit runs `python -m pipeline.summarize_daily --apply --mcp-publish … --count 3`
   (`pipeline/systemd/painforwisdom-daily-brief.service:20`).
2. After a brief is written, `_run_one_brief` calls `publish()` (`pipeline/summarize_daily/__main__.py:128-148`).
3. `publish()` finds the theme's notebook, or creates it (`notebooklm_publisher.py:92-107`). It then uploads three
   files and the vault entry, and starts the audio (`notebooklm_publisher.py:532-673`).
4. Each step is a call to `nlm … -p <profile>`, by default the profile `painforwisdom`
   (`notebooklm_publisher.py:33,82-89`).

Despite the flag's name, no MCP server is involved. Publishing needs the `nlm` binary on the PATH, a saved Google
login for that profile, and network access.

**On failure** `nlm` exits non-zero and `publish()` raises `PublishError`. The caller catches every exception and
prints one line (`__main__.py:161-162`). The brief then carries on as if all were well: its Notion rows are marked
as summarized (`__main__.py:177`), a Telegram message is sent, a run-log row is written with an empty `notebooklm_url`
(`:196-210`), and it returns 0 (`:211`). The run counts it as produced and exits 0 (`:286-301`). Two consequences:

- systemd shows success, so neither its retries nor an `OnFailure=` would react.
- The rows have left the queue, so the brief is never tried again.

**Why the reason is missing.** `nlm` 0.6.7 prints handled errors on standard output (CODE: its public source,
`cli/utils.py:36,77-108`). Our code reports only standard error for `notebook create` and `source add`
(`notebooklm_publisher.py:99-101,124-125`). Slides and infographic already read both (`:262-267,304-306`), a fix from
3e3b9f3 (2026-05-23) that was not applied to the other calls. The header of the file also promises "Auth expired:
Telegram alert + halt" (`:16`); no such code exists.

### What the records show

| Source | Shows | Cannot show |
|---|---|---|
| Run log, from 2026-05-11 | The date of each brief, and whether it was published | Any error text |
| Journal, from 2026-11-30 10:41 | One error line per failed publish | Anything before 11-30; the reason, because the text is empty |

- **First failing date: 2026-07-15 06:02:53** (OBSERVED, run log). The last success was 2026-07-14 06:11:11. After it
  come 49 briefs, none published: 7 from 07-15 to 08-01, 21 in November and 21 in December. No brief was produced
  from 08-02 to 11-17.
- **Earlier failures were different.** Before 07-14 there were 20 failures mixed with successes, and publishing always
  came back (OBSERVED). On seven of those occasions the new notebook had been created, so a *later* step failed.
- **The error in December** (OBSERVED, journal, all 21; the text after the last colon is empty):

  ```
  17 x  !! MCP publish failed: nlm notebook create failed:
   4 x  !! MCP publish failed: nlm source add failed for deep-dive.md:
  ```

  The four are exactly the briefs whose theme already had a notebook. So in all 21 the **first** `nlm` call fails,
  whichever call it is.
- No notebook has been created since 2026-07-10 (OBSERVED: dates of the 52 saved notebook-id files).
- The July failures are probably the same fault (INFERRED). From 07-15 the failed briefs finish 35 to 66 seconds after
  their last file, against 80 seconds or more for the failures before it.

### Cause

**Confirmed:** `nlm` is found, runs and exits with an error at its first call, and our code drops the reason.

**Likely, not confirmed: the saved login of the profile is no longer accepted** (INFERRED). `nlm` works with saved
browser cookies, which expire. An expired login would fail every first call, existing and new notebooks alike, and stay
broken until someone logs in again. `nlm` also tries to repair a login by itself, but in 0.6.7 that repair
reloads its *default* profile, not the one given with `-p` (CODE: its `core/base.py:878-915`, `core/auth.py:82-102`).
So it may never repair ours.

**Open candidate: the tool is outdated.** Version 0.6.7 was installed 2026-05-10 and never updated (OBSERVED:
`nlm --version`, file dates). Many versions have come out since; the latest is
0.21.2 of 2026-12-21 (OBSERVED: public package index). `nlm` imitates the NotebookLM website, so a change there can
break an old version. The tool had 14 releases in July alone, so a release near 07-14 proves nothing by itself. The changelog was not read (see the last
section).

| Other suspect | Result | Why |
|---|---|---|
| `nlm` missing or not on the PATH | Ruled out | Python would print "No such file"; the unit's PATH includes `~/.local/bin` |
| Timeout | Ruled out for December | Python would print "timed out" |
| A change in our code | Ruled out | §2 |
| Network at 06:00 | Unlikely | The same runs reach Notion, the LLM and Telegram |
| Rate limit, quota or Google outage | Unlikely | It would have to last five months; for these `nlm` also writes retry warnings that would probably show up in our error text (INFERRED) |

## 2. What changed around 2026-07-14

**On our side, nothing** (OBSERVED: `git log --follow` on the publisher, `git log` on the brief path).

- The publisher has six commits: four from 2026-05-11 to 05-21, 3e3b9f3 on 2026-05-23, then 01c72e6 on 2026-10-30. The last one
  moved production to a tagged checkout. That is three months after the failures began.
- Nothing in the whole brief path changed between 2026-06-02 (d8050b5) and 2026-10-30. The only other commits around
  mid-July were for the coach.
- **The publishing tool is not pinned.** The repo never names its package, `notebooklm-mcp-cli`, or a version
  (OBSERVED: `git grep`, `git log -S`). The installed copy has not changed since 2026-05-10.

So the change came from outside the repo: the login ended, or Google changed something the old tool relies on. That does
not say which, but it does rule out a revert as the fix.

## 3. Can the December briefs still be published?

**Yes, once publishing works again. None is lost** (OBSERVED: file names, sizes and dates only).

| Date | Briefs kept, not published |
|---|---|
| 12-01 | 1 |
| 12-03 | 4 |
| 12-04 | 3 |
| 12-05 | 3 |
| 12-08 | 3 |
| 12-09 | 3 |
| 12-15 | 3 |
| 12-22 | 1 |
| **Total** | **21** |

Publishing needs `deep-dive.md`, `application.md` and `audio-prompts.md` (CODE: `notebooklm_publisher.py:549-552`). All
21 have the three, none empty. So do the 28 unpublished briefs from 07-15 to 11-30. It also needs the brief's vault
entry (`:555-557`) and its theme, sub-angle and source titles. Those can be taken from the file headers
(`pipeline/scripts/poc_brief_v2.py:560-571,584-590`) or from Notion, where each row points to its brief folder. Whether every
vault entry still exists was not checked.

**There is no command to publish a brief again** (CODE). A normal run will not do it, because the rows are marked as
summarized. `pipeline/scripts/retrofit_visuals_vault.py` only handles briefs that already have a notebook URL. The new
command must also avoid duplicates: `publish()` keeps no record of uploads, so repeating a half-finished publish uploads
the same files twice. The December failures probably left nothing uploaded, because the first call failed (INFERRED).

Folders dated 12-06, 12-07 and 12-10 to 12-14 are empty. Those are runs that crashed before writing, not lost briefs.

## 4. Does Telegram delivery work?

**UNKNOWN.** The records cannot tell, because a refused message is recorded as sent.

- `telegram_io.sh:61-68` reads Telegram's answer. If it says "not ok", the script prints a warning and still
  exits 0. `pipeline/telegram.py:58-66` captures that warning, does not log it, and returns 0 (CODE).
- Offline test with a fake `curl` and dummy credentials (OBSERVED):

  | Telegram's answer | Exit code |
  |---|---|
  | accepted (`"ok": true`) | 0 |
  | refused (`"ok": false`) | **0** |
  | not JSON | 1 |
  | no connection | 6 (curl's own code) |

- Every send in the journal is `rc=0` (OBSERVED). So Telegram was reached and answered each time, not that it accepted.

**How to verify without sending anything:**

1. **You look at the daily-summary chat.** There should be a message of 12-22 at about 06:02 whose title ends in
   "(publish failed)" (CODE: `__main__.py:352-356`), and three "ABORTED" messages of 12-24 between 06:00 and 06:15. If they
   are there, delivery works. This is the only real proof.
2. **If they are not there,** three read-only Telegram calls (`getMe`, `getChat`, `getChatMember`) tell whether the token is
   valid, the chat exists and the bot may write there. They send no message, but use the real token, so they need your
   approval. This task did not run them.

For the future, Telegram returns a message number when it accepts a message. The send step should require it (§5.6).

## 5. Watchdog specification

Replaces `pipeline/scripts/check_daily_brief_freshness.sh`, which watches folder dates and is switched off. "Must" marks a
requirement. Nothing here is built.

### 5.1 Shape

- One Python program, `pipeline/scripts/daily_brief_watchdog.py`. It must use only the standard library and run with
  `/usr/bin/python3`, so a broken conda env cannot stop it.
- It must only read, alert and write its own state file. It must never start, stop or repair a unit. The old script did,
  and that is why it was switched off.
- Paths come from `PAINFORWISDOM_STATE_ROOT`. State file: `reports/daily-brief-watchdog-state.json`, written to a
  temporary file and then renamed.
- Options: `--dry-run` (print, send nothing, write nothing), `--now <time>` (tests), `--snooze <problem> --days <1-14>`,
  `--unit-failed <unit>` (§5.5).

### 5.2 Signals

| Signal | OK when | Read from |
|---|---|---|
| Produced | At least one run-log row in the last 25 h whose `cluster_dir` holds `deep-dive.md`, `application.md` and `audio-prompts.md`, all larger than 0 bytes | Run log, plus file sizes in the state root |
| Published | Every row counted as produced in the last 25 h has a non-empty `notebooklm_url`. If there is none, the newest produced brief of any age has one | Run log |
| Queue | The newest run record in the last 25 h does not say `empty_queue` | New file `reports/daily-summarizer-status.jsonl` |

Rules:

- If no brief was published in the last 25 h, the result is always one of `no_brief`, `not_published` or `queue_empty` (§5.3),
  never a silent OK.
- Folder dates must never be used. Crashed runs leave new, empty folders.
- Run-log times are local and have no time zone (CODE: `pipeline/runtime.py:97-98`). Read them as local time. A time more
  than 10 minutes in the future is invalid.
- Skip lines that cannot be read, and give their number in the message.
- "Published" means a notebook URL was recorded. It does not prove that the audio finished.
- If a brief has several rows, its publish state is that of the newest one. Rows with `"republished": true` (order 3)
  update that state but never count as produced.

**One addition to `summarize_daily`.** An empty queue leaves no trace in the run log today (CODE: `__main__.py:244-246`).
Every `--apply` run must add one row to the new file when it ends: `ts`, `pending`, `produced`, `published`, and
`outcome` = `ok`, `empty_queue` or `failed`. No theme, URL or text.

### 5.3 Problems and messages

| Problem | When | Alert |
|---|---|---|
| `no_brief` | Not produced, and the queue is not recorded as empty | Yes |
| `empty_content` | A row in the last 25 h whose files are missing or empty | Yes |
| `not_published` | No brief in the last 25 h is published, or there is none and the newest one is unpublished | Yes |
| `partly_published` | Some briefs of the last 25 h are published and some are not | Yes |
| `log_unreadable` | Run log missing, unreadable, empty, or without one valid row | Yes. Must never count as OK. The other checks are skipped |
| `queue_empty` | Not produced, and the queue is recorded as empty | Information only: first time, then every 7 days |

- **Channel:** the existing daily-summary chat, through `telegram_io.sh send`. Read `TELEGRAM_DAILY_SUMMARY_CHAT_ID` from the
  environment or the state root's `.env`. If it is unset, use the default chat, as the job does (`__main__.py:49-52`).
- **One message per check**, listing all problems, the date of the last brief produced, the date of the last one published,
  the number of unpublished briefs since then, the number of pending rows if known, and the command to read the journal.
  Dates and counts only: no theme, title or URL.

### 5.4 The cases

| Case | Behaviour |
|---|---|
| Empty queue | Not a failure. One information message, then a reminder every 7 days. `not_published` is still reported if the newest brief is unpublished. If the status file is missing or unreadable, treat the queue as not empty and say "queue state unknown". |
| Repeated alerts | A new problem alerts at once. The same set of problems alerts at most once per calendar day. When all problems are gone, send one "recovered" message. A snoozed problem is left out until its date, and the weekly message names it. |
| Telegram refuses, or cannot be reached | The alert is **not** recorded as sent. The state file gets `undelivered: true`, the program exits 1, and systemd tries again (§5.5). The next check tries again too. |
| Run log missing or unreadable | `log_unreadable` alert, exit 0 if it was accepted. |
| Host off at the scheduled time | `Persistent=true` runs the check at the next start. In the first 110 minutes after boot, if no run record is newer than the boot, it only notes "deferred" and sends nothing, so that the brief job can catch up. The check 2 hours after the start decides. |
| First day, publishing still broken | A `not_published` alert, then one per day. That is correct. Either fix publishing first (recommended) or run `--snooze not_published --days 14`. |
| Brief made late the evening before | It may still be under 25 h old at the next check, so the alert can come one check later. Accepted. |

### 5.5 Scheduling with systemd

A timer, its service and the template unit below, all in `pipeline/systemd/` and added to `UNITS` in `pipeline/scripts/install-pipeline-units.sh:25-28`.

`painforwisdom-daily-brief-watchdog.timer`:

- `OnCalendar=*-*-* 09:00:00` and `21:00:00`, `Persistent=true`, `OnStartupSec=2h`.
- It must **not** have `Requires=` on its service. The brief timer has that line, so starting the timer at boot also starts
  the job. That probably explains the runs after each reboot (INFERRED).

`painforwisdom-daily-brief-watchdog.service`:

- `Type=oneshot`, `WorkingDirectory=` the live checkout, `Environment=PAINFORWISDOM_STATE_ROOT=…` as in the brief service.
- `After=painforwisdom-daily-brief.service`, so a check waits for a run in progress. No `Requires=` or `Wants=` on it.
- `Restart=on-failure`, `RestartSec=10min`, `StartLimitBurst=3`, `StartLimitIntervalSec=2h`, `TimeoutStartSec=2min`.
- Do not rely on `network-online.target`. It does not exist for user units on this host (OBSERVED), so the retries cover a
  slow network.

The installer copies timers but does not enable them (CODE). Owner steps after the ship:

1. `systemctl --user enable --now painforwisdom-daily-brief-watchdog.timer`
2. Delete the commented `check_daily_brief_freshness.sh` line and its note with `crontab -e`.

The same order deletes the old script and its mentions in the docs.

**What `OnFailure=` adds.** The brief service gets `OnFailure=painforwisdom-unit-failed@%n.service`, a small template unit that
runs the watchdog with `--unit-failed %i` and names the unit, its result and the time.

- It adds a message within minutes when the job dies in a way in which it cannot report itself: killed, out of memory, over the
  90-minute limit, or broken before it starts.
- It does **not** see a failed publish (exit 0) or a job that never starts. So it is an extra, not a replacement.
- With systemd's default restart mode it fires on every failed attempt, up to three times a day (INFERRED from the manual and
  the journal). The program must therefore send at most one such message per unit per day.

### 5.6 A refused message must be an error

`telegram_io.sh send` must exit non-zero unless Telegram answers `"ok": true` with a message number. It must print only
Telegram's error code and description, never the token or the chat id. `pipeline/telegram.py` must log that line. The brief
job's own messages gain from this too.

`ask` shares the same function and will then exit 75 on a refusal, which `pipeline/hitl.py` already handles. The shell callers
in `extract_transcription.sh:178,297` and `shipit.sh:55` already ignore the exit code.

### 5.7 Who watches the watchdog

| Failure | Who notices |
|---|---|
| Telegram refuses its messages | The coach watchdog, through `undelivered: true` |
| It crashes | `OnFailure=` on its own service, and the coach watchdog |
| Its timer is off or was never enabled | The coach watchdog, and the brief job |
| Everything on the host is off | You, by the missing weekly message |

- Each full check must write `last_check` to the state file. A deferred check writes `last_deferred` instead.
- **The coach watchdog** (`services/coach/watchdog/runner.py`) is a separate service that is always on, with its own bot and
  its own chat. It must alert once a day when `last_check` is older than 26 h, or the state file is missing or unreadable,
  or `undelivered` has been true for 3 h. It must stay quiet in the first 3 h after boot.
- **The brief job** adds "Watchdog has not run since <date>" to its Telegram messages when `last_check` is older than 26 h.
- **Weekly sign of life:** on Monday at the 09:00 check it sends "Watchdog OK" with the two dates and any snoozed problem. No
  message on Monday means something is wrong.
- **Limit:** nothing on this host can warn you while the host is off. That would need an outside service, which is your decision.

### 5.8 Acceptance criteria

Tests use a temporary state root, a fixed clock and a fake `telegram_io.sh` or `curl`. None may use real credentials.

1. Published brief 3 h old, all files present: no message, exit 0, `last_check` updated.
2. Newest brief 26 h old, last run record `failed`: one alert with `no_brief`.
3. As 2, plus a new empty folder in `briefs/`: the same alert.
4. Row 3 h old with one file of 0 bytes: `empty_content`, and the row does not count as produced.
5. Row 3 h old with an empty `notebooklm_url`: `not_published`. Three rows with one empty: `partly_published`.
6. Newest record `empty_queue`, last brief 5 days old and published: one information message, none on the next 6 days, a
   reminder on day 7. If that brief is unpublished: also `not_published`.
7. Run log missing, unreadable, empty, or only bad lines: `log_unreadable` each time. One bad line among good ones: a normal
   result, and any message sent gives the number 1.
8. The same problem at 09:00 and 21:00: one message. The next day: one more. A second problem at 21:00: a message at once.
   All solved: one "recovered".
9. Telegram answers `"ok": false`: exit 1, `undelivered: true`, alert not recorded as sent. The next run sends it again, and
   after success the flag is cleared.
10. `telegram_io.sh send`, fake `curl`: exit 0 only with `"ok": true` and a message number. The output never contains the dummy
    token or chat id.
11. Boot 5 minutes ago, brief 40 h old, no run record since: "deferred", no message, `last_check` unchanged. Boot 2 h ago:
    alert.
12. `--snooze not_published --days 14`: silent for 14 days, then alerts. `no_brief` still alerts in between. 15 days is refused.
13. A run-log time one day in the future is ignored. A republished old brief does not count as produced.
14. `--dry-run` sends nothing and writes nothing.
15. `--unit-failed` twice on one day: one message.
16. No message contains a theme, title or URL when the run log contains dummy ones.
17. `systemd-analyze verify` accepts the new units, the timer has no `Requires=`, and the installer copies all three.
18. Coach watchdog: `last_check` 27 h old gives one alert per day; 5 h old gives none; missing file gives an alert; boot 1 h ago
    gives none.
19. On the host, once, with your approval: one real test message arrives in the chat, and
    `systemctl --user list-timers` shows the next check.
20. Monday 09:00 with no problem: one "Watchdog OK", also when a problem is snoozed, which it then names.
21. The brief job's message has the "Watchdog has not run" line when `last_check` is 27 h old, and not when it is 5 h old.

## 6. Recommended follow-up orders

First your login step from the summary. It needs no order and may fix publishing at once. Then, in this order:

**Order 1. Daily brief: show the real publish error**
Log both outputs of every failed `nlm` call, with private values removed. `source add` hides its reason in both outputs, so also
log the result of a login check after a failure, and say in the Telegram message whether a new login is needed.

**Order 2. Daily brief: pin and update the NotebookLM tool**
Read its changelog after 0.6.7, name one version in the repo and install that version at ship time.
Test that our code still understands its output, because the text formats may have changed.

**Order 3. Daily brief: command to publish kept briefs again**
By date, with a dry run, without duplicate uploads, writing the URL back to Notion and a `republished` row to the run log.
Then publish the 21 December briefs, and the 28 older ones if you want them.

**Order 4. Daily brief: watchdog on a systemd timer**
Build §5.1 to §5.6, the brief-job line and weekly message of §5.7, and all criteria except 18. Start after publishing works, or
snooze `not_published`.

**Order 5. Coach watchdog: check that the brief watchdog is alive**
Add the coach part of §5.7 with criterion 18. It is separate because the coach ships on its own path.

If the login step fixes publishing, orders 2 and 3 can swap places. If it does not, order 2 is the next attempt at a fix.

**Fit with the first report's two orders:**

- Its Order 1 also logs `nlm` output. Move that one line to order 1 here. The rest (fetch errors, rows that cannot be fetched,
  missing packages) stays as it is, does not depend on these orders and is just as urgent: without it no brief is
  *produced*, so there is nothing new to publish.
- Its Order 2 is **replaced** by order 4 here: a systemd timer instead of the cron line, and a new program instead of a changed
  script.

## What could not be checked

- **The state of the login, and so the cause.** Any `nlm` call with the real login could rewrite it. That is your step above.
- **The changelog of `nlm`.** The automated check on my commands refused the fetch twice, the second time after you had allowed
  that page. I did not try another way, so "outdated tool" stays an open candidate. Optional step for you: open
  `https://github.com/jacob-bd/notebooklm-mcp-cli/blob/main/CHANGELOG.md` and look for entries after 0.6.7 about login, session,
  notebook create or source add, dated around 2026-07-14. An entry that fits supports that candidate but does not
  prove it. The address comes from the tool's own package data; I have not opened it.
- **The error text of July to 11-29.** The journal starts on 11-30, and the reason would probably be missing there too.
- **Whether `.env` sets another `NLM_PROFILE`.** The file holds secrets and was not opened.
- **Whether the vault entries of the kept briefs still exist.** The vault was outside this task's limits.
- **Whether any Telegram message arrived** (§4).
- **The publish failure was not reproduced offline.** An automated check refused the trial run with a fake `nlm`, and the lead
  decided to skip it. The journal lines and the code show the same path.
