import { expect, test } from '@playwright/test';
import { drawnEdgeTypes, drawnNodeIds, nodePoint, drawnSelected, direction, fake, fileOfId, idle, nameOfId, openExplorer, rowName, tableLabels, urlParams, waitForNodes, FOCUS_BADGE, UI } from './helpers';

const HUB = 'block:b0000';

test.describe('paging, table and trail', () => {
  test('each group\'s "Load more" reaches every caller, callee and subclass exactly once, then goes away', async ({ page }) => {
    await openExplorer(page, `/?node=${HUB}`);
    await waitForNodes(page, 11);
    const more = page.getByRole('button', { name: UI.more, exact: true });
    for (let i = 0; i < 80 && (await more.count()); i++) {
      await more.first().click();
      await idle(page);
    }
    await expect(more).toHaveCount(0);
    const drawn = await drawnNodeIds(page);
    const wanted = await fake(page, (f) => f.visibleNeighbours('block:b0000', 'any', false));
    expect(new Set(drawn).size).toBe(drawn.length);
    expect(drawn.sort()).toEqual([HUB, ...wanted].sort());
  });

  test('the table lists the same nodes as the picture, the centre first, each saying what it is to the centre', async ({ page }) => {
    await openExplorer(page, '/?node=block:b0001');
    await waitForNodes(page, 2);
    const drawn = (await drawnNodeIds(page)).length;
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
    const before = await drawnNodeIds(page);
    await page.getByRole('button', { name: UI.showList }).click();
    const row = page.getByRole('row').filter({ hasNot: page.getByText(FOCUS_BADGE, { exact: true }) }).nth(1);
    const name = await rowName(row);
    await row.getByRole('button', { name: UI.expand }).click();
    await page.getByRole('button', { name: UI.showGraph }).click();
    await expect.poll(async () => (await drawnNodeIds(page)).length).toBeGreaterThan(before.length);
    const after = await drawnNodeIds(page);
    expect(before.filter((id) => !after.includes(id))).toEqual([]); // every earlier node is still drawn
    await page.getByRole('button', { name: UI.showList }).click();
    // Read once, a node's links are on screen: it does not offer to show them again, and neither does the centre.
    await expect(page.getByRole('row').filter({ hasText: name }).first().getByRole('button', { name: UI.expand })).toHaveCount(0);
    await expect(page.getByRole('row').nth(1).getByRole('button', { name: UI.expand })).toHaveCount(0);
  });

  test('Open makes a new view; the browser\'s Back and Forward return to each and the URL follows', async ({ page }) => {
    await openExplorer(page, '/?node=block:b0001');
    await waitForNodes(page, 2);
    await page.getByRole('button', { name: UI.showList }).click();
    const row = page.getByRole('row').filter({ hasNot: page.getByText(FOCUS_BADGE, { exact: true }) }).nth(1);
    await row.getByRole('button', { name: UI.open }).click();
    await expect.poll(() => urlParams(page).get('node')).not.toBe('block:b0001');
    const second = urlParams(page).get('node');
    await page.goBack();
    await expect.poll(() => urlParams(page).get('node')).toBe('block:b0001');
    await page.goForward();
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
    await page.goForward();
    await expect.poll(() => urlParams(page).get('node')).toBe(second);
  });

  test('Back onto an item that is no longer available keeps the view and says so; the next Back lands on one that is', async ({ page }) => {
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
    const [first, middle, last] = trail;
    expect(new Set(trail.map(fileOfId)).size).toBe(3);
    await fake(page, (f, file) => f.revoked.add(file), fileOfId(middle));
    const entries = await page.evaluate(() => history.length);
    await page.goBack();
    // The view stays where it was, and the address with it: nothing names the item that went.
    await expect(page.getByText(UI.notAvailable)).toBeVisible();
    await idle(page);
    await expect.poll(() => urlParams(page).get('node')).toBe(last);
    await expect(page.getByRole('row').filter({ has: page.getByText(FOCUS_BADGE, { exact: true }) })).toContainText(nameOfId(last));
    await expect(page.getByRole('alert').filter({ hasText: nameOfId(middle) })).toHaveCount(0);
    await expect(page.getByRole('status').filter({ hasText: nameOfId(middle) })).toHaveCount(0);
    // The entry the browser landed on is the visit: its address is corrected in place, with no new entry on top of it.
    expect(await page.evaluate(() => history.length)).toBe(entries);
    await page.goBack();
    await expect.poll(() => urlParams(page).get('node')).toBe(first);
    await idle(page);
    await expect(page.getByText(UI.notAvailable)).toHaveCount(0);
    expect((await tableLabels(page)).length).toBeGreaterThan(1);
    expect(await page.evaluate(() => history.length)).toBe(entries);
    // Nothing was pushed over the entries ahead, so Forward still reaches the last node.
    await page.goForward();
    await expect.poll(() => urlParams(page).get('node')).toBe(last);
    await idle(page);
    expect(await tableLabels(page)).not.toContain(nameOfId(middle));
  });

  test('the "Used by" filter shows only what points at the centre and re-opens the view; a failed re-open puts the filter back', async ({ page }) => {
    await openExplorer(page, `/?node=${HUB}`);
    await waitForNodes(page, 11);
    await direction(page, 'inbound').click();
    await expect.poll(() => urlParams(page).get('dir')).toBe('inbound');
    await idle(page);
    await expect.poll(async () => (await drawnEdgeTypes(page)).length > 0).toBe(true);
    await fake(page, (f) => (f.outage = true));
    await direction(page, 'outbound').click();
    await expect(page.getByRole('button', { name: 'Retry' })).toBeVisible();
    await expect(direction(page, 'inbound')).toHaveAttribute('aria-checked', 'true');
    expect(urlParams(page).get('dir')).toBe('inbound');
  });

  test('clicking a node selects it and the panel shows it; Escape clears it', async ({ page }) => {
    await openExplorer(page, '/?node=block:b0001');
    await waitForNodes(page, 2);
    const ids = await drawnNodeIds(page);
    const target = ids.find((id) => id !== 'block:b0001')!;
    const point = await nodePoint(page, target);
    await page.mouse.click(point!.x, point!.y);
    await expect.poll(() => drawnSelected(page)).toEqual([target]);
    await page.keyboard.press('Escape');
    await expect.poll(() => drawnSelected(page)).toEqual([]);
  });
});
