---
okf_version: "0.2"
---
# painforwisdom knowledge map

Project memory for leads and workers. Read top-down and stop once you know enough:
this index, then one playbook, then only what it names. Pages point at deeper
sources (specs, `OPERATIONS.md`, `jarvis learn` entries) rather than copying them.
Links are bundle-relative (`/` = `docs/os/`). Snapshot taken 2026-11-30.

## Work queue: not in git

- Open work: `pilot list painforwisdom`.
- What waits on the user: `pilot yourmove`.
- Lead session and its agents: `claude --agent lead` from the repo root; definitions in `.claude/agents/`.

## Project state

- [Brief](/brief.md): what the product is, who uses it, stage, build/run/test/deploy, where prod lives.
- [Decisions](/decisions.md): dated decision log, newest first, each with its source.
- [Not verified](/not-verified.md): claims nobody has checked in production.

## Order playbooks: what each kind of order loads

Jarvis OS puts one of these into each worker brief (`jarvis_rank` order, first match wins).

- [Blog site](/playbooks/blog-site.md): work in the private site repo, Cloudflare Pages, engage Worker.
- [Release](/playbooks/release.md): ship the pipeline (`shipit.sh`) or the coach (`/coach-ship-it`).
- [Bug fix](/playbooks/bugfix.md): one defect in pipeline, console or coach.
- [Feature](/playbooks/feature.md): a spec section or new capability; feature-order children land here.
- [General change](/playbooks/general.md): anything the others do not match.

## Deeper sources (not copied here)

- Repo pointers: `CLAUDE.md`. Setup: `README.md` (partly stale, see [Not verified](/not-verified.md)). Commands: `OPERATIONS.md`.
- Coach: `services/coach/README.md`, `services/coach/RELEASE.md`.
- Designs: `docs/superpowers/specs/` (navigate with `jarvis spec toc` / `jarvis spec section`).
- Knowledge base: `jarvis learn search "<term>" --project painforwisdom`.
