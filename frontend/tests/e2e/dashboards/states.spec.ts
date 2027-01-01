/**
 * The dashboards page in a browser: every state of a tile with its words, no accessibility violation, everything by
 * keyboard, a table for every chart, and nothing wider than the screen. AF_THEME=dark runs it in the dark theme.
 */
import { expect as base, test, type Page } from '@playwright/test';
import { shoot } from '../author-filters/support/shots';
import { expectAccessible, slowDown } from './support/accessible';
import { EVERYDAY, STATES, TITLE, serveDashboards } from './support/dashboards-world';

// The first look at a page waits for all of its scripts, which takes a busy machine longer than the usual five seconds.
const expect = base.configure({ timeout: 30_000 });

const PAGE = '/dashboards/?dashboardId=d-1';
const DESKTOP = { width: 1280, height: 900 };
const PHONE = { width: 375, height: 812 };

/** A tile, by its title. */
const tile = (page: Page, title: string) => page.getByRole('region', { name: title, exact: true }).first();

const sideways = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);

for (const [name, viewport] of [['desktop', DESKTOP], ['phone', PHONE]] as const) {
  test.describe(name, () => {
    test.use({ viewport, hasTouch: name === 'phone', isMobile: name === 'phone' });

    test('an everyday dashboard: what it shows, how old it is, no violation, no sideways scroll', async ({ page }) => {
      const world = await serveDashboards(page, EVERYDAY);
      await page.goto(PAGE);
      await expect(page.getByRole('heading', { name: TITLE })).toBeVisible();
      await expect(tile(page, 'Past due').getByText('7', { exact: true })).toBeVisible();
      await expect(tile(page, 'Due this week').getByText('Nothing matches.')).toBeVisible();
      await expect(tile(page, 'Points left').getByText('No value for Points: 60 of 100')).toBeVisible();
      await expect(page.getByText('Showing what you can open')).toBeVisible();
      await expect(page.getByText('Jira synced 40 minutes ago')).toBeVisible();
      await expect(page.getByText('GitHub: last sync not known')).toBeVisible();
      await expect(tile(page, 'The tickets').getByRole('link', { name: 'Payment retries fail in Safari' })).toHaveAttribute('href', '/record/r1');
      // The text tile asks for nothing.
      expect(world.asked.map((a) => a.tiles)).toEqual([['t1', 't2', 't3', 't4', 't5', 't6']]);
      expect(await sideways(page)).toBeLessThanOrEqual(0);
      await expectAccessible(page);
      await shoot(page, 'dashboard');
    });

    test('every other state says what it is, without a violation', async ({ page }) => {
      await serveDashboards(page, STATES);
      await page.goto(PAGE);
      for (const state of STATES) {
        const shown = tile(page, state.definition.title ?? 'Tile');
        for (const words of state.words) await expect(shown.getByText(words, { exact: true })).toBeVisible();
      }
      expect(await sideways(page)).toBeLessThanOrEqual(0);
      await expectAccessible(page);
      await shoot(page, 'dashboard-states');
    });

    for (const reader of [false, true]) {
      test(`the title has room beside the buttons${reader ? ' of somebody who only reads it' : ''}`, async ({ page }) => {
        await serveDashboards(page, EVERYDAY, { reader });
        await page.goto(PAGE);
        if (reader) await expect(page.getByRole('button', { name: `Pin ${TITLE}` })).toBeVisible();
        const heading = page.getByRole('heading', { name: TITLE, exact: true });
        await expect(heading).toBeVisible();
        const title = await heading.boundingBox();
        const first = await page.getByRole('button', { name: 'Refresh', exact: true }).boundingBox();
        expect(title!.width).toBeGreaterThan(name === 'phone' ? 60 : 120);
        expect(title!.x + title!.width).toBeLessThanOrEqual(first!.x);
        expect(await sideways(page)).toBeLessThanOrEqual(0);
        await expectAccessible(page);
        await shoot(page, `dashboard-head-${reader ? 'reader' : 'owner'}`);
      });
    }

    test('the list: found by search, no violation, no sideways scroll', async ({ page }) => {
      await serveDashboards(page, EVERYDAY);
      await page.goto('/dashboards/');
      await expect(page.getByRole('link', { name: TITLE })).toBeVisible();
      await expect(page.getByRole('navigation', { name: 'Files or dashboards' }).getByRole('link', { name: 'Dashboards' })).toHaveAttribute('aria-current', 'page');
      expect(await sideways(page)).toBeLessThanOrEqual(0);
      await expectAccessible(page);
      await shoot(page, 'dashboards-list');
      await page.getByRole('textbox', { name: 'Search dashboards' }).fill('releases');
      await expect(page.getByRole('link', { name: TITLE })).toHaveCount(0);
      await expect(page.getByRole('link', { name: 'Releases of this quarter' })).toBeVisible();
    });
  });
}

