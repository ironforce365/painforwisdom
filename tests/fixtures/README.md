# Smoke-test fixtures

Each transcript below exercises a distinct branch of the LangGraph pipeline.
Drive any of them through `tests/smoke_pipeline.sh` by overriding
`SMOKE_FIXTURE`:

```bash
SMOKE_FIXTURE=tests/fixtures/transcript_2026-04-17-strong-existing-themes.txt \
  bash tests/smoke_pipeline.sh
```

| Fixture | Expected `Content Quality` | Expected kb-curator path | What it exercises |
|---------|----------------------------|--------------------------|-------------------|
| `transcript_2026-04-14.txt`                          | Strong   | `NEEDS_APPROVAL_THEME` (new theme) → `PROCEED` after auto-approve | Theme-approval HITL round-trip; `--auto-approve` resume; full graph end-to-end. |
| `transcript_2026-04-15-flagged.txt`                  | Flagged  | `PROCEED` with `pattern-manifestation` auto-attached (no HITL per kb-curator rules) | `Flagged` quality classification; auto-attached pattern-manifestation theme bypasses approval. |
| `transcript_2026-04-16-weak.txt`                     | Weak     | `PROCEED` (entry created, but flagged for thinness) | `Weak` quality classification; pipeline still produces blog post + research. |
| `transcript_2026-04-17-strong-existing-themes.txt`   | Strong   | `PROCEED` directly — only existing themes/frameworks (`deliberate-discomfort`, `cookie-jar-types`, `body-literacy`) | Fastest happy path; no HITL interrupts; validates theme/framework reuse without approval round-trip. |

> Reset the sandbox between runs: `bash tests/sandbox_reset.sh`.
> Reverts the vault worktree and archives all pages in the sandbox Notion DBs.

## Face photo

`face_portrait.jpg` (1024x1280, 125 KB) is the one real face in the test fixtures, for tests that
need a face the detector finds (`tests/test_framing.py`). Python tests and the before/after images
in `docs/screenshots/post-picture/` only; everything else uses synthetic frames.

- Subject: NASA astronaut Mae C. Jemison, official STS-47 portrait, July 1992, NASA ID S92-40463.
- Source page: <https://images.nasa.gov/details/S92-40463>
- File, unmodified: <https://images-assets.nasa.gov/image/S92-40463/S92-40463~medium.jpg>
- Licence: public domain in the United States, a work of the US government (NASA). NASA's rule:
  <https://www.nasa.gov/nasa-brand-center/images-and-media/> (NASA content is generally not subject to
  copyright; third-party material is marked as such, and this image carries no such mark).
  Wikimedia Commons also lists it as public domain:
  <https://commons.wikimedia.org/wiki/File:Mae_Carol_Jemison.jpg>.
- Credit: NASA. No endorsement by NASA or by the person shown is implied.
