---
type: Jarvis Order Playbook
title: Blog site
description: Work in the private site repo, Cloudflare Pages or the engage Worker. Not this monorepo, which is public.
tags: [blog, site]
jarvis_rank: 10
jarvis_match: [blog site, site repo, painforwisdom-site, engage, cloudflare, turnstile, astro, d1, privacy page, 404 page]
---
# Blog site

1. Spec: `docs/superpowers/specs/2026-11-19-blog-engage.md` §1 (repo, host, scope); parent `2026-11-18-own-blog-design.md` by section.
2. The site repo is private; never push site code into this public monorepo (kn-f9df8f33). Clone it under `<worktree>/.claude/tmp/` (kn-a71ebd82); its PR goes there.
3. Local build on this host needs the wasm compiler binding (kn-7a43af4e, kn-95953094); tests: kn-39dfb416.
4. Verify on the live site by page text, never status code: Pages answers 200 for any path (kn-4eb798b5); send a User-Agent (kn-a750e6b5).
5. Failed Pages build: read its log through the API (kn-f3313809). The review panel cannot read site PRs (kn-7788e6f7).
6. The pipeline side of publishing is `pipeline/publish/blog.py`, not this playbook: see [Bug fix](/playbooks/bugfix.md).