test.describe('on a phone', () => {
  test.use({ viewport: PHONE, hasTouch: true, isMobile: true });

  test('everything to press is at least 44 px', async ({ page }) => {
    await serveDashboards(page, EVERYDAY);
    await page.goto(PAGE);
    await expect(page.getByRole('button', { name: 'Show more' })).toBeVisible();
    const small = await page.evaluate(() => {
      return [...document.querySelectorAll<HTMLElement>('main button, main a, main [role="combobox"]')]
        // A link inside a line of a table is text.
        .filter((el) => !el.closest('table') && el.offsetParent !== null)
        .map((el) => {
          // `.touch-hit` widens the tap area with a pseudo element.
          const after = getComputedStyle(el, '::after');
          const box = el.getBoundingClientRect();
          const tap = (side: 'width' | 'height') => Math.max(box[side], after.content === 'none' ? 0 : parseFloat(after[side]) || 0);
          return { name: el.getAttribute('aria-label') ?? el.textContent, width: tap('width'), height: tap('height') };
        })
        .filter((el) => el.width < 44 || el.height < 44);
    });
    expect(small).toEqual([]);
  });
});

test.describe('states over time', () => {
  test.use({ viewport: DESKTOP });

  test('before the first answer: a placeholder, no number, no violation', async ({ page }) => {
    await serveDashboards(page, [{ definition: { type: 'number', title: 'Past due', width: 'third' }, result: 'slow' }]);
    await page.goto(PAGE);
    await expect(tile(page, 'Past due')).toHaveAttribute('aria-busy', 'true');
    expect(await tile(page, 'Past due').textContent()).not.toMatch(/\d/);
    await expectAccessible(page);
  });

  test('a workspace that cannot serve dashboards: one page, and an administrator reads what is missing', async ({ page }) => {
    await serveDashboards(page, EVERYDAY, { admin: true });
    await page.route('**/api/v1/dashboards/capabilities', (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ available: false, reasons: ['switched_off'] }) }));
    await page.goto(PAGE);
    await expect(page.getByText('Dashboards are not available in this workspace yet.')).toBeVisible();
    await expect(page.getByText('Exact record queries are turned off in Labs.')).toBeVisible();
    await expectAccessible(page);
  });

  test('a refresh that failed keeps the values and says since when; a refusal clears everything', async ({ page }) => {
    const world = await serveDashboards(page, EVERYDAY);
    await page.goto(PAGE);
    await expect(tile(page, 'Past due').getByText('7', { exact: true })).toBeVisible();
    world.failWith(500);
    await page.getByRole('button', { name: 'Refresh', exact: true }).click();
    await expect(tile(page, 'Past due').getByText(/^Could not refresh\. Values from .+\.$/)).toBeVisible();
    await expect(tile(page, 'Past due').getByText('7', { exact: true })).toBeVisible();
    await expect(page.getByRole('status').filter({ hasText: 'Refreshed, but some tiles could not be checked.' })).toHaveCount(1);
    await expectAccessible(page);

    world.failWith(403);
    await tile(page, 'Past due').getByRole('button', { name: 'Try again' }).click();
    await expect(page.getByText("You can't open this any more.")).toBeVisible();
    for (const gone of [TITLE, 'Past due', 'Payment retries fail in Safari']) await expect(page.getByText(gone)).toHaveCount(0);
    await expectAccessible(page);
  });
});

