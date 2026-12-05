// A wait the graph tests share (DT-N4): fx-done's run page keeps growing after the graph's first fit.
import { expect } from './fixtures.js';

/**
 * fx-done's run page at its final layout, the graph fitted to it.
 * The graph fits as soon as it is drawn, then the run cards fill in from the package and result answers and each
 * step makes the graph's box smaller; the graph refits until the user zooms or pans. So the zoom read at first paint
 * is not the zoom Fit gives later. The cards are the last part of the page to grow: wait for both answers in them,
 * then for the frame after, where the browser runs the graph's ResizeObserver refit.
 */
export async function graphSettled(page) {
  await expect(page.getByTestId('run-card-state-wordpress')).toHaveText('Needs you'); // the package answer
  await expect(page.getByTestId('run-card-state-blog')).toHaveText('In Notion'); // the result answer
  await page.evaluate(() => new Promise((done) => { requestAnimationFrame(() => requestAnimationFrame(done)); }));
}
