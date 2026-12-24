// The blog picture editor in the publish panel (spec 2026-12-20-post-picture-editor section 5).
// The frames are the fake runner's synthetic ones: 1080x1920, four of them, frame_01.jpg chosen by the run.
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { test, expect, freshServerState, PROCESSED } from '../fixtures.js';

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../../..');
const RUN = 'fx-unpackaged';
const DRAFT = path.join(PROCESSED, RUN, 'langgraph', 'wordpress-draft');
const PACKAGE = path.join(PROCESSED, RUN, 'langgraph', 'blog-publish', 'package.json');
const RECORD = path.join(PROCESSED, RUN, 'langgraph', 'run.json');
const FRAMES_API = `**/api/runs/${RUN}/publish/blog/frames`;
const BLOG_API = `**/api/runs/${RUN}/publish/blog`;
const AUTO = { x: 0, y: 676, w: 1080, h: 567 };

const python = (code, ...args) => execFileSync(process.env.PYTHON || 'python', ['-c', code, ...args], { cwd: REPO, encoding: 'utf8' });
/** What a finished run leaves: its candidate frames and the automatic picture cut from the chosen one. */
const seedFrames = () => python(`
import sys
from pathlib import Path
from pipeline import framing
from pipeline.ui.fake_runner import write_frames
draft = Path(sys.argv[1])
write_frames(draft / "frames")
(draft / "featured.png").unlink()
framing.render(draft / "frames" / "frame_01.jpg", ${JSON.stringify(AUTO)}, draft / "featured.jpg")
`, DRAFT);
const editJson = (file, patch) => {
  const data = JSON.parse(fs.readFileSync(file, 'utf8'));
  patch(data);
  fs.writeFileSync(file, JSON.stringify(data));
};
const picture = () => JSON.parse(fs.readFileSync(PACKAGE, 'utf8')).assets.find((a) => a.role === 'featured_image');

const at = (page, id) => page.getByTestId(id);
const thumb = (page, n) => at(page, `frame-frame_0${n}.jpg`);
const save = (page) => at(page, 'save-blog');
const saved = async (page) => {
  await save(page).click();
  await expect(at(page, 'publish-notice-blog')).toHaveText('Saved');
  await expect(save(page)).toBeDisabled();
};
const openSite = async (page) => {
  await page.goto('about:blank');
  await page.goto(`/#/runs/${RUN}/output`);
  await at(page, 'output-nav-site').click();
};
const prepare = async (page) => {
  await openSite(page);
  await at(page, 'prepare-blog').click();
  await expect(at(page, 'picture-edit')).toBeVisible();
};
/** The editor open on the run's frames. */
const edit = async (page) => {
  await prepare(page);
  await at(page, 'picture-edit').click();
  await expect(at(page, 'picture-rect')).toBeVisible();
  await imageReady(at(page, 'picture-whole'));
};
const imageReady = (img) => expect.poll(() => img.evaluate((n) => n.complete && n.naturalWidth)).toBeGreaterThan(0);
const rectOf = async (page) => {
  const [x, y, w, h] = (await at(page, 'picture-rect').textContent()).split(': ')[1].match(/\d+/g).map(Number);
  return { x, y, w, h };
};
const rectText = (r) => `x ${r.x}, y ${r.y}, ${r.w} × ${r.h} px`;
/** Drag the crop by display pixels. */
const drag = async (page, dx, dy, options) => {
  await at(page, 'picture-stage').scrollIntoViewIfNeeded();
  const b = await at(page, 'picture-box').boundingBox();
  const [x, y] = [b.x + b.width / 2, b.y + b.height / 2];
  await page.mouse.move(x, y);
  await page.mouse.down(options);
  await page.mouse.move(x + dx / 2, y + dy / 2);
  await page.mouse.move(x + dx, y + dy);
  await page.mouse.up(options);
};
const zoomTo = (page, value) => at(page, 'picture-zoom').fill(String(value));