test('the length of every bar is its share of the longest, on a desktop and on a phone', async ({ page }) => {
  const counted = (counts: number[]) => counts.map((count, i) => ({ key: `g${i}`, label: `Group ${i}`, count }));
  const bars = (title: string, counts: number[], over: object = {}) => ({
    definition: { type: 'bar' as const, title, width: 'third' as const, group_by: { field: 'status' } },
    result: { type: 'bar' as const, value: 1, total: 1, groups: counted(counts), otherGroups: 0, ...over },
  });
  const SETS: Record<string, number[]> = { Close: [100, 98, 60], 'At least': [1234, 1190, 3], Alone: [7] };
  await serveDashboards(page, [bars('Close', SETS.Close), bars('At least', SETS['At least'], { status: 'partial', reason: 'at_least' }), bars('Alone', SETS.Alone)]);
  for (const viewport of [DESKTOP, PHONE]) {
    await page.setViewportSize(viewport);
    await page.goto(PAGE);
    for (const [title, counts] of Object.entries(SETS)) {
      const chart = tile(page, title).getByRole('img');
      await expect(chart).toBeVisible();
      const widths = await chart.locator('svg').evaluateAll((all) => all.map((bar) => bar.getBoundingClientRect().width));
      expect(widths).toHaveLength(counts.length);
      // A bar can be no longer than its tile, and room is left for the number at its end.
      expect(widths[0]).toBeGreaterThan(40);
      counts.forEach((count, i) => expect(Math.abs(widths[i] - Math.max(2, (widths[0] * count) / counts[0])), `${title} ${count} at ${viewport.width}`).toBeLessThan(1.5));
      expect(await chart.evaluate((el) => el.scrollWidth - el.clientWidth), title).toBeLessThanOrEqual(0);
    }
    await shoot(page, 'dashboard-bars');
  }
});

