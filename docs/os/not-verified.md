# Not verified in production

Claims the docs or code make, with no record (PR body, `jarvis learn` entry) of a check against prod.
Snapshot 2026-11-30. When you verify one, move it into a `jarvis learn` entry and delete the line.

## Pipeline

- **Daily brief produces briefs again.** It wrote 0 briefs from 2026-11-03 (split STATE_ROOT,
  kn-d7a7d3ed); PR #136 rerooted the paths (kn-1d1a520e). No record of a prod brief since.
  Check: `journalctl --user -u painforwisdom-daily-brief.service` and `$STATE_ROOT/briefs/`.
- **Daily-brief and augment-research timers are enabled.** The installer never enables timers
  (kn-48b287e3); `OPERATIONS.md` §8 describes a daily 06:00 schedule.
  Check: `systemctl --user list-timers`.
- **Unpublish works from the prod console.** PR #156 proved it on its branch against the live site;
  the change is in no `pipeline-v*` tag yet, so prod console lacks it.
- **YouTube refresh token survives past 7 days.** `README.md` says set the consent screen to
  "In production"; a prod publish already hit `invalid_grant` once (kn-cae8863a). No later record.
- **Scheduled YouTube publish (`publishAt`)** in `OPERATIONS.md` §9: no prod publish with
  "Publish on" set is recorded.
- **Console costs (`≈`)** come from `config/pricing.json` as API-equivalent (`OPERATIONS.md` §9);
  never reconciled against real billing.
- **Session pipeline v2** has run only in sandbox, dry run and A/B (kn-819cf3ec, kn-4bd8169d);
  A/B results sit in a `/tmp` file that is not durable (kn-a44a908e).

## Blog

- **Comments, hearts, moderation, build-failure alert.** Built in the site repo under
  fo-f7e5e389; go-live order wo-d59ad8fb has not run.
- **Every migrated WordPress post renders and links resolve on the live site.**
  `npm run check-links` verifies a local build (kn-7a43af4e). Since site PR 11 (2026-12-02) unknown
  paths answer 404, so a status probe of each url can now tell; no such sweep is recorded.

## Coach

- **Turn latency under 30 s** (PR #87 title). Last recorded measurement: 81 s cold / ~69 s warm,
  2026-07-04, before that PR (kn-91eb26ee).
- **Which model prod runs.** Prod set no model, so the CLI default ran (kn-91eb26ee); the pin sits in
  open PR #78 (bl-89f83eb6).

## Docs known stale (code is the truth)

- `README.md` line 3 says posts go to WordPress; WordPress is `off` in `config/publishing.json` (PR #150).
- `README.md` line 5 says Sonnet 4.6 by default; `pipeline/runtime.py` pins `claude-sonnet-5-5`
  (kn-025b2cec).
- `README.md` topology omits newer nodes (kn-f7ffb135); `OPERATIONS.md` §9 "Publishing" has the current one.
- Spec `2026-11-18-own-blog-design.md` §2 diagram calls the site repo public and §6 names the
  `gonandrap` owner; it is `ironforce365`, private (spec `2026-11-19-blog-engage.md` §1, kn-f9df8f33).
