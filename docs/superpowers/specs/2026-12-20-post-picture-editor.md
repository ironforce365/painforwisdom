# Post picture: face-aware default and console editor (2026-12-20)

Feature order `fo-60c1b890`. The blog post's picture is one frame of the run video, cropped
to 1200x630. Today the crop can miss the owner's face. This spec keeps the uncropped candidate
frames per run, makes the automatic crop face-aware, and adds an editor to the console publish
panel so the operator can pick another frame and recenter before publishing.

Sections 2 to 6 are one work order each. Section 1 is reference. Shared contracts live in the
Agent profile, which every work order receives.

## 1. Root cause (reference; no work order)

- `pipeline/image_extractor.py:pick_and_resize_best` samples 10 frames evenly in the middle
  40% of the video (`sample_candidate_timestamps`, centre 0.5, spread 0.2).
- Each frame is scored by `_score_components`: Laplacian variance (focus) times a brightness
  term. Nothing looks at faces. The highest score wins.
- `_center_crop_resize` cuts the largest 1200:630 rectangle from the exact centre. On a portrait
  frame (e.g. 1080x1920) that is a 1080x567 band from y=676 to y=1243: the middle 30% of the
  height. A face in the upper third (y < 640) is entirely outside it; what remains is neck and
  chest. This is the "uncommon-among-uncommon" symptom.
- Candidates are written to a `tempfile.TemporaryDirectory` and deleted, so nothing uncropped
  survives to recenter from.
- The node `pipeline/nodes/extract_image.py` writes `run_dir/wordpress-draft/featured.jpg`.
  `pipeline/nodes/wordpress_draft.py:_blog_package` and `pipeline/ui/publish.py:_blog_package`
  put it into the blog package as asset `{"role": "featured_image", "path": ...}`;
  `pipeline/publish/blog.py:publish` copies it to the site as `public/images/<slug><suffix>`.

## 2. Framing library

New pure module `pipeline/framing.py`. No ffmpeg, no run folders, no package code. Owns the
detector choice and the crop arithmetic; everything else calls it.

**Detector.** OpenCV Haar cascades shipped inside `opencv-python-headless` (already in
`pipeline/requirements.txt`): `cv2.data.haarcascades + "haarcascade_frontalface_default.xml"`,
then `haarcascade_profileface.xml` (and the profile cascade on the horizontally flipped image)
when frontal finds nothing. No new package, no file to vendor, no download at run time.
Detection runs on a grey copy downscaled so the long edge is at most 640 px; boxes are scaled
back to frame pixels. Minimum face size: 6% of the frame's short edge. When several faces are
found, the largest wins. Cascades are loaded once per process (module-level cache).
Why Haar over YuNet (`cv2.FaceDetectorYN`): YuNet is more accurate but needs an ONNX model
committed to the repo; Haar needs nothing and the editor covers its misses. A miss is never
worse than today: it falls back to the centre crop.

**Functions** (names are the contract, see Agent profile):
- `detect_face(image: np.ndarray) -> Optional[Rect]` — largest face box in frame pixels, or None.
- `max_rect(frame_w, frame_h) -> Rect` — largest 1200:630 rectangle inside the frame (zoom 1),
  centred.
- `min_width(frame_w, frame_h) -> int` — smallest allowed rectangle width:
  `max(400, ceil(max_rect.w / 4))`, capped at `max_rect.w`. So zoom is limited to 4x and the
  output is never upscaled more than 3x from a 400 px crop.
- `rect_for(frame_w, frame_h, width, cx, cy) -> Rect` — a rectangle of the given width (clamped
  to `[min_width, max_rect.w]`), height `round(width * 630 / 1200)`, centred on (cx, cy) then
  shifted, never shrunk, to lie fully inside the frame. Integer pixels.