test.describe('by keyboard alone', () => {
  test.use({ viewport: DESKTOP });

  /** Tab until the element is focused; it must also show that it is. */
  async function tabTo(page: Page, name: string | RegExp, role: 'button' | 'link' | 'combobox' | 'img'): Promise<void> {
    const target = page.getByRole(role, { name, exact: typeof name === 'string' });
    for (let i = 0; i < 80; i += 1) {
      if (await target.evaluateAll((els) => els.includes(document.activeElement as HTMLElement))) return;
      await page.keyboard.press('Tab');
    }
    throw new Error(`Tab never reached the ${role} ${String(name)}`);
  }

  async function choose(page: Page, title: string, action: string): Promise<void> {
    await tabTo(page, `Options for ${title}`, 'button');
    await page.keyboard.press('Enter');
    const item = page.getByRole('menuitem', { name: action });
    await expect(item).toBeVisible();
    for (let i = 0; i < 5 && !(await item.evaluate((el) => el === document.activeElement)); i += 1) await page.keyboard.press('ArrowDown');
    await expect(item).toBeFocused();
    await page.keyboard.press('Enter');
    await expect(page.getByRole('menu')).toHaveCount(0);
  }

  test('refresh, the interval, a table for every chart, what a tile counts, the line month by month', async ({ page }) => {
    const world = await serveDashboards(page, EVERYDAY);
    await page.goto(PAGE);
    await expect(tile(page, 'Past due').getByText('7', { exact: true })).toBeVisible();

    await tabTo(page, 'Refresh', 'button');
    await page.keyboard.press('Enter');
    await expect.poll(() => world.asked.at(-1)?.askedByPerson).toBe(true);
    await tabTo(page, 'Automatic refresh', 'combobox');
    await page.keyboard.press('Enter');
    await expect(page.getByRole('option', { name: 'Every 5 min' })).toBeVisible();
    // A list moves the focus a moment after the key: Enter before that would choose what was focused before.
    await page.keyboard.press('Home');
    await expect(page.getByRole('option', { name: 'Only when I refresh' })).toBeFocused();
    await page.keyboard.press('Enter');
    await expect(page.getByRole('combobox', { name: 'Automatic refresh' })).toHaveText('Only when I refresh');

    await choose(page, 'Past due', 'What this counts');
    await expect(tile(page, 'Past due').getByText('“Payments”')).toBeVisible();
    for (const title of ['Past due', 'By priority', 'Created by month']) {
      await choose(page, title, 'View as table');
      await expect(tile(page, title).getByRole('table', { name: title })).toBeVisible();
    }
    await expect(tile(page, 'By priority').getByRole('row').nth(1)).toHaveText('Highest18');
    await expectAccessible(page);

    await choose(page, 'Created by month', 'View as chart');
    await tabTo(page, /^Created by month\. Line chart/, 'img');
    await page.keyboard.press('ArrowLeft');
    await expect(page.getByTestId('chart-reading')).toHaveText('19May 2026');
    await expect(page.getByText('May 2026: 19', { exact: true })).toBeAttached();

    await tabTo(page, 'Show more', 'button');
    await page.keyboard.press('Enter');
    await expect.poll(() => world.asked.at(-1)?.pageMarks).toEqual([{ tile: 't6', mark: 'next' }]);
  });

  test('delete asks first and goes back to the list', async ({ page }) => {
    const world = await serveDashboards(page, EVERYDAY);
    await page.goto('/dashboards/');
    const ofTheRow = page.getByRole('button', { name: `More options for ${TITLE}` });
    await ofTheRow.focus();
    await page.keyboard.press('Enter');
    await expect(page.getByRole('menuitem', { name: 'Delete' })).toBeFocused();
    await page.keyboard.press('Enter');
    await expect(page.getByRole('alertdialog').getByRole('button', { name: 'Cancel' })).toBeFocused();
    await page.keyboard.press('Enter');
    await expect(ofTheRow).toBeFocused();
    await page.goto(PAGE);
    await expect(tile(page, 'Past due').getByText('7', { exact: true })).toBeVisible();
    await tabTo(page, 'Options for this dashboard', 'button');
    await page.keyboard.press('Enter');
    await expect(page.getByRole('menuitem', { name: 'Edit', exact: true })).toBeFocused();
    await page.keyboard.press('End');
    await expect(page.getByRole('menuitem', { name: 'Delete' })).toBeFocused();
    // So that it is still coming in when it is measured, on a fast machine too.
    await slowDown(page, 10);
    await page.keyboard.press('Enter');
    const dialog = page.getByRole('alertdialog', { name: 'Delete dashboard?' });
    await expect(dialog).toBeVisible();
    // White on the solid red of every confirm button of the app is 3.9:1; it is not this page's to change.
    await expectAccessible(page, '[role="alertdialog"]', ['.rt-Button.rt-variant-solid[data-accent-color="red"]']);
    await page.keyboard.press('Escape');
    await expect(dialog).toHaveCount(0);
    expect(world.deleted).toEqual([]);

    // The keyboard is back where it was.
    await expect(page.getByRole('button', { name: 'Options for this dashboard' })).toBeFocused();
    await page.keyboard.press('Enter');
    await page.keyboard.press('End');
    await expect(page.getByRole('menuitem', { name: 'Delete' })).toBeFocused();
    await page.keyboard.press('Enter');
    await expect(dialog).toBeVisible();
    await page.keyboard.press('Tab');
    await expect(dialog.getByRole('button', { name: 'Delete' })).toBeFocused();
    await page.keyboard.press('Enter');
    await expect(page).toHaveURL(/\/dashboards\/?$/);
    expect(world.deleted).toEqual(['d-1']);
  });
});
