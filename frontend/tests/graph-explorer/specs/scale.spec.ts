import { expect, test, type Page } from '@playwright/test';
import en from '../../../lib/i18n/locales/en-US.json';
import { drawnNodeIds, openExplorer, waitForNodes, UI } from './helpers';

test.describe('node caps', () => {
  /** Read 24 nodes of the dense graph: each adds 60 new neighbours (10 for each of its six groups). */
  async function pastAThousand(page: Page) {
    await openExplorer(page, '/?node=block:b0000', { dense: true });
    await waitForNodes(page, 61);
    await page.getByRole('button', { name: UI.showList }).click();
    // The button is on every unread row. Each notice is said when its size is passed and fades after a few seconds.
    for (const [reads, notice] of [[5, en.graph.crowded], [19, en.graph.capped]] as const) {
      const said = expect(page.getByText(notice)).toBeVisible({ timeout: 60_000 });
      for (let i = 1; i <= reads; i++) {
        await page.getByRole('button', { name: UI.expand }).first().click();
        await page.waitForTimeout(60);
      }
      await said;
    }
  }

  test('past 300 nodes the view says it is crowded, and the table lists everything in pages of 200', async ({ page }) => {
    test.setTimeout(120_000);
    await pastAThousand(page);
    const firstPage = await page.getByRole('row').count();
    expect(firstPage).toBe(201); // 200 rows and the header
    await page.getByRole('button', { name: 'Show more rows' }).click();
    expect(await page.getByRole('row').count()).toBe(401);
  });

  test('past 1,000 the picture stops at 1,000 and says it shows only part of the view', async ({ page }) => {
    test.setTimeout(120_000);
    await pastAThousand(page);
    await page.getByRole('button', { name: UI.showGraph }).click();
    await expect.poll(async () => (await drawnNodeIds(page)).length).toBeGreaterThan(900);
    expect((await drawnNodeIds(page)).length).toBeLessThanOrEqual(1000);
  });

  test('the view ceiling: past 5,000 nodes it says the view is full instead of asking again', async ({ page }) => {
    test.setTimeout(240_000);
    await openExplorer(page, '/?node=block:b0000', { dense: true });
    await waitForNodes(page, 61);
    await page.getByRole('button', { name: UI.showList }).click();
    for (let i = 1; i <= 120 && !(await page.getByText('This view is full.').count()); i++) {
      await page.getByRole('button', { name: UI.expand }).first().click();
      await page.waitForTimeout(40);
    }
    await expect(page.getByText('This view is full. Open a node to start a new one.')).toBeVisible();
  });
});
