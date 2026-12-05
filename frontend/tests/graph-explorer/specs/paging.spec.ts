import { expect, test } from '@playwright/test';
import { cyEdgeCount, cyNodeIds, cyNodePoint, cySelected, direction, fake, fileOfId, idle, openExplorer, rowName, tableLabels, urlParams, waitForNodes, FOCUS_BADGE, UI } from './helpers';

const HUB = 'block:b0000';

test.describe('paging, table and trail', () => {
  test('each group\'s "Show more" reaches every caller, callee and subclass exactly once, then goes away', async ({ page }) => {
    await openExplorer(page, `/?node=${HUB}`);
    await waitForNodes(page, 11);
    const more = page.getByRole('button', { name: UI.more, exact: true });
    for (let i = 0; i < 80 && (await more.count()); i++) {
      await more.first().click();
      await idle(page);
    }
    await expect(more).toHaveCount(0);
    const drawn = await cyNodeIds(page);
    const wanted = await fake(page, (f) => f.visibleNeighbours('block:b0000', 'any', false));
    expect(new Set(drawn).size).toBe(drawn.length);
    expect(drawn.sort()).toEqual([HUB, ...wanted].sort());
  });

  test('the table lists the same nodes as the picture, the centre first, each saying what it is to the centre', async ({ page }) => {
    await openExplorer(page, '/?node=block:b0001');
    await waitForNodes(page, 2);
    const drawn = (await cyNodeIds(page)).length;
    await page.getByRole('button', { name: UI.showList }).click();
    const labels = await tableLabels(page);
    expect(labels.length).toBe(drawn);
    expect(labels[0]).toBe('fn_1');
    await expect(page.getByRole('row').nth(1)).toContainText(FOCUS_BADGE);
    await expect(page.getByRole('row').nth(2)).toContainText(/(calls|called by) fn_1/);
    await page.getByRole('button', { name: UI.showGraph }).click();
    await waitForNodes(page, drawn);
  });

  test('showing a node\'s links adds them in place, and the node no longer offers to', async ({ page }) => {
    await openExplorer(page, '/?node=block:b0001');
    await waitForNodes(page, 2);
    const before = await cyNodeIds(page);
    await page.getByRole('button', { name: UI.showList }).click();
    const row = page.getByRole('row').filter({ hasNot: page.getByText(FOCUS_BADGE, { exact: true }) }).nth(1);
    const name = await rowName(row);
    await row.getByRole('button', { name: UI.expand }).click();
    await page.getByRole('button', { name: UI.showGraph }).click();
    await expect.poll(async () => (await cyNodeIds(page)).length).toBeGreaterThan(before.length);
    const after = await cyNodeIds(page);
    expect(before.filter((id) => !after.includes(id))).toEqual([]); // every earlier node is still drawn
    await page.getByRole('button', { name: UI.showList }).click();
    // Read once, a node's links are on screen: it does not offer to show them again, and neither does the centre.
    await expect(page.getByRole('row').filter({ hasText: name }).first().getByRole('button', { name: UI.expand })).toHaveCount(0);
    await expect(page.getByRole('row').nth(1).getByRole('button', { name: UI.expand })).toHaveCount(0);
  });

  test('Open makes a new view; Back and Forward walk the trail and the URL follows', async ({ page }) => {
    await openExplorer(page, '/?node=block:b0001');
    await waitForNodes(page, 2);
    await page.getByRole('button', { name: UI.showList }).click();
    const row = page.getByRole('row').filter({ hasNot: page.getByText(FOCUS_BADGE, { exact: true }) }).nth(1);
    await row.getByRole('button', { name: UI.open }).click();
    await expect.poll(() => urlParams(page).get('node')).not.toBe('block:b0001');
    const second = urlParams(page).get('node');
    await page.getByRole('button', { name: 'Back' }).click();
    await expect.poll(() => urlParams(page).get('node')).toBe('block:b0001');
    await page.getByRole('button', { name: 'Forward' }).click();
    await expect.poll(() => urlParams(page).get('node')).toBe(second);
  });

  test("the browser's Back and Forward follow the centre, and a filter change is not a step", async ({ page }) => {
    await openExplorer(page, '/?node=block:b0001');
    await waitForNodes(page, 2);
    await page.getByRole('button', { name: UI.showList }).click();
    await page.getByRole('row').filter({ hasNot: page.getByText(FOCUS_BADGE, { exact: true }) }).nth(1).getByRole('button', { name: UI.open }).click();
    await expect.poll(() => urlParams(page).get('node')).not.toBe('block:b0001');
    const second = urlParams(page).get('node');
    await page.getByRole('radio', { name: UI.usedBy }).click();
    await expect.poll(() => urlParams(page).get('dir')).not.toBeNull();
    await page.goBack(); // undoes the Open, not the filter
    await expect.poll(() => urlParams(page).get('node')).toBe('block:b0001');
    await expect(page.getByRole('row').filter({ has: page.getByText(FOCUS_BADGE, { exact: true }) })).toContainText('fn_1');
    await expect(page.getByRole('button', { name: 'Forward' })).toBeEnabled(); // the trail kept the step it went Back from
    await page.goForward();
    await expect.poll(() => urlParams(page).get('node')).toBe(second);
  });

  test('Back skips a trail entry that is no longer available and lands on one that is', async ({ page }) => {
    await openExplorer(page, '/?node=block:b0001');
    await waitForNodes(page, 2);
    await page.getByRole('button', { name: UI.showList }).click();
    const trail = ['block:b0001'];
    for (let step = 0; step < 2; step++) {
      const before = urlParams(page).get('node');
      const used = trail.map(fileOfId);
      // Open a node from a file no earlier node is in, so revoking one file takes away exactly one trail entry.
      const index = await page.getByRole('row').evaluateAll(
        (rows, [usedFiles, badge]) =>
          rows.findIndex((row, i) => {
            const name = row.querySelector('th span')?.textContent ?? '';
            const n = Number(name.replace(/\D/g, ''));
            const centre = (row.querySelector('th')?.textContent ?? '').includes(badge);
            return i > 0 && !centre && name.length > 0 && !usedFiles.includes(Math.floor(n / 25));
          }),
        [used, FOCUS_BADGE] as const,
      );
      expect(index).toBeGreaterThan(0);
      await page.getByRole('row').nth(index).getByRole('button', { name: UI.open }).click();
      await expect.poll(() => urlParams(page).get('node')).not.toBe(before);
      trail.push(urlParams(page).get('node')!);
      await idle(page);
    }
    const [first, middle] = trail;
    expect(new Set(trail.map(fileOfId)).size).toBe(3);
    await fake(page, (f, file) => f.revoked.add(file), fileOfId(middle));
    const entries = await page.evaluate(() => history.length);
    await page.getByRole('button', { name: 'Back' }).click();
    await expect.poll(() => urlParams(page).get('node')).toBe(first);
    await expect(page.getByRole('alert')).toHaveCount(0);
    await idle(page);
    expect((await tableLabels(page)).length).toBeGreaterThan(1);
    // The skip is one step in the browser's history, and the browser's Back returns to where it left from.
    expect(await page.evaluate(() => history.length)).toBe(entries + 1);
    await page.goBack();
    await expect.poll(() => urlParams(page).get('node')).toBe(trail[2]);
    await idle(page);
    await expect(page.getByRole('row').filter({ has: page.getByText(FOCUS_BADGE, { exact: true }) })).toBeVisible();
    // The entry the browser landed on is the visit: its address is corrected in place, with no new entry on top of it.
    await expect.poll(() => urlParams(page).get('at')).toBe('1');
    expect(await page.evaluate(() => history.length)).toBe(entries + 1);
    // Nothing was pushed over the entry we came back to, so Forward still reaches the node the skip landed on.
    await page.goForward();
    await expect.poll(() => urlParams(page).get('node')).toBe(first);
    await page.goBack();
    await expect.poll(() => urlParams(page).get('node')).toBe(trail[2]);
    await idle(page);
    // Back past the skip: the skipped node is gone, so the centre stays, and still nothing is pushed.
    await page.goBack();
    await idle(page);
    await expect.poll(() => urlParams(page).get('node')).toBe(trail[2]);
    expect(await page.evaluate(() => history.length)).toBe(entries + 1);
  });

  test('the "Used by" filter shows only what points at the centre and re-opens the view; a failed re-open puts the filter back', async ({ page }) => {
    await openExplorer(page, `/?node=${HUB}`);
    await waitForNodes(page, 11);
    await direction(page, 'inbound').click();
    await expect.poll(() => urlParams(page).get('dir')).toBe('inbound');
    await idle(page);
    await expect.poll(async () => (await cyEdgeCount(page)) > 0).toBe(true);
    await fake(page, (f) => (f.outage = true));
    await direction(page, 'outbound').click();
    await expect(page.getByRole('button', { name: 'Retry' })).toBeVisible();
    await expect(direction(page, 'inbound')).toHaveAttribute('aria-checked', 'true');
    expect(urlParams(page).get('dir')).toBe('inbound');
  });

  test('clicking a node selects it and the panel shows it; Escape clears it', async ({ page }) => {
    await openExplorer(page, '/?node=block:b0001');
    await waitForNodes(page, 2);
    const ids = await cyNodeIds(page);
    const target = ids.find((id) => id !== 'block:b0001')!;
    const point = await cyNodePoint(page, target);
    await page.mouse.click(point!.x, point!.y);
    await expect.poll(() => cySelected(page)).toEqual([target]);
    await page.keyboard.press('Escape');
    await expect.poll(() => cySelected(page)).toEqual([]);
  });
});
