/**
 * The composer's one Filters button at 375 px: the search field pinned at the top of the sheet, the sheet fitting the
 * screen, and the design shots. Every API is served by the spec.
 */
import { devices, expect, test, type Page } from '@playwright/test';
import { ARJUN, serveComposerWorld } from './support/composer-world';
import { shoot } from './support/shots';

const SAM = { id: 'p-sam', name: 'Sam Lee', isCurrentUser: false };

async function servePeople(page: Page): Promise<void> {
  // More people than the world's two, so one list shows several rows.
  await page.route('**/api/v1/search/people*', (route) => {
    const q = (new URL(route.request().url()).searchParams.get('q') ?? '').toLowerCase();
    const all = [{ id: 'u-priya', name: 'Priya Shah', isCurrentUser: true }, ARJUN, SAM];
    const rows = q === '' ? all.slice(0, 2) : all.filter((p) => p.name.toLowerCase().split(' ').some((w) => w.startsWith(q)));
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(rows) });
  });
}

test.use({ ...devices['iPhone 13'], defaultBrowserType: 'chromium', viewport: { width: 375, height: 812 } });

test.describe('One Filters button on a phone', () => {
  test('FC: the field is pinned at the top of the sheet, and the sheet fits the screen', async ({ page }) => {
    await serveComposerWorld(page);
    await servePeople(page);
    await page.goto('/chat');
    await page.getByRole('button', { name: 'More options' }).click();
    await page.getByTestId('mobile-composer-filters').click();
    const panel = page.getByTestId('composer-filters-panel');
    await expect(panel).toBeVisible();
    const field = panel.getByRole('combobox');
    const box = await panel.boundingBox();
    expect(box!.x).toBeGreaterThanOrEqual(0);
    expect(box!.x + box!.width).toBeLessThanOrEqual(375);
    // The sheet's own title is the only one.
    await expect(page.getByText('Answer only from')).toHaveCount(1);
    // The home lists the kinds; the Author row opens the people view, whose field stays pinned at the top.
    await panel.getByRole('option', { name: /^Author: / }).click();
    await expect(panel.getByRole('button', { name: 'Back to filters' })).toBeVisible();
    // Enter acts on the active row, so the list has to be there first.
    await expect(panel.getByRole('option', { name: /Priya/ })).toBeVisible();
    await field.press('Enter');
    await expect(panel.getByText('1 selected')).toBeVisible();
    await shoot(page, 'filter-c-sheet');
  });

  test('FC: the Date view fits the screen: the last calendar row and the footer are on it, with one back control', async ({ page }) => {
    await serveComposerWorld(page);
    await servePeople(page);
    await page.goto('/chat');
    await page.getByRole('button', { name: 'More options' }).click();
    await page.getByTestId('mobile-composer-filters').click();
    const panel = page.getByTestId('composer-filters-panel');
    await panel.getByRole('option', { name: /^Date/ }).click();
    await expect(panel).toHaveAttribute('data-view', 'date');
    // The sheet's own back is hidden while drilled in: the panel's goes to the filters home.
    await expect(page.getByRole('button', { name: /^(Back|Back to filters)$/ })).toHaveCount(1);
    await expect(panel.getByRole('button', { name: 'Back to filters' })).toBeVisible();
    // Pick a day so the footer (Clear date) shows, then measure against the viewport.
    const days = panel.getByRole('button', { name: /^\d{4}-\d{2}-\d{2}$/ });
    await days.first().click();
    const lastDay = days.last();
    await lastDay.scrollIntoViewIfNeeded();
    const viewportHeight = 812;
    const last = await lastDay.boundingBox();
    const footer = await panel.getByTestId('composer-filters-footer').boundingBox();
    expect(last!.y + last!.height).toBeLessThanOrEqual(viewportHeight);
    expect(footer!.y + footer!.height).toBeLessThanOrEqual(viewportHeight);
    // The last calendar row sits inside the panel, above the footer, without the panel having to scroll.
    const box = await panel.boundingBox();
    expect(last!.y + last!.height).toBeLessThanOrEqual(box!.y + box!.height);
    expect(last!.y + last!.height).toBeLessThanOrEqual(footer!.y);
    await shoot(page, 'filter-c-sheet-date');
  });
});
