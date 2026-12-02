// Engine chosen at the start: v1 (LangGraph, default) or v2 (sessions, experimental) (bl-04b935fd).
import fs from 'node:fs';
import path from 'node:path';
import { test, expect, freshServerState, PROCESSED } from '../fixtures.js';

const id = (page, testid) => page.getByTestId(testid);

function setRecord(runId, fields) {
  const file = path.join(PROCESSED, runId, 'langgraph', 'run.json');
  fs.writeFileSync(file, JSON.stringify({ ...JSON.parse(fs.readFileSync(file, 'utf8')), ...fields }));
}

const fastFake = (page, seen) => page.route('**/api/runs', (route, req) => {
  if (req.method() !== 'POST') return route.continue();
  seen.push(req.postDataJSON());
  return route.continue({ postData: JSON.stringify({ ...req.postDataJSON(), fake: { scenario: 'ok', step_ms: 20 } }) });
});

test.beforeEach(() => freshServerState());

test('[DT-S10] the start popup offers v1 by default and v2 as experimental, and starts a v2 run', async ({ page }) => {
  const seen = [];
  await fastFake(page, seen);
  await page.goto('/');
  await id(page, 'launch-button').click();
  await expect(id(page, 'launch-engine-langgraph')).toHaveAttribute('aria-checked', 'true');
  await expect(id(page, 'launch-engine-sessions')).toHaveAttribute('aria-checked', 'false');
  await expect(id(page, 'launch-engine-sessions')).toContainText('experimental');
  await expect(id(page, 'launch-engine-note')).toBeHidden();

  await id(page, 'launch-engine-sessions').click();
  await expect(id(page, 'launch-engine-sessions')).toHaveAttribute('aria-checked', 'true');
  await expect(id(page, 'launch-engine-langgraph')).toHaveAttribute('aria-checked', 'false');
  await expect(id(page, 'launch-engine-note')).toContainText('no Retry or Restart');

  await page.locator('.tile').first().click();
  await expect(id(page, 'run-header-engine')).toHaveText('v2');
  await expect(id(page, 'run-header-engine')).toBeVisible();
  expect(seen[0].engine).toBe('sessions');
  const runId = await id(page, 'run-header-id').textContent();
  await id(page, 'home-link').click(); // in-app: a reload would drop this document's coverage
  await expect(id(page, `run-${runId}`).getByTestId('rl-engine')).toHaveText('v2');
});

test('[DT-S10] each opening of the popup starts on v1, and a v1 start shows no badge', async ({ page }) => {
  const seen = [];
  await fastFake(page, seen);
  await page.goto('/');
  await id(page, 'launch-button').click();
  await id(page, 'launch-engine-sessions').click();
  await id(page, 'launch-engine-langgraph').click(); // and back
  await expect(id(page, 'launch-engine-note')).toBeHidden();
  await id(page, 'launch-engine-sessions').click();
  await id(page, 'launch-close').click();
  await id(page, 'launch-button').click();
  await expect(id(page, 'launch-engine-langgraph')).toHaveAttribute('aria-checked', 'true');
  await expect(id(page, 'launch-engine-note')).toBeHidden();

  await page.locator('.tile').first().click();
  await expect(id(page, 'dag')).toBeVisible();
  await expect(id(page, 'run-header-status')).toBeVisible();
  await expect(id(page, 'run-header-engine')).toBeHidden();
  expect(seen[0].engine).toBeUndefined();
});

test('[DT-S10] a v2 run says why it cannot be retried or restarted', async ({ page }) => {
  setRecord('fx-stopped', { engine: 'sessions' });
  await page.goto('/#/runs/fx-stopped');
  await expect(id(page, 'run-header-engine')).toHaveText('v2');
  await expect(id(page, 'action-retry')).toBeDisabled();
  await expect(id(page, 'action-blocker-retry')).toContainText('not supported for v2 yet');
  await expect(id(page, 'action-restart')).toBeDisabled();
  await expect(id(page, 'action-blocker-restart')).toContainText('not supported for v2 yet');
  await id(page, 'home-link').click();
  await expect(id(page, 'run-fx-stopped').getByTestId('rl-engine')).toBeVisible();
  await expect(id(page, 'run-fx-done').getByTestId('rl-engine')).toBeHidden();
});
