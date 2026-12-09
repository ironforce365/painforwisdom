// Publish panel: text typed while a save is on its way stays unsaved, and a save from a form loaded on an older
// package is refused (409) and keeps the edits until the operator reloads (task t-6f642892).
import fs from 'node:fs';
import path from 'node:path';
import { test, expect, freshServerState, PROCESSED } from '../fixtures.js';

const RUN = 'fx-published';
const PUT = `**/api/runs/${RUN}/publish/youtube`;
const OLD_TITLE = 'The hill does not care';

const id = (page, testid) => page.getByTestId(testid);
const readPkg = () => JSON.parse(fs.readFileSync(path.join(PROCESSED, RUN, 'langgraph', 'youtube-upload', 'package.json'), 'utf8'));

test.beforeEach(({ errors }) => {
  freshServerState();
  // The fixture package names a video that does not exist; the panel handles that, Chromium still logs it.
  errors.allow(/status of 404.*\/asset\//);
});
test.afterEach(({ page }) => page.unrouteAll({ behavior: 'ignoreErrors' }));

async function openForm(page) {
  await page.goto(`/#/runs/${RUN}/output`);
  await id(page, 'output-nav-youtube').click();
  await expect(id(page, 'field-youtube-title')).toHaveValue(OLD_TITLE);
}

test('text typed while a save is on its way stays unsaved: Save stays enabled, and neither a new read nor leaving drops it', async ({ page }) => {
  await openForm(page);
  const description = readPkg().fields.description;
  let letSaveGo;
  const saveHeld = new Promise((resolve) => { letSaveGo = resolve; });
  await page.route(PUT, async (route) => {
    if (route.request().method() === 'PUT') await saveHeld;
    return route.continue();
  });
  await id(page, 'field-youtube-title').fill('Sent title');
  const sent = page.waitForRequest((r) => r.method() === 'PUT');
  await id(page, 'save-youtube').click();
  await sent;
  await id(page, 'field-youtube-description').fill('Typed during the save');
  letSaveGo();

  await expect(id(page, 'publish-notice-youtube')).toBeEmpty(); // the form is not as saved: no Saved notice
  await expect(id(page, 'save-youtube')).toBeEnabled();
  await expect(id(page, 'output-dirty-youtube')).toBeVisible();
  await expect.poll(() => readPkg().fields.title).toBe('Sent title');
  expect(readPkg().fields.description).toBe(description);

  // A read whose package differs would rebuild a clean form; this one is not clean, so it stays.
  await page.route(`**/api/runs/${RUN}/publish`, async (route) => {
    if (route.request().method() !== 'GET') return route.continue();
    const body = await (await route.fetch()).json();
    body.targets.youtube.fields.title = 'A read that would rebuild the form';
    return route.fulfill({ json: body });
  });
  const read = page.waitForResponse((r) => r.url().endsWith(`/api/runs/${RUN}/publish`));
  await id(page, 'view-tab-graph').click();
  await id(page, 'view-tab-output').click();
  await read;
  await page.unroute(`**/api/runs/${RUN}/publish`);
  await expect(id(page, 'field-youtube-description')).toHaveValue('Typed during the save');
  await expect(id(page, 'save-youtube')).toBeEnabled();

  // Leaving the run warns about it; coming back finds it.
  await page.evaluate(() => { location.hash = '#/runs/fx-done/output'; });
  await expect(id(page, `output-unsaved-${RUN}`)).toContainText('youtube');
  await id(page, `output-unsaved-back-${RUN}`).click();
  await expect(id(page, 'field-youtube-description')).toHaveValue('Typed during the save');

  await id(page, 'save-youtube').click();
  await expect(id(page, 'publish-notice-youtube')).toHaveText('Saved');
  await expect(id(page, 'save-youtube')).toBeDisabled();
  expect(readPkg().fields).toMatchObject({ title: 'Sent title', description: 'Typed during the save' });
});

test('two forms on one package: the save from the older one is refused, keeps its edits, and Reload brings the current package', async ({ page, errors }) => {
  errors.allow(/status of 409/);
  const description = readPkg().fields.description;
  const other = await page.context().newPage();
  await openForm(page);
  await openForm(other);

  await id(other, 'field-youtube-title').fill('From the other tab');
  await id(other, 'save-youtube').click();
  await expect(id(other, 'publish-notice-youtube')).toHaveText('Saved');
  await other.close();

  await id(page, 'field-youtube-description').fill('From this tab');
  const conflict = id(page, 'publish-conflict-youtube');
  for (let i = 0; i < 2; i += 1) { // twice from the same stale form: refused both times
    const answered = page.waitForResponse((r) => r.request().method() === 'PUT');
    await id(page, 'save-youtube').click();
    expect((await answered).status()).toBe(409);
    await expect(conflict).toBeVisible();
    await expect(conflict).toContainText('changed elsewhere');
    await expect(id(page, 'field-youtube-description')).toHaveValue('From this tab');
    await expect(id(page, 'field-youtube-title')).toHaveValue(OLD_TITLE);
    await expect(id(page, 'save-youtube')).toBeEnabled();
    await expect(id(page, 'publish-notice-youtube')).toBeEmpty();
    await expect(id(page, 'output-dirty-youtube')).toBeVisible();
    expect(readPkg().fields).toMatchObject({ title: 'From the other tab', description });
  }

  await id(page, 'publish-reload-youtube').click();
  await expect(id(page, 'field-youtube-title')).toHaveValue('From the other tab');
  await expect(id(page, 'field-youtube-description')).toHaveValue(description);
  await expect(id(page, 'publish-conflict-youtube')).toBeHidden();
  await expect(id(page, 'save-youtube')).toBeDisabled();

  await id(page, 'field-youtube-description').fill('From this tab, after the reload');
  await id(page, 'save-youtube').click();
  await expect(id(page, 'publish-notice-youtube')).toHaveText('Saved');
  expect(readPkg().fields).toMatchObject({ title: 'From the other tab', description: 'From this tab, after the reload' });
});

test('a Publish from a tab loaded on an older package is refused: nothing is written or published, the edits stay', async ({ page, errors }) => {
  errors.allow(/status of 409/);
  const description = readPkg().fields.description;
  const other = await page.context().newPage();
  await openForm(page);
  await openForm(other);

  await id(other, 'field-youtube-title').fill('From the other tab');
  await id(other, 'save-youtube').click();
  await expect(id(other, 'publish-notice-youtube')).toHaveText('Saved');
  await other.close();

  await id(page, 'field-youtube-description').fill('Published from this tab');
  if (await id(page, 'publish-warnings-youtube').isVisible()) await id(page, 'publish-ack-youtube').check();
  const answered = page.waitForResponse((r) => r.request().method() === 'POST' && r.url().endsWith(`/api/runs/${RUN}/publish/youtube`));
  await id(page, 'publish-youtube').click();
  expect((await answered).status()).toBe(409);

  const conflict = id(page, 'publish-conflict-youtube');
  await expect(conflict).toBeVisible();
  await expect(conflict).toContainText('nothing was saved or published');
  await expect(id(page, 'field-youtube-description')).toHaveValue('Published from this tab');
  await expect(id(page, 'field-youtube-title')).toHaveValue(OLD_TITLE);
  await expect(id(page, 'publish-progress-youtube')).toBeHidden();
  await expect(id(page, 'status-youtube')).toHaveText('pending');
  await expect(id(page, 'publish-youtube')).toBeEnabled();
  await expect(id(page, 'output-dirty-youtube')).toBeVisible();
  expect(readPkg()).toMatchObject({ status: 'pending', fields: { title: 'From the other tab', description } });
  expect(fs.existsSync(path.join(PROCESSED, RUN, 'langgraph', 'youtube-upload', 'publish.lock'))).toBe(false);

  await id(page, 'publish-reload-youtube').click();
  await expect(id(page, 'field-youtube-title')).toHaveValue('From the other tab');
  await expect(id(page, 'field-youtube-description')).toHaveValue(description);
  await expect(conflict).toBeHidden();
});
