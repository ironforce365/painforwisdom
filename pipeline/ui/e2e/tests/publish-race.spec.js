// Publish panel: a package read sent before a save, or one older than the answer shown, never lands (task t-ed2e1bdc).
// Route interception orders the answers: the server answers a held read when it is sent, so the answer is the state
// from then, and the page gets it only when the test releases it. No sleeps: each step waits for the page to have
// taken an answer in.
import fs from 'node:fs';
import path from 'node:path';
import { test, expect, freshServerState, PROCESSED } from '../fixtures.js';

const RUN = 'fx-published';
const BASE = `/api/runs/${RUN}`;
const OLD_TITLE = 'The hill does not care';

const id = (page, testid) => page.getByTestId(testid);
const readPkg = () => JSON.parse(fs.readFileSync(path.join(PROCESSED, RUN, 'langgraph', 'youtube-upload', 'package.json'), 'utf8'));

test.beforeEach(({ errors }) => {
  freshServerState();
  // The fixture package names a video that does not exist; the panel handles that, Chromium still logs it.
  errors.allow(/status of 404.*\/asset\//);
});
// A test can end while a read its last save set off is still in a route handler: closing the page must not fail it.
test.afterEach(({ page }) => page.unrouteAll({ behavior: 'ignoreErrors' }));

/**
 * Every package read of `run` (RUN unless named) goes through here, numbered in an `x-read` header, and the page records each number once
 * it has parsed that answer. The Output view's handler for the answer runs in the same chain of microtasks, so once a
 * waitForFunction sees the number, the handler has run.
 * The Output view reads the artifacts and then the packages in one go; its read is the first package read after an
 * artifacts read. view(options) arms that read, next(options) the next package read of any kind. Options: `hold` keeps
 * the answer until release(), `change` edits its JSON, `fail` answers 500. holdAll(true) holds every read until undone.
 * This relies on the browser handing requests to the route handlers in the order the page sent them.
 */
async function packageReads(page, run = RUN) {
  const base = `/api/runs/${run}`;
  await page.addInitScript(() => {
    window.pfwReads = [];
    const json = Response.prototype.json;
    Response.prototype.json = function parsed() {
      const n = this.headers.get('x-read');
      return json.call(this).finally(() => { if (n) window.pfwReads.push(Number(n)); });
    };
  });
  let sent = 0;
  let next = null;
  let holdingAll = false;
  let held = [];
  const answered = [];
  const taken = (ns) => page.waitForFunction((list) => list.every((n) => window.pfwReads.includes(n)), ns);
  const arm = (armed, { hold = false, change = null, fail = false } = {}) => new Promise((resolve) => {
    next = { armed, hold, change, fail, resolve };
  });
  await page.route(`**${base}/artifacts`, (route) => {
    if (next) next.armed = true;
    return route.continue();
  });
  await page.route(`**${base}/publish`, async (route) => {
    if (route.request().method() !== 'GET') return route.continue();
    sent += 1;
    const n = sent;
    const mine = next?.armed ? next : null;
    if (mine) next = null;
    const response = await route.fetch(); // the server's state now
    const body = await response.json();
    const headers = { 'x-read': String(n) };
    const answer = () => (mine?.fail
      ? route.fulfill({ status: 500, headers, json: { detail: 'down' } })
      : route.fulfill({ status: response.status(), headers, json: mine?.change ? mine.change(body) : body }));
    if (mine?.hold || holdingAll) held.push({ n, answer });
    else {
      answered.push(n);
      await answer();
    }
    mine?.resolve(n);
    return undefined;
  });
  return {
    /** The number of the Output view's next package read, once it is sent. */
    view: (options) => arm(false, options),
    /** The number of the next package read, whoever sends it. */
    next: (options) => arm(true, options),
    holdAll: (on) => { holdingAll = on; },
    /** Every read up to n that is not held is sent and taken in. */
    settled: async (n) => {
      await expect.poll(() => sent).toBeGreaterThanOrEqual(n);
      await taken(answered.filter((m) => m <= n));
    },
    /** Deliver the held reads (only those numbered in `only`, when given) and wait until the page has taken each in. */
    release: async (only) => {
      const list = held.filter((h) => !only || only.includes(h.n));
      held = held.filter((h) => !list.includes(h));
      for (const h of list) await h.answer();
      await taken(list.map((h) => h.n));
    },
  };
}

/** The YouTube form of RUN open in the Output view, with the view's first read taken in. */
async function openForm(page) {
  const reads = await packageReads(page);
  const first = reads.view();
  await page.goto(`/#/runs/${RUN}/output`);
  await id(page, 'output-nav-youtube').click();
  await expect(id(page, 'field-youtube-title')).toHaveValue(OLD_TITLE);
  await reads.settled(await first);
  return reads;
}

/** Make the Output view read the packages now: going to the Overview and back re-reads them. */
async function viewRead(page, reads, options) {
  const read = reads.view(options);
  await id(page, 'view-tab-graph').click();
  await id(page, 'view-tab-output').click();
  return read;
}

const withWarning = (text) => (body) => ({ ...body, warnings: [text] });

test('a read sent before a save and answered after it changes nothing: the save, its values and its notice stay', async ({ page }) => {
  const reads = await openForm(page);
  const title = id(page, 'field-youtube-title');
  await title.fill('Saved title');
  await viewRead(page, reads, { hold: true });

  const after = reads.view(); // the save re-reads the run, and the view then re-reads its packages
  await id(page, 'save-youtube').click();
  await expect(id(page, 'publish-notice-youtube')).toHaveText('Saved');
  await reads.settled(await after);
  await reads.release();

  expect.soft(await title.inputValue()).toBe('Saved title');
  expect.soft(await id(page, 'publish-notice-youtube').textContent()).toBe('Saved');

  // The user goes on: one more field, one more save. Nothing of the first save may be lost.
  await id(page, 'field-youtube-description').fill('A second edit');
  await id(page, 'save-youtube').click();
  await expect(id(page, 'publish-notice-youtube')).toHaveText('Saved');
  expect(readPkg().fields).toMatchObject({ title: 'Saved title', description: 'A second edit' });
});

test('a save that fails keeps its error and the edit, drops the read sent before it and reads again', async ({ page, errors }) => {
  errors.allow(/status of 400/);
  const reads = await openForm(page);
  await page.route(`**${BASE}/publish/youtube`, (route) => {
    if (route.request().method() !== 'PUT') return route.continue();
    reads.next({ change: withWarning('read after the refused save') });
    return route.fulfill({ status: 400, json: { detail: ['title: refused by the server'] } });
  });
  await id(page, 'field-youtube-title').fill('Refused title');
  await viewRead(page, reads, { hold: true, change: withWarning('an answer from before the save') });

  await id(page, 'save-youtube').click();
  await expect(id(page, 'error-youtube-title')).toHaveText('title: refused by the server');
  await expect(id(page, 'publish-warning-list-youtube')).toHaveText('read after the refused save');
  await reads.release();

  expect(await id(page, 'publish-warning-list-youtube').textContent()).toBe('read after the refused save');
  expect(await id(page, 'error-youtube-title').textContent()).toBe('title: refused by the server');
  await expect(id(page, 'field-youtube-title')).toHaveValue('Refused title');
  await expect(id(page, 'publish-notice-youtube')).toBeEmpty();
  await expect(id(page, 'save-youtube')).toBeEnabled();
  expect(readPkg().fields.title).toBe(OLD_TITLE);
});

test('a read sent while a save is on its way, or after it, is applied', async ({ page }) => {
  const reads = await openForm(page);
  await id(page, 'field-youtube-title').fill('Saved title');
  let letSaveGo;
  const saveHeld = new Promise((resolve) => { letSaveGo = resolve; });
  await page.route(`**${BASE}/publish/youtube`, async (route) => {
    if (route.request().method() === 'PUT') await saveHeld;
    return route.continue();
  });
  await id(page, 'save-youtube').click();

  // Sent after the save started: it shows (its warning), and the unsaved edit stays.
  await viewRead(page, reads, { change: withWarning('a read sent during the save') });
  await expect(id(page, 'publish-warning-list-youtube')).toHaveText('a read sent during the save');
  await expect(id(page, 'field-youtube-title')).toHaveValue('Saved title');

  const after = reads.view();
  letSaveGo();
  await expect(id(page, 'publish-notice-youtube')).toHaveText('Saved');
  await reads.settled(await after);

  // Sent after the save: the package changed elsewhere, and the form follows it.
  await viewRead(page, reads, { change: (body) => ({ ...body, targets: { ...body.targets, youtube: { ...body.targets.youtube, fields: { ...body.targets.youtube.fields, title: 'Changed elsewhere' } } } }) });
  await expect(id(page, 'field-youtube-title')).toHaveValue('Changed elsewhere');
});

test('a read answered after a newer read changes nothing', async ({ page }) => {
  const reads = await openForm(page);
  await viewRead(page, reads, { hold: true, change: withWarning('an older answer') });
  await reads.settled(await viewRead(page, reads));
  await reads.release();
  expect(await id(page, 'publish-warnings-youtube').isHidden()).toBe(true);
});

test('a read sent during a save and answered after the save\'s answer changes nothing', async ({ page }) => {
  const reads = await openForm(page);
  await id(page, 'field-youtube-title').fill('Saved title');
  let letSaveGo;
  const saveHeld = new Promise((resolve) => { letSaveGo = resolve; });
  await page.route(`**${BASE}/publish/youtube`, async (route) => {
    if (route.request().method() === 'PUT') await saveHeld;
    return route.continue();
  });
  await id(page, 'save-youtube').click();
  const during = await viewRead(page, reads, { hold: true, change: withWarning('a read sent during the save') });

  // The reads the save's answer sets off wait too, so the one sent during the save is the only answer that lands.
  reads.holdAll(true);
  const after = reads.view();
  letSaveGo();
  await expect(id(page, 'publish-notice-youtube')).toHaveText('Saved');
  await after;
  await reads.release([during]);

  expect(await id(page, 'field-youtube-title').inputValue()).toBe('Saved title');
  expect(await id(page, 'publish-notice-youtube').textContent()).toBe('Saved');
  expect(await id(page, 'publish-warnings-youtube').isHidden()).toBe(true);
  reads.holdAll(false);
  await reads.release();
  await expect(id(page, 'field-youtube-title')).toHaveValue('Saved title');
});

test('an older answer lands when the newer read failed', async ({ page, errors }) => {
  errors.allow(/status of 500/);
  const reads = await openForm(page);
  await viewRead(page, reads, { hold: true, change: withWarning('the newest answer there is') });
  await reads.settled(await viewRead(page, reads, { fail: true }));
  await reads.release();
  await expect(id(page, 'publish-warning-list-youtube')).toHaveText('the newest answer there is');
});

test('a read sent during a Prepare and answered after its answer changes nothing: the prepared form stays', async ({ page }) => {
  const run = 'fx-unpackaged';
  const reads = await packageReads(page, run);
  const first = reads.view();
  await page.goto(`/#/runs/${run}/output`);
  await id(page, 'output-nav-youtube').click();
  await expect(id(page, 'prepare-youtube')).toBeVisible();
  await reads.settled(await first);
  let letPrepareGo;
  const prepareHeld = new Promise((resolve) => { letPrepareGo = resolve; });
  const PREPARED = 999; // numbered like a read, so the page records when it has taken the Prepare answer in
  await page.route(`**/api/runs/${run}/publish/youtube/prepare`, async (route) => {
    await prepareHeld;
    const response = await route.fetch();
    return route.fulfill({ status: response.status(), headers: { 'x-read': String(PREPARED) }, json: await response.json() });
  });
  await id(page, 'prepare-youtube').click();
  const during = await viewRead(page, reads, { hold: true }); // the server has no package yet when it answers this

  // The reads the Prepare answer sets off wait too: only the Prepare answer itself can show the package.
  reads.holdAll(true);
  letPrepareGo();
  await page.waitForFunction((n) => window.pfwReads.includes(n), PREPARED);
  await reads.release([during]);

  expect(await id(page, 'prepare-youtube').count()).toBe(0);
  expect(await id(page, 'field-youtube-title').isVisible()).toBe(true);
  reads.holdAll(false);
  await reads.release();
  await expect(id(page, 'field-youtube-title')).toBeVisible();
  await expect(id(page, 'prepare-youtube')).toHaveCount(0);
});