test.beforeEach(({ errors }) => {
  freshServerState();
  seedFrames();
  errors.allow(/status of 404.*\/asset\//);
});

test('the crop arithmetic gives the integers of pipeline/framing.py', async ({ page }) => {
  const cases = [];
  for (const [fw, fh] of [[1080, 1920], [1920, 1080], [720, 1280], [640, 360], [300, 300], [1081, 567], [3840, 2160]]) {
    for (const w of [1, 400, 401, 500, 501.5, 540, 700, 702.5, 860, 999, 1080, 4000]) {
      for (const [cx, cy] of [[-50, -50], [fw / 2, fh / 2], [fw / 3, fh / 3], [317.5, 211.5], [fw + 9, fh + 9]]) cases.push([fw, fh, w, cx, cy]);
    }
  }
  const expected = JSON.parse(python(`
import json, sys
from pipeline import framing
print(json.dumps([[framing.min_width(fw, fh), framing.rect_for(fw, fh, w, cx, cy),
    framing.clamp_rect(fw, fh, {"x": int(cx), "y": int(cy), "w": int(w), "h": 263})] for fw, fh, w, cx, cy in json.loads(sys.argv[1])]))
`, JSON.stringify(cases)));
  await page.goto('/');
  const got = await page.evaluate(async (rows) => {
    const { minWidth, rectFor, clampRect } = await import('/static/js/output/crop.js');
    return rows.map(([fw, fh, w, cx, cy]) => [minWidth(fw, fh), rectFor(fw, fh, w, cx, cy),
      clampRect(fw, fh, { x: Math.trunc(cx), y: Math.trunc(cy), w: Math.trunc(w), h: 263 })]);
  }, cases);
  expect(got).toEqual(expected);
  expect(got.find((_, i) => cases[i][0] === 1080 && cases[i][2] === 500)[1].h).toBe(262); // 262.5: half to even
});

test('[DT-P3] choose another frame, drag, zoom, save: a reload restores the frame and the crop', async ({ page }) => {
  await edit(page);
  await expect(at(page, 'picture-choice')).toHaveText('Automatic picture');
  await expect(at(page, 'picture-automatic')).toBeDisabled();
  await expect(at(page, 'picture-reextracted')).toBeHidden();
  await expect(thumb(page, 1)).toHaveAttribute('aria-pressed', 'true');
  await expect(at(page, 'picture-rect')).toHaveText(`Frame at 48.0 s: ${rectText(AUTO)}`);
  await expect(save(page)).toBeDisabled();

  await thumb(page, 2).click();
  await expect(thumb(page, 2)).toHaveAttribute('aria-pressed', 'true');
  await expect(thumb(page, 1)).toHaveAttribute('aria-pressed', 'false');
  await expect(at(page, 'picture-choice')).toHaveText('Your crop');
  await expect(at(page, 'picture-rect')).toHaveText(`Frame at 54.0 s: ${rectText(AUTO)}`); // its auto_rect
  await expect(at(page, 'output-dirty-site')).toBeVisible();
  await expect(save(page)).toBeEnabled();

  // Zoom with the slider: the width follows, the centre stays.
  await zoomTo(page, 580);
  await expect(at(page, 'picture-rect')).toContainText('x 290, y 828, 500 × 262 px');
  await expect(at(page, 'picture-zoom')).toHaveAttribute('aria-valuetext', '2.16 times');

  // Drag: display pixels become frame pixels, and the page's crop box follows the pointer.
  const scale = 1080 / (await at(page, 'picture-stage').boundingBox()).width;
  await drag(page, 40, -60);
  const moved = await rectOf(page);
  expect(Math.abs(moved.x - (290 + 40 * scale))).toBeLessThanOrEqual(2);
  expect(Math.abs(moved.y - (828 - 60 * scale))).toBeLessThanOrEqual(2);
  expect([moved.w, moved.h]).toEqual([500, 262]);

  // The preview shows exactly the crop: the frame is scaled and offset by it.
  const outer = await at(page, 'picture-preview').boundingBox();
  const inner = await at(page, 'picture-preview-image').boundingBox();
  expect(inner.width / outer.width).toBeCloseTo(1080 / 500, 1);
  expect((outer.x - inner.x) / inner.width).toBeCloseTo(moved.x / 1080, 2);
  expect((outer.y - inner.y) / inner.height).toBeCloseTo(moved.y / 1920, 2);

  const src = () => at(page, 'blog-featured_image').getAttribute('src');
  const before = await src();
  expect(before).toMatch(/\/publish\/blog\/asset\/featured_image\?v=\w+$/);
  await saved(page);
  await expect.poll(src).not.toBe(before);
  expect(await src()).toMatch(/\/publish\/blog\/asset\/featured_image\?v=\w+$/);
  expect(picture().edit).toEqual({ frame: 'frame_02.jpg', timestamp_s: 54, rect: moved });
  await expect(at(page, 'asset-blog-featured_image').locator('figcaption')).toHaveText('featured-edited.jpg');
  await imageReady(at(page, 'blog-featured_image'));
  expect(await at(page, 'blog-featured_image').evaluate((n) => [n.naturalWidth, n.naturalHeight])).toEqual([1200, 630]);

  await openSite(page);
  await expect(at(page, 'picture-editor')).toBeHidden();
  await at(page, 'picture-edit').click();
  await expect(thumb(page, 2)).toHaveAttribute('aria-pressed', 'true');
  await expect(at(page, 'picture-rect')).toHaveText(`Frame at 54.0 s: ${rectText(moved)}`);
  await expect(at(page, 'picture-choice')).toHaveText('Your crop');
  await expect(save(page)).toBeDisabled();

  // Back to the automatic picture.
  await at(page, 'picture-automatic').click();
  await expect(at(page, 'picture-choice')).toHaveText('Automatic picture');
  await expect(thumb(page, 1)).toHaveAttribute('aria-pressed', 'true');
  await saved(page);
  expect(picture()).toEqual({ role: 'featured_image', path: expect.stringMatching(/featured\.jpg$/) });
  await expect(at(page, 'asset-blog-featured_image').locator('figcaption')).toHaveText('featured.jpg');
});

test('the wheel zooms about one centre, and only the main button drags', async ({ page }) => {
  await edit(page);
  await drag(page, 0, 40, { button: 'right' });
  await expect(at(page, 'picture-choice')).toHaveText('Automatic picture');
  await at(page, 'picture-box').hover();
  for (let i = 0; i < 5; i += 1) await page.mouse.wheel(0, -100);
  await expect.poll(async () => (await rectOf(page)).w).toBeLessThan(700);
  const near = await rectOf(page);
  expect(Math.abs(near.x + near.w / 2 - 540)).toBeLessThanOrEqual(1);
  expect(Math.abs(near.y + near.h / 2 - 959.5)).toBeLessThanOrEqual(1);
  for (let i = 0; i < 9; i += 1) await page.mouse.wheel(0, 100);
  await expect(at(page, 'picture-rect')).toContainText('1080 × 567 px');
  await expect(at(page, 'picture-zoom')).toHaveValue('0');
});

test('[DT-P3] a crop dragged to a corner at the smallest width is accepted by the server', async ({ page }) => {
  await edit(page);
  await zoomTo(page, 680);
  await expect(at(page, 'picture-rect')).toContainText('400 × 210 px');
  await drag(page, 900, 900);
  await expect(at(page, 'picture-rect')).toContainText('x 680, y 1710, 400 × 210 px');
  await saved(page);
  expect(picture().edit.rect).toEqual({ x: 680, y: 1710, w: 400, h: 210 });
  await drag(page, -900, -900);
  await expect(at(page, 'picture-rect')).toContainText('x 0, y 0, 400 × 210 px');
  await saved(page);
  expect(picture().edit.rect).toEqual({ x: 0, y: 0, w: 400, h: 210 });
});

test('a saved picture replaces one that could not be shown', async ({ page }) => {
  await edit(page);
  await expect(at(page, 'asset-missing-blog-featured_image')).toBeHidden();
  fs.rmSync(path.join(DRAFT, 'featured.jpg'));
  await openSite(page);
  await expect(at(page, 'asset-missing-blog-featured_image')).toBeVisible();
  await at(page, 'picture-edit').click();
  await thumb(page, 3).click();
  await saved(page);
  await expect(at(page, 'asset-missing-blog-featured_image')).toBeHidden();
});

test('no frames and no video: the reason shows, and no controls', async ({ page }) => {
  fs.rmSync(path.join(DRAFT, 'frames'), { recursive: true });
  editJson(RECORD, (rec) => { rec.input.path = '/nowhere/gone.mp4'; });
  await prepare(page);
  await at(page, 'picture-edit').click();
  await expect(at(page, 'picture-unavailable')).toContainText('The picture cannot be edited: ');
  await expect(at(page, 'picture-stage')).toHaveCount(0);
  await expect(at(page, 'picture-automatic')).toHaveCount(0);
  await expect(at(page, 'picture-extracting')).toHaveCount(0);

  // Opening the editor again asks again.
  seedFramesOnly();
  await at(page, 'picture-edit').click();
  await expect(at(page, 'picture-editor')).toBeHidden();
  await at(page, 'picture-edit').click();
  await expect(at(page, 'picture-stage')).toBeVisible();
});
const seedFramesOnly = () => python('import sys\nfrom pathlib import Path\nfrom pipeline.ui.fake_runner import write_frames\nwrite_frames(Path(sys.argv[1]))', path.join(DRAFT, 'frames'));

test('extracting: a spinner until the frames are there; a failed request says why', async ({ page, errors }) => {
  errors.allow(/status of 500/);
  await prepare(page);
  let asked = 0;
  let answer = (route) => route.fulfill({ json: { state: 'extracting' } });
  await page.route(FRAMES_API, (route) => {
    asked += 1;
    return answer(route);
  });
  await at(page, 'picture-edit').click();
  await expect(at(page, 'picture-extracting')).toBeVisible();
  await expect(at(page, 'picture-waiting-text')).toHaveText('Taking frames from the video…');
  await expect(at(page, 'picture-stage')).toHaveCount(0);
  await expect.poll(() => asked).toBeGreaterThan(1);
  answer = (route) => route.fulfill({ status: 500, json: { detail: 'the disk is full' } });
  await expect(at(page, 'picture-unavailable')).toHaveText('The picture cannot be edited: the disk is full');
  answer = (route) => route.continue();
  await at(page, 'picture-edit').click();
  await at(page, 'picture-edit').click();
  await expect(at(page, 'picture-stage')).toBeVisible();
  const settled = asked;
  await thumb(page, 0).click();
  await at(page, 'picture-edit').click();
  await at(page, 'picture-edit').click();
  await expect(thumb(page, 0)).toHaveAttribute('aria-pressed', 'true'); // closing keeps the edit, and asks nothing
  expect(asked).toBe(settled);
});

test('frames taken again say so, and a saved frame that is gone is not passed off as the picture', async ({ page }) => {
  await edit(page);
  await thumb(page, 3).click();
  await saved(page);
  editJson(path.join(DRAFT, 'frames', 'frames.json'), (data) => {
    data.source = 'reextracted';
    data.frames.pop();
  });
  await openSite(page);
  await at(page, 'picture-edit').click();
  await expect(at(page, 'picture-choice')).toHaveText('The frame of the saved picture is gone: choose one again');
  await expect(thumb(page, 1)).toHaveAttribute('aria-pressed', 'true');
  await expect(at(page, 'picture-reextracted')).toBeHidden();
  await expect(save(page)).toBeDisabled();
  await at(page, 'picture-automatic').click();
  await expect(at(page, 'picture-reextracted')).toBeVisible();
});

test('[DT-P4] publishing a picture that is not saved saves it first; a published post cannot be edited', async ({ page }) => {
  await edit(page);
  await thumb(page, 2).click();
  const writes = [];
  page.on('request', (r) => {
    if (r.method() !== 'GET') writes.push([r.method(), r.postDataJSON()]);
  });
  await at(page, 'publish-blog').click();
  await expect(at(page, 'published-blog')).toBeVisible({ timeout: 15_000 });
  expect(writes.map(([method, body]) => [method, body.image?.frame])).toEqual([['PUT', 'frame_02.jpg'], ['POST', undefined]]);
  expect(writes[1][1].version).not.toBe(writes[0][1].version);
  expect(picture().edit.frame).toBe('frame_02.jpg');
  await expect(at(page, 'picture-edit')).toBeHidden();
  await expect(at(page, 'picture-editor')).toBeHidden();
  await expect(at(page, 'picture-published')).toHaveText('Unpublish the post to change its picture.');
  await expect(at(page, 'blog-featured_image')).toBeVisible();
});

test('[DT-P4] a publish refused after the picture was saved leaves the form on the saved package', async ({ page, errors }) => {
  errors.allow(/status of 400/);
  await edit(page);
  await thumb(page, 2).click();
  await page.route(BLOG_API, (route) => (route.request().method() === 'POST'
    ? route.fulfill({ status: 400, json: { detail: 'not now' } }) : route.fallback()));
  await at(page, 'publish-blog').click();
  await expect(at(page, 'publish-error-blog')).toHaveText('not now');
  await expect(save(page)).toBeDisabled();
  await expect(at(page, 'publish-conflict-blog')).toBeHidden();
  expect(picture().edit.frame).toBe('frame_02.jpg');
  await thumb(page, 3).click();
  await saved(page); // with the version of the first save
  expect(picture().edit.frame).toBe('frame_03.jpg');
});

test('[DT-P6] a stale save of a picture shows the conflict and writes nothing', async ({ page, errors }) => {
  errors.allow(/status of 409/);
  await edit(page);
  await thumb(page, 2).click();
  editJson(PACKAGE, (pkg) => { pkg.fields.title = 'Written by another tab'; });
  await save(page).click();
  await expect(at(page, 'publish-conflict-blog')).toBeVisible();
  await expect(thumb(page, 2)).toHaveAttribute('aria-pressed', 'true'); // the edit is still there
  expect(picture().edit).toBeUndefined();
  expect(fs.existsSync(path.join(DRAFT, 'featured-edited.jpg'))).toBe(false);
});

test('a crop moved while a save is on its way stays an unsaved edit', async ({ page }) => {
  await edit(page);
  await thumb(page, 2).click();
  let release;
  const held = new Promise((resolve) => { release = resolve; });
  await page.route(BLOG_API, async (route) => {
    await held;
    await route.continue();
  });
  await save(page).click();
  await thumb(page, 3).click();
  release();
  await expect.poll(() => picture().edit?.frame).toBe('frame_02.jpg');
  await expect(save(page)).toBeEnabled();
  await expect(thumb(page, 3)).toHaveAttribute('aria-pressed', 'true');
  await saved(page);
  expect(picture().edit.frame).toBe('frame_03.jpg');
});

test('while the post is being published the crop does not move', async ({ page }) => {
  await edit(page);
  await page.route(`**/api/runs/${RUN}/publish`, async (route) => {
    const res = await route.fetch();
    const body = await res.json();
    body.targets.blog.status = 'publishing';
    await route.fulfill({ response: res, json: body });
  });
  await at(page, 'view-tab-graph').click();
  await at(page, 'view-tab-output').click();
  await expect(at(page, 'status-blog')).toHaveText('publishing');
  await expect(at(page, 'picture-zoom')).toBeDisabled();
  await drag(page, 0, 60);
  await expect(at(page, 'picture-rect')).toContainText(rectText(AUTO));
});

test.describe('PR screenshots, opt-in like screenshots.spec.js', () => {
  test.skip(!process.env.PFW_SHOTS, 'screenshots only when PFW_SHOTS names an output dir');
  test.use({ viewport: { width: 1440, height: 1100 } });

  test('shot picture editor', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' });
    const shoot = async (name) => {
      await at(page, 'asset-blog-featured_image').scrollIntoViewIfNeeded();
      await page.screenshot({ path: path.join(process.env.PFW_SHOTS, `${name}.png`) });
    };
    await edit(page);
    for (const n of [0, 1, 2, 3]) await imageReady(thumb(page, n).locator('img'));
    await shoot('picture-candidates');
    await thumb(page, 2).click();
    await zoomTo(page, 400);
    await drag(page, 31, 42);
    await imageReady(at(page, 'picture-preview-image'));
    await shoot('picture-crop');
    await saved(page);
    await expect(at(page, 'asset-blog-featured_image').locator('figcaption')).toHaveText('featured-edited.jpg');
    await imageReady(at(page, 'blog-featured_image'));
    await at(page, 'picture-edit').click();
    await shoot('picture-saved');
  });
});
