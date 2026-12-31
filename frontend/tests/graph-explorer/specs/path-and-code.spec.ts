import { expect, test } from '@playwright/test';
import en from '../../../lib/i18n/locales/en-US.json';
import { drawnNodeIds, nodePoint, fake, idle, openExplorer, urlParams, waitForNodes } from './helpers';

const HUB = 'block:b0000';

test.describe('counts, paths and code', () => {
  test('a group heading says how many links there are, not how many were read', async ({ page }) => {
    await openExplorer(page, `/?node=${HUB}`);
    await waitForNodes(page, 11);
    const callers = await fake(page, (f) => f.visibleNeighbours('block:b0000', 'inbound', false, ['CALLS']));
    const row = page.getByRole('region', { name: en.graph.ui.details }).getByRole('button', { name: new RegExp(en.graph.group.in.calls) });
    await expect(row).toContainText(String(callers.length));
    await expect(row).not.toContainText('+');
  });

  test('find how a symbol connects: start on one, pick another, read the hops, and go back', async ({ page }) => {
    await openExplorer(page, '/?node=block:b0001');
    await waitForNodes(page, 3);
    await idle(page);
    const panel = page.getByRole('region', { name: en.graph.ui.details });
    await panel.getByRole('button', { name: en.graph.path.start }).click();
    await expect(page.getByText(/Finding how fn_1 connects/)).toBeVisible();
    // A node fn_1 calls: the path is one hop, read from the panel.
    const callees = await fake(page, (f) => f.visibleNeighbours('block:b0001', 'outbound', false, ['CALLS']));
    const target = (await drawnNodeIds(page)).find((id) => callees.includes(id))!;
    const point = await nodePoint(page, target);
    await page.mouse.click(point!.x, point!.y);
    await page.getByRole('button', { name: en.graph.path.toHere }).click();
    const summary = page.getByRole('region', { name: /^How fn_1 reaches/ });
    await expect(summary).toBeVisible();
    await expect(summary.getByRole('listitem')).toHaveCount(1);
    await expect(summary.getByRole('listitem')).toContainText(`fn_1 ${en.graph.link.CALLS.out}`);
    await expect.poll(async () => (await drawnNodeIds(page)).sort()).toEqual(['block:b0001', target].sort());
    expect(urlParams(page).get('node')).toBe('block:b0001');
    await summary.getByRole('button', { name: en.graph.path.back }).click();
    await waitForNodes(page, 3);
    await expect(page.getByRole('region', { name: /^How fn_1 reaches/ })).toHaveCount(0);
  });

  test('a symbol shows its code with a link to it, and a link shows the line it was found on', async ({ page }) => {
    await openExplorer(page, '/?node=block:b0001');
    await waitForNodes(page, 3);
    const code = page.getByRole('region', { name: en.graph.ui.details }).getByLabel(en.graph.code.title);
    await expect(code).toContainText('line 13 of file_0.py');
    await expect(page.getByRole('link', { name: new RegExp(en.graph.code.open) })).toHaveAttribute('href', /file_0\.py#L13-/);
  });
});
