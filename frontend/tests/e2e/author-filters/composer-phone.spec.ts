/**
 * J-C3 (TS-UIC-04, gap G-10): at 375 px, Filters is reachable from the "..." menu, the filters fit the screen,
 * and the controls a finger uses are at least 44 px.
 */
import { devices, expect, test } from '@playwright/test';
import { toHundredths, touchBox } from '../helpers/touch.helper';
import { ARJUN, ask, closeFilters, pickAuthor, serveComposerWorld } from './support/composer-world';
import { shoot } from './support/shots';

test.use({ ...devices['iPhone 13'], defaultBrowserType: 'chromium', viewport: { width: 375, height: 812 } });

/** The tap area: the box, or the 44 px overlay `touch-hit` lays over it on a touch screen. */
async function tapSize(locator: import('@playwright/test').Locator) {
  return locator.evaluate((el) => {
    const box = el.getBoundingClientRect();
    const after = getComputedStyle(el, '::after');
    const w = parseFloat(after.width) || 0;
    const h = parseFloat(after.height) || 0;
    return { width: Math.max(box.width, w), height: Math.max(box.height, h) };
  });
}

test.describe('Composer filters on a phone @smoke', () => {
  test('J-C3: Filters from the overflow menu, fitting the screen, 44 px targets', async ({ page }) => {
    const world = await serveComposerWorld(page);
    await page.goto('/chat');
    await page.getByRole('button', { name: 'More options' }).click();
    const row = page.getByTestId('mobile-composer-filters');
    await expect(row).toBeVisible();
    expect((await touchBox(row)).height).toBeGreaterThanOrEqual(44);
    await row.click();
    const panel = page.getByTestId('composer-filters-panel');
    await expect(panel).toBeVisible();
    const box = await panel.boundingBox();
    expect(box).not.toBeNull();
    expect(box!.x).toBeGreaterThanOrEqual(0);
    expect(box!.x + box!.width).toBeLessThanOrEqual(375);
    await pickAuthor(page, 'ar', ARJUN.name);
    await shoot(page, 'phone-sheet');
    await closeFilters(page);

    const chips = page.getByTestId('composer-filters-row');
    await expect(chips.getByRole('button', { name: `Author is ${ARJUN.name}` })).toBeVisible();
    const clear = chips.getByRole('button', { name: 'Clear Author filter' });
    const size = await tapSize(clear);
    expect(toHundredths(size.width)).toBeGreaterThanOrEqual(44);
    expect(toHundredths(size.height)).toBeGreaterThanOrEqual(44);
    const rowBox = await chips.boundingBox();
    expect(rowBox!.x + rowBox!.width).toBeLessThanOrEqual(375);
    await shoot(page, 'phone-chips');

    await ask(page, 'pricing');
    await expect.poll(() => world.sent.length).toBe(1);
    expect((world.sent[0].filters as Record<string, unknown>).people).toEqual([{ roles: ['author'], ids: [ARJUN.id] }]);

    // A chip opens the sheet straight on the filters.
    await chips.getByRole('button', { name: `Author is ${ARJUN.name}` }).click();
    await expect(page.getByTestId('composer-filters-panel')).toBeVisible();
  });
});
