// Runs made from an activity: sources, decisions, privacy check (spec 2027-01-01-activity-source section 7). The activities are invented.
import fs from 'node:fs';
import path from 'node:path';
import { test, expect, freshServerState, addRun, PROCESSED } from '../fixtures.js';

const ALONE = '2026-02-04_090000_activity';
const BESIDE = '2026-02-04_100000_activity_video';
const PHOTO = 'The picture comes from a photo: check what the photo shows.';
const TITLE = 'body: contains the activity\'s title, “Ridge of Ash Loop”.';

const file = (run, ...rest) => path.join(PROCESSED, run, 'langgraph', ...rest);
const patch = (name, change) => fs.writeFileSync(name, JSON.stringify({ ...JSON.parse(fs.readFileSync(name, 'utf8')), ...change }));
const open = async (page, run, section) => {
  await page.goto('about:blank');
  await page.goto(`/#/runs/${run}/output`);
  await page.getByTestId(`output-nav-${section}`).click();
  await expect(page.getByTestId(`output-section-${section}`)).toBeVisible();
};
const t = (page, id) => page.getByTestId(id);

test.beforeEach(() => {
  freshServerState();
  addRun(ALONE);
  addRun(BESIDE);
});

test.describe('the source in the run header', () => {
  for (const [what, run, source, name] of [
    ['a video', 'fx-done', 'video', /\.mp4$/],
    ['a transcript', 'fx-done', 'transcript', /\.txt$/],
    ['an activity', ALONE, 'activity', /^Ridge of Ash Loop$/],
    ['a video and an activity', BESIDE, 'video + activity', /invented_morning\.mp4$/],
  ]) {
    test(`[DT-D14] the header says the run started from ${what}`, async ({ page }) => {
      if (run === 'fx-done') patch(file(run, 'run.json'), { input: { kind: source, path: `/nonexistent/in.${source === 'video' ? 'mp4' : 'txt'}` } });
      await page.goto(`/#/runs/${run}`);
      await expect(t(page, 'run-header-source')).toHaveText(source);
      await expect(t(page, 'run-header-input')).toHaveText(name);
      await expect(t(page, 'run-header-input')).toHaveAttribute('title', name);
    });
  }
});