- `clamp_rect(frame_w, frame_h, rect) -> Rect` — `rect_for` applied to an arbitrary rect's
  width and centre. `valid_rect(frame_w, frame_h, rect) -> bool` — True only when the rect is
  inside, within the width bounds, and its height equals `round(w * 630 / 1200)`.
- `auto_rect(frame_w, frame_h, face: Optional[Rect]) -> Rect` — no face: `max_rect` (today's
  centre crop, byte-for-byte the same window as `_center_crop_resize`). Face: full width
  (`max_rect.w`), horizontally centred on the face, vertically placed so the face centre sits at
  40% of the rect height (headroom), then clamped.
- `render(src: Path, rect: Rect, dst: Path) -> Path` — crop, resize to 1200x630 with
  `INTER_AREA` (or `INTER_CUBIC` when upscaling), write JPEG quality 88 to a temp file in
  `dst.parent` and `os.replace` it onto `dst`. Raises `ValueError` on an invalid rect.

**Tests** (`tests/test_framing.py`, core job, no ffmpeg): edges of the arithmetic (rect at each
frame edge is clamped inside; width below the minimum is raised; width above `max_rect` is
lowered; aspect kept to the rounding rule on landscape, portrait and square frames; frames
smaller than 1200x630), `auto_rect` with no face equals the window `_center_crop_resize` itself
cuts (compare against that function's output, not against `max_rect`), `auto_rect` with
a face near the top edge contains the whole face box, `render` output is 1200x630 and atomic,
`detect_face` returns None on a synthetic face-free image and a box on the face fixture
(see Agent profile, "Face fixture"). This section commits the face fixture and its licence note;
later sections reuse it. `tests/test_image_extractor.py` keeps passing.

## 3. Candidate frames per run and the face-aware default

Changes `pipeline/image_extractor.py` and `pipeline/nodes/extract_image.py`; uses section 2.

**Storage.** `pick_and_resize_best` keeps its candidates in `run_dir/wordpress-draft/frames/`
instead of a temp dir: `frame_00.jpg` … `frame_09.jpg` and `frames.json` (schema in the Agent
profile). Bound: at most 10 frames (the existing `samples`); each frame is stored scaled so its
short edge is at most 1080 px (never upscaled); JPEG quality 90. Expected cost 3 to 6 MB per run
for 1080p input; the test asserts count, dimensions and that the folder is under 8 MB for the
fixture. A re-run of the node replaces the folder (write to `frames.tmp/`, then swap), so stale
frames never mix with new ones.

**Choice.** Score as today. Each candidate also gets `detect_face`. If any candidate has a face,
the chosen one is the highest-scoring candidate WITH a face; otherwise the highest-scoring one.
`featured.jpg` is `framing.render(chosen frame, auto_rect(...))`. The stored frame is the source
of the render, so the console can reproduce the automatic picture exactly.

**Re-extraction.** Public `ensure_candidates(run_dir: Path, video: Optional[Path]) -> dict | str`
in `pipeline/image_extractor.py` (contract in the Agent profile). If `frames.json` exists and
every listed file is present, return it unchanged. Else, if the video is a file, extract and
store candidates exactly as above with `"source": "reextracted"`, WITHOUT touching
`featured.jpg` or any package, and return the manifest. Else return the reason string. Reasons:
`"this run has no video"` (video is None), `"the run's video <name> no longer exists"`,
`"frames could not be extracted: <error>"` (ffmpeg missing or every frame failed).

**Telemetry.** The `extract-image` metric gains `face_found` (bool), `frames_bytes` (int) and
keeps `duration_s`. Measure the detection overhead on the fixture and on a 1080p clip and write
it in the PR body.

**Tests.** `tests/test_image_extractor_frames.py`, marked `pytestmark = pytest.mark.integration`
(ffmpeg): the portrait acceptance test (build a 1080x1920, ~6 s video with ffmpeg from the face
fixture placed in the upper third over a synthetic background; assert the OLD centre window
`max_rect` misses the face box and the NEW `featured.jpg` region contains it); storage bounds;
face preferred over a sharper face-free frame (stub `detect_face` per frame); no-face fallback
equals the centre crop; a second run of the node leaves no stale frames (`frames.tmp/` swap);
the metric carries `face_found` and `frames_bytes`; `ensure_candidates` on an old run with video
(re-extracts, `featured.jpg` bytes and package JSON bytes unchanged), with existing frames (no
ffmpeg call), with a missing video, with no video, and with extraction failing (each reason
string). `pick_and_resize_best`'s return tuple and its callers stay compatible.
Save the before and after JPEGs of the acceptance video to `docs/screenshots/post-picture/`
(`portrait-before.jpg`, `portrait-after.jpg`) for section 6.

## 4. Picture edit API

Changes `pipeline/ui/publish.py`, `pipeline/ui/routes_publish.py`, `pipeline/publish/package.py`
(`kept_on_replay` only) and `pipeline/ui/fake_runner.py`. Uses `framing` (section 2) and calls
`image_extractor.ensure_candidates` (section 3) by its contract; tests monkeypatch it and write
their own `frames/` fixtures, so this section does not wait for section 3's code.

**Blog only.** The editor applies to the `blog` target. Other targets' `featured_image` assets
are untouched; a `featured_image` edit on any other target is refused with 400.

**Read candidates.** `GET /api/runs/{run_id}/publish/blog/frames` returns one of:
- `{"state": "ready", "frames": <manifest>, "current": <edit or null>}`, with each candidate
  carrying `url` (the file route below);
- `{"state": "extracting"}` while a re-extraction runs in a background thread (one per run,
  guarded like the existing asset-preview conversion in `pipeline/ui/preview.py`); the client
  polls;
- `{"state": "unavailable", "reason": "<ensure_candidates reason>"}`.
The video is found with `publish._input_video`. Re-extraction never starts for a run that is
active (`runs.ACTIVE`).
`GET /api/runs/{run_id}/publish/blog/frames/{file}` serves a candidate JPEG; `file` must be a
name listed in the manifest (no path from the client reaches the filesystem otherwise).

**Save.** `SaveBody` gains optional `image`: `{"frame": "<file>", "rect": Rect}` or
`{"automatic": true}`. `publish.save` takes it as a new keyword argument and handles it inside
the existing flow: all existing refusals first (unknown run, missing version, run active,
`published` gives the existing already-published 409, busy, field errors, lock), then
`_same_version` under the lock (stale form: 409, nothing written: no image, no package), then:
- edit: frame must be in the manifest, rect must pass `framing.valid_rect` for that frame's size
  (else 400, nothing written); `framing.render` to `run_dir/wordpress-draft/featured-edited.jpg`;
  the asset becomes `{"role": "featured_image", "path": "<abs path of featured-edited.jpg>",
  "edit": {"frame", "timestamp_s", "rect"}}`;
- automatic: the asset goes back to the automatic `featured.*` file (as `_blog_package` picks it),
  with no `edit` key. `featured-edited.jpg` may stay on disk; nothing points at it.
Fields and image are written by one `package.write`, so one save gives one new `version`.
Never write `featured-edited.jpg` before the version check.

**Replay.** `package.kept_on_replay` keeps an existing `featured_image` asset that has an `edit`
key while its file exists (generic: any target, any node); otherwise assets come from `fresh` as
today. A replay of `extract_image` rebuilds `frames/` but must not lose a saved edit, which is
why the edited file lives outside `frames/`.

**Published posts.** Editing applies before publish only. A `published` package refuses any save,
image or not (existing 409). To change a live post's picture the operator unpublishes, edits and
publishes again; nothing pushes a picture on its own. `unpublished` packages accept edits. The
edited file is always `.jpg`, so `blog.unpublish`'s `<slug><suffix>` stays right.

**Fake runner.** `pipeline/ui/fake_runner.py`'s `extract_image` stage also writes synthetic
candidate frames (generated with numpy/OpenCV: gradients and shapes, no faces, no person) and a
valid `frames.json`, so the console browser job (no ffmpeg) has something to edit.

Call it as `image_extractor.ensure_candidates(...)` (module attribute, looked up at call time),
never `from ... import ensure_candidates`, so this section can land before or after section 3.

**Tests** (`tests/test_ui_publish_picture.py`, console job, no ffmpeg, `ensure_candidates`
monkeypatched): frames ready / extracting / unavailable (no video, missing video); active run
starts no re-extraction; file route refuses an unlisted name; save with edit renders, records and
bumps `version` once; save with `automatic` reverts; stale version refused with nothing written
(`featured-edited.jpg` bytes and package JSON bytes identical); invalid rect and unknown frame
refused; `published` refused (and `blog.publish` never called by a save), `unpublished`
accepted; non-blog target refused; `kept_on_replay` keeps an edit while its file exists, drops it
when the file is gone, and its existing fields/mode/status merge is unchanged; the fake runner's
`frames.json` passes `framing.valid_rect` for every frame. `tests/test_ui_publish_version.py`
keeps passing and the 400/409 order in `save` is unchanged.

## 5. Picture editor in the publish panel

Changes `pipeline/ui/static/js/output/` (new module `crop.js`, a thin hook in `publish.js`),
`pipeline/ui/static/js/api.js` (new calls), one new CSS file, and `pipeline/ui/e2e/`. Uses the
section 4 API only.

**Where.** In the blog card of the publish panel, the `featured_image` asset figure gets an
"Edit picture" control. It opens an inline editor (not a modal):
- a strip of candidate thumbnails (`data-testid="frame-<file>"`), the chosen/current one marked
  by shape and colour, each with its timestamp;
- the selected frame shown whole with a crop rectangle fixed to 1200:630; drag moves it, a zoom
  slider and the mouse wheel resize it about its centre; the rectangle is clamped inside the
  frame and to the minimum width with the same rules as `pipeline/framing.py` (re-implemented in
  JS; the server re-validates);
- a live preview at 1200:630 (canvas or CSS background crop) next to it;
- "Use automatic picture" resets to automatic.
Picking a candidate starts from that candidate's `auto_rect`. Rect coordinates are in stored
frame pixels, converted from display pixels.

**Saving.** The editor does not save on its own. It stages `image` into the form: `dirty()` sees
it, and the existing Save sends `{fields, version, image}`. A stale form gets the existing 409
conflict UI. After save the asset image URL carries `?v=<version>` so the browser shows the new
file. On reload the editor opens on the saved frame and rect (`current` from the frames route).

**States.** `extracting`: a spinner and polling, as the asset preview does. `unavailable`: the
editor shows the server's reason and no controls (`data-testid="picture-unavailable"`).
`published`: no edit control; a note says to unpublish to change the picture.

**Tests** (`pipeline/ui/e2e/tests/picture.spec.js`): choose another frame, drag, zoom, save,
reload and assert the saved frame and rect values are restored; the picture URL carries `?v=`;
drag to a frame corner at minimum width and save without a 400 (JS clamp matches `framing.py`);
go back to automatic and save; unavailable state; extracting state
(drive it with `page.route` on the frames API, since the browser job has no ffmpeg); published
state hides editing; stale save shows the conflict. `cd pipeline/ui/e2e && npm test` passes with
the 100% gate. Screenshots under `docs/screenshots/pipeline-console/`: `picture-candidates.png`,
`picture-crop.png`, `picture-saved.png`.

## 6. Diagnosis, decisions and operator docs

Docs only, plus reading. Uses sections 2 to 5 as merged.

- **Diagnosis** of the "uncommon-among-uncommon" post: from the code (section 1) and, if the
  run folder for that post is readable, its `extract-image` metric and the published picture;
  never re-run anything on `prod`. Read-only. On the `sandbox` profile only, the comparable
  portrait video is the section 3 acceptance fixture. Write the explanation and embed
  `docs/screenshots/post-picture/portrait-before.jpg` and `portrait-after.jpg` in
  `docs/os/decisions.md`'s entry or the PR text.
- `docs/os/decisions.md`: three dated entries with why and source: the face detector (Haar,
  section 2); what is stored per run and its bound (section 3); the published-post rule
  (section 4, "Published posts"), citing the tests that prove it in
  `tests/test_ui_publish_picture.py` and `pipeline/ui/e2e/tests/picture.spec.js`.
- If the bad post's run folder cannot be read, say so in `docs/os/not-verified.md` and give the
  diagnosis from the code alone.
- `docs/os/not-verified.md`: after the ship, on a real prod run: a face-aware automatic picture
  on a portrait and a landscape video; disk use of `frames/`; extract-image run-time change; an
  edit saved and published lands as `public/images/<slug>.jpg`; an old run re-extracts.
- `OPERATIONS.md` section 9 "Publishing": how to use the editor, what each state means, how to
  change a live post's picture (unpublish, edit, publish).
- The feature's final PR text: screenshots of the editor and the before/after, the face fixture
  photo with its source and licence, and the line "needs a pipeline ship". The user must see the
  chosen fixture photo before the PR merges: ask the client to confirm it and wait for the answer.

## Agent profile

You are a worker on painforwisdom's content pipeline (`pipeline/`, plain Python, conda env
`painforwisdom-poc`, interpreter `/home/gonzalo/miniconda3/envs/painforwisdom-poc/bin/python`
where it exists) and its local console (`pipeline/ui/`, FastAPI plus plain ES2022 JS modules,
no build step). You implement exactly one section of the spec
`docs/superpowers/specs/2026-12-20-post-picture-editor.md`; other sections are built by other
workers in parallel or after you. Do your section fully and nothing else.

