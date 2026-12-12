# Brief

## What it is

One monorepo (`ironforce365/painforwisdom`, **public**), three parts (kn-f7ffb135, `CLAUDE.md`):

1. **Content pipeline** `pipeline/`: a run video or transcript goes in; out come a blog post, a
   knowledge-base (vault) entry, Notion pages (blog, research tasks), a YouTube Short package and a
   Telegram summary. LangGraph DAG in `pipeline/graph.py`, driven by `pipeline/run.py` (`README.md`).
   Side jobs: daily research brief (`pipeline/summarize_daily/`) and research-task augmenter
   (`pipeline/scripts/augment_research_tasks.py`) (`OPERATIONS.md` §8).
2. **Pipeline console** `pipeline/ui/`: local web UI (FastAPI + plain JS, port 8820) to start runs,
   answer approvals, inspect steps and publish packages (`OPERATIONS.md` §9).
3. **Coach** `services/coach/`: Telegram-fronted endurance coach over the vault; Claude Agent SDK,
   docker compose (`services/coach/README.md`).

Related repos: vault `gonandrap/painforwisdom-kb` as submodule `obsidian-vault/` on branch `draft`
(`README.md`); blog site `ironforce365/painforwisdom-site`, **private**, Astro (kn-7a43af4e, kn-f9df8f33).
A second pipeline, session pipeline v2 (`pipeline/v2/`), runs each LLM call as an Agent SDK session; it
exists for A/B against v1 and is not the prod path (spec `2026-11-09-session-pipeline-v2.md` §1).

## Who uses it

- The owner: records runs, operates the console, reviews posts before publish (`OPERATIONS.md` §9).
- Blog readers at `https://blog.painforwisdom.com` (`config/publishing.json` `blog.url_template`, PR #163, merged only
  once the domain serves the site); `https://painforwisdom-site.pages.dev` serves the same build (preview/technical host).
- Coach pilot users, admitted by allowlist over Telegram (PR #72, `services/coach/README.md` Setup).

## Stage: product (confirmed by the user 2026-12-01)

Product, not prototype: the pipeline runs in prod from a tag-pinned folder and publishes publicly
(kn-4eb798b5); the coach has pilot users (PR #72). Not critical: one owner, no SLA; a failure costs a
missed post, not users' data. First assumed on wo-b41c2f32.

## How it is built

- Python 3.11, conda env `painforwisdom-poc` (`pip install -r pipeline/requirements.txt`); Whisper in a
  second env `painforwisdom` (`README.md` Setup).
- Models: `pipeline/runtime.py` `DEFAULT_MODEL=claude-sonnet-5-5`, `DEEP_MODEL=claude-opus-5-5`;
  coach agent pinned to `claude-sonnet-5`, effort `medium` since PR #87 (`services/coach/agent/service.py`);
  coach grounding judges and doctrine distillation stay on `claude-sonnet-4-6`.
- Billing: subscription OAuth first, API key fallback; billing mode recorded per run (`README.md`, PR #148).
- Stage prompts: `pipeline/agents/`, read by `pipeline/runtime.py:load_agent_prompt` (`CLAUDE.md`).
- Publishing core: `pipeline/publish/`, targets configured in `config/publishing.json`
  (blog `manual`, YouTube `manual`, WordPress `off`).

## How it is run

- Console (sandbox): `python -m pipeline.ui --profile sandbox --inbox <dir>`; prod is never the
  default (`OPERATIONS.md` §9).
- CLI: `python -m pipeline.run ...`, `--dry-run` keeps nothing outside `processed/<id>/` (`OPERATIONS.md` §1, §9).
- Profiles: `.env` (prod), `.env.sandbox` (duplicated Notion DBs, parallel vault) (`README.md`).
- One active run at a time; a second launch gets 409 (`OPERATIONS.md` §9).

## How it is tested

Reference is `.github/workflows/ci.yml`; commands in `CLAUDE.md` "Tests":
pipeline `python -m pytest tests -q -rs` (core / console / integration jobs), decision tree,
console Playwright `cd pipeline/ui/e2e && npm test` (100% coverage gate), coach
`PYTHONPATH=services/coach python -m pytest services/coach/tests -q`.
Site repo has its own tests (vitest with `@cloudflare/vitest-plugin`, kn-39dfb416).

## How it is deployed

- Pipeline: `pipeline/scripts/shipit.sh` tags `pipeline-vX.Y.Z` on `origin/main`, publishes a GitHub
  release, runs `deploy-live.sh` (moves the live checkout, reinstalls and restarts the console),
  notifies Telegram. Gated as a release (kn-68429a8a, `OPERATIONS.md` §9).
- Coach: `/coach-ship-it` skill, `services/coach/scripts/ship-it.sh`: `release/X.Y.Z` branch, `vX.Y.Z`
  tag, `deploy-live.sh` (kn-e1b49f3a).
- Both lines move the same live checkout, so a coach ship also moves pipeline code (`OPERATIONS.md` §9).
- Deploys refuse while a prod run is active (`OPERATIONS.md` §9).
- Blog: the pipeline `git push`es a post to the site repo; Cloudflare Pages builds it, live ~30 s later
  (kn-4eb798b5).

## Where production lives

- Code: `~/workspace/painforwisdom-live`, tag-pinned; latest tags `pipeline-v0.1.19` (2026-12-07,
  commit `2b17382`, pinned below the head of main with `--base`), coach `v0.1.18` (2026-12-02, also put PR #161
  live) (`git tag`).
- State (`.env`, books, briefs, reports): dev folder via `PAINFORWISDOM_STATE_ROOT` (kn-48b287e3).
- Prod runs: `processed/` of the live checkout (`OPERATIONS.md` §9).
- Services (systemd `--user`): `painforwisdom-console.service`, daily-brief and augment-research
  units (`OPERATIONS.md` §8, §9). Coach: docker compose stack on the same host (`services/coach/README.md`).
- Blog: Cloudflare Pages project `painforwisdom-site`, branch `main`, custom domain `blog.painforwisdom.com`
  (attached before PR #163 merged; on 2026-12-04 it still 302'd to WordPress.com, see `not-verified.md`;
  spec `2026-11-19-blog-engage.md` §1 predates it). Read a failed build: kn-f3313809.