test.describe('the Inputs section', () => {
  test('[DT-D12] [DT-D13] skipped outputs first, then the source, what was made and every input', async ({ page }) => {
    await open(page, ALONE, 'inputs');
    const section = t(page, 'output-section-inputs');
    await expect(t(page, 'output-chip-inputs')).toHaveText('2 skipped');
    await expect(section.locator(':scope > section > h3')).toHaveText(['Outputs skipped', 'Source', 'Outputs made', 'Inputs']);

    await expect(t(page, 'inputs-output-youtube_metadata')).toContainText('no clip holds one clear thought in one piece');
    await expect(t(page, 'inputs-rejected-youtube_metadata')).toContainText('M1 (M1.mp4): the thought starts before the clip does');
    await expect(t(page, 'inputs-rejected-youtube_metadata')).toContainText('M3: download failed: 404');
    await expect(t(page, 'inputs-output-research')).toContainText('the thought names no claim to look up');

    await expect(t(page, 'inputs-source-activity')).toHaveText('Ridge of Ash Loop (2026-02-03)');
    await expect(t(page, 'inputs-source-windows')).toHaveText('Mount Lantern climb (10m 00s to 20m 00s), Lap 2 (40m 00s to 50m 00s)');
    await expect(t(page, 'inputs-source-file')).toHaveCount(0);
    await expect(t(page, 'inputs-chosen-extract_image')).toHaveText('Made from M2 (M2.jpg).');
    await expect(t(page, 'inputs-silent-kb_curator')).toBeVisible();
    await expect(t(page, 'inputs-silent-writer')).toHaveCount(0);

    await expect(section.locator('article')).toHaveCount(8);
    await expect(t(page, 'inputs-item-C1')).toContainText('11m 40s into the activity · Mount Lantern climb · M1.mp4');
    await expect(t(page, 'inputs-item-C1')).toContainText('I wanted to turn around and I kept walking.');
    await expect(t(page, 'inputs-use-C1-writer')).toHaveAttribute('data-used', 'true');
    await expect(t(page, 'inputs-use-C1-writer')).toContainText('the post is built on these words');
    await expect(t(page, 'inputs-use-K1-writer')).toHaveAttribute('data-used', 'false');
    await expect(t(page, 'inputs-use-K1-writer')).toContainText('it says nothing this content needs');
    await expect(t(page, 'inputs-use-G1-kb_curator')).toContainText('the stage did not say');
    await expect(t(page, 'inputs-missing-C2')).toHaveText('Missing: download failed: 404');
  });

  for (const [what, source, text] of [
    ['one clip', ['M1'], 'Made from M1 (M1.mp4).'],
    ['clips joined', ['M1', 'M2'], 'Made from M1 (M1.mp4), M2 (M2.jpg).'],
    ['a part of the video', 'V1', 'Made from V1.'],
  ]) {
    test(`[DT-D13] a Short made from ${what} names its source`, async ({ page }) => {
      patch(file(ALONE, 'decisions', 'youtube_metadata.json'), { decision: 'use', source, rejected: [] });
      await open(page, ALONE, 'inputs');
      await expect(t(page, 'inputs-made').getByTestId('inputs-chosen-youtube_metadata')).toHaveText(text);
    });
  }

  test('[DT-D12] the text of an activity is shown as text, never as markup', async ({ page }) => {
    await open(page, ALONE, 'inputs');
    await expect(t(page, 'inputs-text-N1')).toContainText('<b data-injected>');
    await expect(page.locator('[data-injected]')).toHaveCount(0);
  });

  test('[DT-D12] a video beside the whole activity: its file, and why it has no place in it', async ({ page }) => {
    await open(page, BESIDE, 'inputs');
    await expect(t(page, 'inputs-source-file')).toHaveText('invented_morning.mp4 (video)');
    await expect(t(page, 'inputs-source-video')).toHaveText('Not placed in the activity: its file name holds no time and the file has no creation time');
    await expect(t(page, 'inputs-missing-T1')).toHaveText('Missing: no clear speech');
    await expect(t(page, 'inputs-item-T1')).toContainText('invented_morning.mp4');
    await expect(t(page, 'inputs-made')).toHaveCount(0);
  });

  test('[DT-D12] a video with a place in the activity: where it starts and how that is known', async ({ page }) => {
    const inputs = JSON.parse(fs.readFileSync(file(BESIDE, 'activity', 'inputs.json'), 'utf8'));
    patch(file(BESIDE, 'activity', 'inputs.json'), { video: { ...inputs.video, timing: 'filename', start_offset_s: 540, reason: null } });
    await open(page, BESIDE, 'inputs');
    await expect(t(page, 'inputs-source-video')).toHaveText('Starts 9m 00s into the activity, from the time in its file name');
  });

  test('[DT-D12] before the inputs are collected, and with a broken record, it says so', async ({ page }) => {
    fs.rmSync(file(ALONE, 'activity', 'inputs.json'));
    fs.rmSync(file(ALONE, 'decisions'), { recursive: true });
    fs.mkdirSync(file(ALONE, 'decisions'));
    fs.writeFileSync(file(ALONE, 'decisions', 'writer.json'), '{broken');
    patch(file(ALONE, 'run.json'), { activity: { title: 'Ridge of Ash Loop', date: '2026-02-03', whole: true } });
    await open(page, ALONE, 'inputs');
    await expect(t(page, 'inputs-problem')).toHaveText('This run has not collected the inputs of its activity.');
    await expect(t(page, 'inputs-source-windows')).toHaveText('Whole activity');
    await expect(t(page, 'inputs-output-writer')).toHaveAttribute('data-state', 'unknown');
    await expect(t(page, 'inputs-output-writer')).toContainText('its record cannot be read');
    await expect(t(page, 'inputs-items')).toHaveCount(0);
    await expect(t(page, 'output-chip-inputs')).toHaveText('0');
  });

  test('[DT-D12] opened before its data arrives, it stays empty and then fills in', async ({ page }) => {
    let release;
    const held = new Promise((resolve) => { release = resolve; });
    await page.route(`**/api/runs/${ALONE}/inputs`, async (route) => {
      await held;
      await route.continue();
    });
    await open(page, ALONE, 'inputs');
    await expect(t(page, 'output-chip-inputs')).toHaveText('…');
    await expect(t(page, 'inputs-source')).toHaveCount(0);
    release();
    await expect(t(page, 'inputs-source')).toBeVisible();
  });

  test('[DT-D12] a run without an activity names its file', async ({ page }) => {
    await open(page, 'fx-done', 'inputs');
    await expect(t(page, 'inputs-source-file')).toHaveText('transcript_2026-10-30.txt (transcript)');
    await expect(t(page, 'inputs-no-activity')).toBeVisible();
    await expect(t(page, 'output-chip-inputs')).toHaveText('file');
    patch(file('fx-done', 'run.json'), { input: {} });
    await open(page, 'fx-done', 'inputs');
    await expect(t(page, 'inputs-source-file')).toHaveText('unknown input (unknown kind)');
    await expect(t(page, 'run-header-source')).toBeEmpty();
    await expect(t(page, 'run-header-input')).toHaveText('–');
  });
});