### What the feature is
The blog post picture is a 1200x630 crop of one frame of the run video. This feature keeps the
uncropped candidate frames per run, makes the automatic crop face-aware, and lets the operator
choose a frame and recenter the crop in the console's publish panel before publishing.

### Contracts (shared; change one only in the section that owns it)
- `Rect` = dict `{"x": int, "y": int, "w": int, "h": int}` in stored-frame pixels,
  `h == round(w * 630 / 1200)`, fully inside the frame, `w >= framing.min_width(...)`.
  Owned by section 2 (`pipeline/framing.py`): `detect_face`, `max_rect`, `min_width`, `rect_for`,
  `clamp_rect`, `valid_rect`, `auto_rect`, `render`.
- `run_dir/wordpress-draft/frames/frames.json` (owned by section 3):
  `{"schema": 1, "source": "pipeline" | "reextracted", "detector": "haar-opencv",
  "chosen": "frame_03.jpg", "frames": [{"file": "frame_00.jpg", "timestamp_s": float,
  "score": float, "focus": float, "brightness_term": float, "width": int, "height": int,
  "face": Rect | null, "auto_rect": Rect}]}`. At most 10 frames, short edge at most 1080,
  JPEG quality 90.
- `pipeline.image_extractor.ensure_candidates(run_dir: Path, video: Optional[Path]) -> dict | str`
  (owned by section 3): the manifest above, or a human-readable reason editing is unavailable.
  Never touches `featured.*` or any package.
