// PR screenshots, opt-in: PFW_SHOTS=<dir> npm test -- screenshots
import path from 'node:path';
import { test, expect, freshServerState, addRun } from '../fixtures.js';

const DIR = process.env.PFW_SHOTS;
test.skip(!DIR, 'screenshots only when PFW_SHOTS names an output dir');

const shoot = (page, name) => page.screenshot({ path: path.join(DIR, `${name}.png`) });

for (const [width, height] of [[1280, 720], [3440, 1440]]) {
  test.describe(`at ${width}`, () => {
    test.use({ viewport: { width, height } });
    test.beforeEach(({ page }) => page.emulateMedia({ reducedMotion: 'reduce' }));

    test('shot graph with inspector open', async ({ page }) => {
      freshServerState();
      await page.goto('/#/runs/fx-done');
      await page.getByTestId('node-writer').click();
      await expect(page.getByTestId('artifact-blog_post.md')).toHaveAttribute('data-state', 'ready');
      await shoot(page, `graph-inspector-${width}`);
    });

    test('shot publish readiness warnings', async ({ page }) => {
      freshServerState();
      addRun('2026-11-19_170856_ui');
      await page.goto('/#/runs/2026-11-19_170856_ui/output');
      await page.getByTestId('output-nav-site').click();
      await page.getByTestId('prepare-blog').click();
      await expect(page.getByTestId('publish-warnings-blog')).toBeVisible();
      await shoot(page, `publish-warnings-${width}`);
      await page.getByTestId('publish-ack-blog').check();
      await expect(page.getByTestId('publish-blog')).toBeEnabled();
      await shoot(page, `publish-warnings-acknowledged-${width}`);
    });

    test('shot activity runs: inputs, header and privacy check', async ({ page, errors }) => {
      errors.allow(/status of 40[09]/);
      const [alone, beside] = ['2026-02-04_090000_activity', '2026-02-04_100000_activity_video'];
      freshServerState();
      addRun(alone);
      addRun(beside);
      const shots = [[alone, 'inputs-activity'], [beside, 'inputs-video-and-activity'], ['fx-done', 'inputs-transcript'], ['2026-11-19_170856_ui', 'inputs-video']];
      addRun('2026-11-19_170856_ui');
      for (const [run, name] of shots) {
        await page.goto(`/#/runs/${run}/output`);
        await page.getByTestId('output-nav-inputs').click();
        await expect(page.getByTestId('inputs-source')).toBeVisible();
        await shoot(page, `${name}-${width}`);
      }
      await page.goto(`/#/runs/${alone}/output`);
      await page.getByTestId('output-nav-inputs').click();
      await page.getByTestId('inputs-item-C1').scrollIntoViewIfNeeded();
      await page.getByTestId('inputs-item-K1').scrollIntoViewIfNeeded();
      await shoot(page, `inputs-used-or-not-${width}`);
      await page.getByTestId('output-nav-site').click();
      await page.getByTestId('prepare-blog').click();
      await expect(page.getByTestId('publish-warnings-blog')).toBeVisible();
      await page.getByTestId('field-blog-date').fill('2026-02-04');
      const publish = async (text) => {
        await page.getByTestId('field-blog-body').fill(text);
        await page.getByTestId('publish-ack-blog').check();
        await page.getByTestId('publish-blog').click();
      };
      await publish('See https://example.invalid/a/invented-1');
      await expect(page.getByTestId('error-blog-body')).not.toBeEmpty();
      await page.getByTestId('error-blog-body').scrollIntoViewIfNeeded();
      await shoot(page, `privacy-link-refused-${width}`);
      await publish('I was on the Ridge of Ash Loop with Brannoc.');
      await expect(page.getByTestId('publish-warning-list-blog')).toContainText('Brannoc');
      await shoot(page, `privacy-asks-again-${width}`);
    });

    test('shot error banner', async ({ page }) => {
      freshServerState();
      await page.goto('/#/runs/fx-failed');
      await expect(page.getByTestId('failure-error')).toBeVisible();
      await shoot(page, `error-banner-${width}`);
    });

    test('shot approval banner', async ({ page }) => {
      freshServerState({ live: true });
      await page.goto('/#/runs/fx-error');
      await expect(page.getByTestId('action-option-retry')).toBeVisible();
      await shoot(page, `pending-banner-${width}`);
    });

    test('shot metrics expanded', async ({ page }) => {
      freshServerState();
      await page.goto('/#/runs/fx-unpackaged');
      await page.getByTestId('metrics-toggle').click();
      await expect(page.getByTestId('metrics-table')).toBeVisible();
      await shoot(page, `metrics-expanded-${width}`);
    });

    test('shot logs', async ({ page }) => {
      freshServerState();
      await page.goto('/#/runs/fx-unpackaged/logs');
      await expect(page.getByTestId('logs')).toBeVisible();
      await shoot(page, `logs-${width}`);
    });

    test('shot blog unpublish', async ({ page }) => {
      freshServerState();
      await page.goto('/#/runs/fx-unpackaged/output');
      await page.getByTestId('output-nav-site').click();
      await page.getByTestId('prepare-blog').click();
      await page.getByTestId('publish-blog').click();
      await expect(page.getByTestId('published-blog')).toBeVisible({ timeout: 15_000 });
      await shoot(page, `blog-published-${width}`);
      await page.getByTestId('unpublish-blog').click();
      await page.getByTestId('unpublish-slug-blog').fill('the-road-stopped-arguing');
      await shoot(page, `blog-unpublish-confirm-${width}`);
      await page.getByTestId('unpublish-confirm-blog').click();
      await expect(page.getByTestId('status-blog')).toHaveText('unpublished', { timeout: 15_000 });
      await shoot(page, `blog-unpublished-${width}`);
    });

    test('shot publish saved', async ({ page, errors }) => {
      errors.allow(/status of 404.*\/asset\//); // the fixture package names a video that does not exist
      freshServerState();
      await page.goto('/#/runs/fx-published/output');
      await page.getByTestId('output-nav-youtube').click();
      await page.getByTestId('field-youtube-title').fill('A saved title');
      await page.getByTestId('field-youtube-description').fill('Saved from the publish panel.');
      await page.getByTestId('save-youtube').click();
      await expect(page.getByTestId('publish-notice-youtube')).toHaveText('Saved');
      await expect(page.getByTestId('save-youtube')).toBeDisabled();
      await shoot(page, `publish-saved-${width}`);
    });

    test('shot publish changed elsewhere', async ({ page, errors }) => {
      errors.allow(/status of 404.*\/asset\//); // the fixture package names a video that does not exist
      errors.allow(/status of 409/); // the refused save is the point of the shot
      freshServerState();
      const other = await page.context().newPage();
      for (const p of [page, other]) {
        await p.goto('/#/runs/fx-published/output');
        await p.getByTestId('output-nav-youtube').click();
        await expect(p.getByTestId('field-youtube-title')).toHaveValue(/./);
      }
      await other.getByTestId('field-youtube-title').fill('Saved in another tab');
      await other.getByTestId('save-youtube').click();
      await expect(other.getByTestId('publish-notice-youtube')).toHaveText('Saved');
      await other.close();
      await page.getByTestId('field-youtube-description').fill('Edited in this tab, not saved.');
      await page.getByTestId('save-youtube').click();
      await expect(page.getByTestId('publish-conflict-youtube')).toBeVisible();
      await shoot(page, `publish-conflict-${width}`);
    });
  });
}

test('shot phone width', async ({ page }) => {
  freshServerState();
  await page.setViewportSize({ width: 390, height: 800 });
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.goto('/#/runs/fx-failed');
  await expect(page.getByTestId('node-research')).toHaveAttribute('data-state', 'error');
  await shoot(page, 'phone');
});
