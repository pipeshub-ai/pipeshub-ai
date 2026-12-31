import { expect, test } from '@playwright/test';
import en from '../../../lib/i18n/locales/en-US.json';
import { edgePoint, drawnEdgeTypes, drawnNodeIds, nodePoint, fake, idle, openExplorer, urlParams, waitForNodes, UI } from './helpers';

// Class_0 (b0000) is called by many functions and extended by every other class: two kinds of link to tell apart.
const HUB = 'block:b0000';

test.describe('kinds of link', () => {
  test('a hub\'s callers and its subclasses each get their own group, so neither hides the other', async ({ page }) => {
    await openExplorer(page, `/?node=${HUB}`);
    await waitForNodes(page, 11);
    const types = await drawnEdgeTypes(page);
    expect(types).toContain('CALLS');
    expect(types).toContain('INHERITS');
    // The panel lists the three groups (called by, subtypes, calls) with their true counts, and offers the next page of each that has one.
    const panel = page.getByRole('region', { name: en.graph.ui.details });
    for (const group of [en.graph.group.in.calls, en.graph.group.in.types, en.graph.group.out.calls]) await expect(panel.getByRole('button', { name: new RegExp(`^${group}`) })).toBeVisible();
    expect(await panel.getByRole('button', { name: UI.more, exact: true }).count()).toBeGreaterThanOrEqual(2);
    const subclasses = await fake(page, (f) => f.visibleNeighbours('block:b0000', 'inbound', false, ['INHERITS']));
    await expect(panel.getByRole('button', { name: new RegExp(en.graph.group.in.types) })).toContainText(String(subclasses.length));
    await expect(panel.getByRole('button', { name: new RegExp(en.graph.group.in.calls) })).not.toContainText('+');
  });

  test('pointing at a link says what kind it is; clicking it shows where it was found', async ({ page }) => {
    await openExplorer(page, `/?node=${HUB}`);
    await waitForNodes(page, 11);
    await idle(page);
    const link = await edgePoint(page, 'INHERITS');
    expect(link).not.toBeNull();
    await page.mouse.move(link!.x, link!.y);
    await expect(page.getByRole('tooltip')).toContainText(en.graph.link.INHERITS.out);
    await page.mouse.click(link!.x, link!.y);
    const panel = page.getByRole('region', { name: en.graph.edge.title });
    await expect(panel).toContainText(en.graph.link.INHERITS.out);
    await expect(panel).toContainText(en.graph.confidence.EXTRACTED);
    await expect(panel).toContainText(/src\/mod_\d+\/file_\d+\.py:\d+/);
    // Clicking one end of the link selects that node instead.
    await panel.getByRole('button', { name: /Class_0/ }).click();
    await expect(page.getByRole('heading', { level: 2, name: 'Class_0' })).toBeVisible();
  });

  test('the legend is the filter: hiding inheritance takes its links and group away and writes it to the address', async ({ page }) => {
    await openExplorer(page, `/?node=${HUB}`);
    await waitForNodes(page, 11);
    const chip = page.getByRole('button', { name: new RegExp(`^${en.graph.family.types}`) });
    await expect(chip).toHaveAttribute('aria-pressed', 'true');
    await chip.click();
    await idle(page);
    await expect(chip).toHaveAttribute('aria-pressed', 'false');
    await expect.poll(async () => (await drawnEdgeTypes(page)).includes('INHERITS')).toBe(false);
    expect(urlParams(page).get('types')?.split(',')).not.toContain('INHERITS');
    await chip.click();
    await idle(page);
    // Back to the default set: the address carries no filter at all.
    await expect.poll(() => urlParams(page).has('types')).toBe(false);
    await expect.poll(async () => (await drawnEdgeTypes(page)).includes('INHERITS')).toBe(true);
  });

  test('a node\'s menu on the picture reads a group\'s next page into the same group', async ({ page }) => {
    await openExplorer(page, `/?node=${HUB}`);
    await waitForNodes(page, 11);
    await idle(page);
    const before = await drawnNodeIds(page);
    const point = await nodePoint(page, HUB);
    await page.mouse.click(point!.x, point!.y, { button: 'right' });
    await page.getByRole('menuitem', { name: `${UI.more}: ${en.graph.group.in.calls}` }).click();
    await expect.poll(async () => (await drawnNodeIds(page)).length).toBeGreaterThanOrEqual(before.length + 10);
    const after = await drawnNodeIds(page);
    expect(before.filter((id) => !after.includes(id))).toEqual([]);
    const callers = await fake(page, (f) => f.visibleNeighbours('block:b0000', 'inbound', false, ['CALLS']));
    // A class can both call Class_0 and extend it, so it may already be on screen in the other group.
    expect(after.filter((id) => callers.includes(id)).length).toBeGreaterThanOrEqual(Math.min(20, callers.length));
  });

  test('"Show only" from the panel opens the view on one kind of link, on one side', async ({ page }) => {
    await openExplorer(page, `/?node=${HUB}`);
    await waitForNodes(page, 11);
    await page.getByRole('region', { name: en.graph.ui.details }).getByRole('button', { name: new RegExp(en.graph.group.in.types) }).click();
    await expect.poll(() => urlParams(page).get('dir')).toBe('inbound');
    await expect.poll(() => urlParams(page).get('types')).toBe('INHERITS,IMPLEMENTS,OVERRIDES');
    await idle(page);
    expect(new Set(await drawnEdgeTypes(page))).toEqual(new Set(['INHERITS']));
    await expect(page.getByRole('radio', { name: UI.usedBy })).toHaveAttribute('aria-checked', 'true');
  });
});
