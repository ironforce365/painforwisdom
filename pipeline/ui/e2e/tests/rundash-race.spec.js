// Run page cards: a card read answered after a newer one changes nothing (task t-1680cf16).
// Route interception orders the answers: the first package read and the first result read are held, the page reads
// again, and the held answers are released only after the newer ones are shown. No sleeps: each step waits for the
// page to have taken an answer in.
import fs from 'node:fs';
import path from 'node:path';
import { test, expect, freshServerState, PROCESSED } from '../fixtures.js';

const RUN = 'fx-done';
const BASE = `/api/runs/${RUN}`;

const id = (page, testid) => page.getByTestId(testid);
const packageOf = (dir) => JSON.parse(fs.readFileSync(path.join(PROCESSED, RUN, 'langgraph', dir, 'package.json'), 'utf8'));

test.beforeEach(({ errors }) => {
  freshServerState();
  errors.allow(/asset\/featured_image/); // this fixture has no image
});
// The test ends with no read in a route handler, but a poll can still be on its way: closing the page must not fail it.
test.afterEach(({ page }) => page.unrouteAll({ behavior: 'ignoreErrors' }));

test('a card read answered after a newer card read changes nothing', async ({ page, request }) => {
  // The page records each numbered answer (`x-read`) once it has parsed it; the card's handler runs in the same chain
  // of microtasks, so once a waitForFunction sees the number, the card has taken that answer in or dropped it.
  await page.addInitScript(() => {
    window.pfwReads = [];
    const json = Response.prototype.json;
    Response.prototype.json = function parsed() {
      const n = this.headers.get('x-read');
      return json.call(this).finally(() => { if (n) window.pfwReads.push(n); });
    };
  });
  const taken = (names) => page.waitForFunction((list) => list.every((n) => window.pfwReads.includes(n)), names);

  // The first run answer says a package is publishing, so the page polls the run again; the second answer is the real
  // run. Its packages differ from the first, so the cards read their packages and the result a second time.
  const run = await (await request.get(BASE)).json();
  let runReads = 0;
  await page.route(`**${BASE}`, (route) => {
    runReads += 1;
    if (runReads > 1) return route.continue();
    return route.fulfill({ json: { ...run, packages: [{ target: 'wordpress', status: 'publishing' }] } });
  });

  // The first read of each kind answers the server's state with an older title and is held; later reads pass.
  const held = [];
  const holdFirst = (kind, older) => {
    let sent = 0;
    return page.route(`**${BASE}/${kind}`, async (route) => {
      sent += 1;
      const name = `${kind}-${sent}`;
      const response = await route.fetch();
      const body = await response.json();
      const headers = { 'x-read': name };
      if (sent === 1) held.push({ name, answer: () => route.fulfill({ headers, json: older(body) }) });
      else await route.fulfill({ status: response.status(), headers, json: body });
    });
  };
  await holdFirst('publish', (body) => ({
    ...body, targets: { ...body.targets, wordpress: { ...body.targets.wordpress, fields: { ...body.targets.wordpress.fields, title: 'An older package' } } },
  }));
  await holdFirst('result', (body) => ({ ...body, blog: { ...body.blog, title: 'An older blog draft' } }));

  const wordpressTitle = packageOf('wordpress-draft').fields.title;
  const blogTitle = (await (await request.get(`${BASE}/result`)).json()).blog.title;
  expect(wordpressTitle).not.toBe('An older package');

  await page.goto(`/#/runs/${RUN}`);
  await taken(['publish-2', 'result-2']);
  await expect(id(page, 'run-card-title-wordpress')).toHaveText(wordpressTitle);
  await expect(id(page, 'run-card-title-blog')).toHaveText(blogTitle);
  expect(held.map((h) => h.name).sort()).toEqual(['publish-1', 'result-1']);

  for (const h of held) await h.answer();
  await taken(['publish-1', 'result-1']);

  expect.soft(await id(page, 'run-card-title-wordpress').textContent()).toBe(wordpressTitle);
  expect.soft(await id(page, 'run-card-title-blog').textContent()).toBe(blogTitle);
  await page.screenshot({ path: test.info().outputPath('run-dashboard.png'), fullPage: true });
});