test.describe('publishing what an activity run made', () => {
  const prepared = async (page) => {
    await open(page, ALONE, 'site');
    await t(page, 'prepare-blog').click();
    await expect(t(page, 'publish-warning-list-blog')).toHaveText(PHOTO);
    await t(page, 'field-blog-date').fill('2026-02-04');
  };
  const list = (page) => t(page, 'publish-warning-list-blog').locator('li');

  test('[DT-P15] a private detail added after the form loaded asks again, then publishes', async ({ page, errors }) => {
    errors.allow(/status of 409/);
    await prepared(page);
    await expect(t(page, 'publish-blog')).toBeDisabled();
    await t(page, 'publish-ack-blog').check();
    await t(page, 'field-blog-body').fill('I was on the Ridge of Ash Loop.');
    await t(page, 'publish-blog').click();

    await expect(list(page)).toHaveText([TITLE, PHOTO]);
    await expect(t(page, 'publish-ack-blog')).not.toBeChecked();
    await expect(t(page, 'publish-blog')).toBeDisabled();
    await expect(t(page, 'field-blog-body')).toHaveValue('I was on the Ridge of Ash Loop.');

    await t(page, 'publish-ack-blog').check();
    const sent = page.waitForRequest((r) => r.method() === 'POST' && r.url().endsWith('/publish/blog'));
    await t(page, 'publish-blog').click();
    expect((await sent).postDataJSON()).toMatchObject({ acknowledge_warnings: true, acknowledged: [TITLE, PHOTO] });
    await expect(t(page, 'status-blog')).toHaveText('published');
  });

  test('[DT-P15] saving the detail shows its warning as well', async ({ page }) => {
    await prepared(page);
    await t(page, 'field-blog-body').fill('Brannoc waited.');
    await t(page, 'save-blog').click();
    await expect(list(page)).toHaveText(['body: contains a private name, “Brannoc”.', PHOTO]);
  });

  test('[DT-P16] a link to the activity is refused under its field, ticked or not', async ({ page, errors }) => {
    errors.allow(/status of 400/);
    await prepared(page);
    for (const [link, what] of [['https://example.invalid/a/invented-1', 'the activity\'s page'], ['https://navigation.invalid/x', 'the activity service']]) {
      await t(page, 'publish-ack-blog').check();
      await t(page, 'field-blog-body').fill(`See ${link}`);
      await t(page, 'publish-blog').click();
      await expect(t(page, 'error-blog-body')).toHaveText(`body: has a link to ${what}: remove it`);
      await expect(t(page, 'status-blog')).toHaveText('pending');
    }
  });
});