- Edited picture (owned by section 4): `run_dir/wordpress-draft/featured-edited.jpg`, always
  `.jpg`; asset `{"role": "featured_image", "path": <abs>, "edit": {"frame", "timestamp_s",
  "rect"}}`. Automatic picture: `featured.*`, asset without `edit`.
- API (owned by section 4): `GET /api/runs/{id}/publish/blog/frames`,
  `GET /api/runs/{id}/publish/blog/frames/{file}`, and the existing
  `PUT /api/runs/{id}/publish/{target}` with optional `image: {"frame", "rect"} | {"automatic": true}`.

### Codebase you are in
- `pipeline/ui/publish.py` is the console's publish logic. `version(pkg)` is a hash of the stored
  package; `save()` refuses a missing version (400) and a stale one (409) via `_need_version` and
  `_same_version` under `package.acquire_lock` (PRs #211, #244). Never weaken that check.
- `pipeline/publish/package.py` holds package read/write/lock and `kept_on_replay`, which is
  shared by the wordpress_draft, extract and youtube nodes.
- `pipeline/publish/blog.py` publishes to the site; do not change it (it is the transport).
- The publish panel's JS is `pipeline/ui/static/js/output/publish.js`; `formSig` hashes
  `fields, field_specs, assets, readonly`, so any asset change re-renders the form.
- Tests: `python -m pytest tests -q -rs` from repo root. CI splits core, console (`tests/test_ui_*`,
  `test_console_*`, `test_node_result*`) and integration. Core and console jobs have NO ffmpeg;
  a test that runs ffmpeg or a subprocess sets `pytestmark = pytest.mark.integration`. The
  console browser job (`cd pipeline/ui/e2e && npm test`, with
  `PYTHON=/home/gonzalo/miniconda3/envs/painforwisdom-poc/bin/python` locally) has NO ffmpeg either.

### Face fixture
The public repo must never contain real footage or pictures of the owner, and no real person in
screenshots. Tests that need a detectable face use ONE small committed licence-free portrait of a
person who is not the owner, under `tests/fixtures/` (public domain or CC0; source URL and licence
written in `tests/fixtures/README.md` next to it), used only in Python tests and the before/after
images (approved by the client's delegate, Q5773). Everything else is synthetic. If no such image can be
obtained, stop and ask the client before inventing a substitute. The console e2e fixtures and
screenshots use synthetic frames only (no face).

### Conventions
- Small typed pure functions; standard library and the existing deps (OpenCV, numpy). No new
  runtime dependency.
- JS: plain modules, buttons are `<button>`, `data-testid` on everything a test touches, colour
  never the only state signal. Each feature module has its own CSS file; touch `publish.js` only
  for the hook.
- Browser coverage gate is 100% lines, functions and branches for every file in
  `pipeline/ui/static/js/`; no ignore comments; delete unreachable code. Wait on `expect(...)`,
  never `waitForTimeout`. Monocart keeps only the last load of a script per page, so exercise
  branches after any `page.reload()`. The gate throws on any partial run, so run the whole suite.
- A PR that changes a rendered surface carries screenshots committed under `docs/screenshots/`.
- Any choice the spec did not settle gets a dated line in `docs/os/decisions.md`.
- PR body: the exact test commands and their tail output.

### Traps
- Render an edited picture only AFTER the version check, inside the lock, to a temp file then
  `os.replace`; a refused save must leave both the image and the package untouched.
- `version()` hashes package JSON, not image bytes: the asset's `edit` metadata is what makes an
  edit change the version.
- The asset URL is the same across edits: add `?v=<version>` or the browser shows the cached image.
- `publish.py` picks the automatic picture with `glob("featured.*")`; `featured-edited.jpg` must
  not match it (it does not; keep that name).
- Never trust a path from the client: candidate files are looked up by name in the manifest.

### Never
- Never touch `services/coach/`, writer or validator prompts (`pipeline/agents/`), the site repo,
  `pipeline/publish/blog.py`'s transport, the YouTube Short path, or `obsidian-vault/`.
- Never run the pipeline with `--profile prod`, `shipit.sh`, `ship-it.sh` or `deploy-live.sh`;
  never touch the live checkout.
- Never change a published package or push a picture outside a normal publish.
- Never add a cloud or paid vision service, filters, colour changes, overlays, non-frame uploads
  or another aspect ratio.
