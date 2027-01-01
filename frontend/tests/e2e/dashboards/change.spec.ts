/**
 * Changing a dashboard on its page, its versions, and the page on paper: by keyboard, by mouse and by finger, without an
 * accessibility violation, on a desktop and on a phone. AF_THEME=dark runs it in the dark theme.
 */
import { writeFileSync } from 'node:fs';
import path from 'node:path';
import { expect as base, test, type Page } from '@playwright/test';
import { shoot } from '../author-filters/support/shots';
import { expectAccessible } from './support/accessible';
import { EVERYDAY, THEME, TITLE, serveDashboards, type ServedTile } from './support/dashboards-world';

// As in states.spec.ts: a first look waits for all scripts of the page.
const expect = base.configure({ timeout: 30_000 });

const PAGE = '/dashboards/?dashboardId=d-1';
const DESKTOP = { width: 1280, height: 900 };
const PHONE = { width: 375, height: 812 };

const sideways = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
const names = (page: Page) => page.getByRole('list', { name: 'Tiles' }).getByRole('textbox').evaluateAll((all) => all.map((el) => (el as HTMLInputElement).value));

async function choose(page: Page, item: string): Promise<void> {
  await expect(page.getByRole('region', { name: 'Past due' }).getByText('7', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Options for this dashboard' }).click();
  await page.getByRole('menuitem', { name: item, exact: true }).click();
}

for (const [name, viewport] of [['desktop', DESKTOP], ['phone', PHONE]] as const) {
  test.describe(name, () => {
    test.use({ viewport, hasTouch: name === 'phone', isMobile: name === 'phone' });

    test('name, order, width and removal are saved at once, without a violation or a sideways scroll', async ({ page }) => {
      const world = await serveDashboards(page, EVERYDAY);
      await page.goto(PAGE);
      await choose(page, 'Edit');
      await expect(page.getByRole('textbox', { name: 'Title', exact: true })).toBeFocused();
      expect(await sideways(page)).toBeLessThanOrEqual(0);
      await expectAccessible(page);
      await shoot(page, 'dashboard-edit');
      if (name === 'phone') {
        // A field is as large as the frame around it. The button of the app's own sidebar is not this page's.
        const small = await page.locator('main :is(button, input, [role="combobox"], [data-testid^="drag-"]):not([aria-label="Open sidebar"])').evaluateAll((all) =>
          all.map((el) => ({ of: el.getAttribute('aria-label') ?? el.textContent, ...(el.closest('.touch-size') ?? el).getBoundingClientRect().toJSON() })).filter((el) => el.height < 44 || el.width < 44));
        expect(small).toEqual([]);
      }

      await page.getByRole('textbox', { name: 'Title', exact: true }).fill('');
      await expect(page.getByText('A title is needed.')).toBeVisible();
      await expectAccessible(page);
      await page.getByRole('textbox', { name: 'Title', exact: true }).fill('Payments today');
      await page.getByRole('button', { name: 'Move "Points left" earlier' }).click();
      await page.getByRole('button', { name: 'Remove "Due this week"' }).click();
      await page.getByRole('combobox', { name: 'Width of "Past due"' }).click();
      await page.getByRole('option', { name: 'Full width' }).click();
      await page.getByRole('button', { name: 'Save' }).click();
      await expect(page.getByRole('heading', { name: 'Payments today' })).toBeVisible();
      await expect(page.getByRole('region', { name: 'Due this week' })).toHaveCount(0);
      expect(world.saved).toHaveLength(1);
      expect(world.saved[0]).toMatchObject({ version: 3, shareRevision: 0, definition: { title: 'Payments today' } });
      expect(world.saved[0].definition!.tiles.map((one) => `${one.id} ${one.width}`)).toEqual(['t1 full', 't3 third', 't4 half', 't5 half', 't6 full', 't7 full']);
      expect(world.asked.at(-1)).toMatchObject({ version: 4 });
    });

    test('one that others read is saved after a yes to the words that are new to them', async ({ page }) => {
      const world = await serveDashboards(page, EVERYDAY, { shared: true });
      await page.goto(PAGE);
      await choose(page, 'Edit');
      await page.getByRole('textbox', { name: 'Title', exact: true }).fill('Payments today');
      await page.getByRole('textbox', { name: 'Title of the tile' }).first().fill('Late');
      await page.getByRole('button', { name: 'Remove "Due this week"' }).click();
      await page.getByRole('button', { name: 'Save' }).click();
      const asked = page.getByRole('alertdialog', { name: 'Show this to the people who read it?' });
      await expect(asked.getByText('People who can read it: 1')).toBeVisible();
      await expect(asked.getByRole('listitem')).toHaveText(['Payments today', /^LateThe number of records where due is before today/, 'Due this weekThis tile goes away.']);
      await expectAccessible(page, '[role="alertdialog"]');
      await shoot(page, 'dashboard-consent');
      await asked.getByRole('button', { name: 'Cancel' }).click();
      await expect(page.getByRole('button', { name: 'Save' })).toBeFocused();
      await page.keyboard.press('Enter');
      await asked.getByRole('button', { name: 'Save' }).click();
      await expect(page.getByRole('heading', { name: 'Payments today' })).toBeVisible();
      expect(world.saved.map((one) => one.confirmAudience)).toEqual([undefined, undefined, 1]);

      await page.getByRole('button', { name: 'Options for this dashboard' }).click();
      await page.getByRole('menuitem', { name: 'Version history' }).click();
      const restore = page.getByRole('button', { name: 'Restore version 1' });
      await restore.click();
      await asked.getByRole('button', { name: 'Cancel' }).click();
      await expect(restore).toBeFocused();
      await page.keyboard.press('Enter');
      await asked.getByRole('button', { name: 'Save' }).click();
      await expect(page.getByRole('heading', { name: 'Tickets', exact: true })).toBeVisible();
      expect(world.restored.map((one) => one.confirmAudience)).toEqual([undefined, undefined, 1]);
    });

    test('the versions: one comes back as a new one', async ({ page }) => {
      const world = await serveDashboards(page, EVERYDAY);
      await page.goto(PAGE);
      await choose(page, 'Version history');
      const dialog = page.getByRole('dialog', { name: 'Version history' });
      await expect(dialog.getByRole('listitem')).toHaveCount(3);
      expect(await sideways(page)).toBeLessThanOrEqual(0);
      await expectAccessible(page, '[role="dialog"]');
      await shoot(page, 'dashboard-versions');
      await page.keyboard.press('Escape');
      await expect(page.getByRole('button', { name: 'Options for this dashboard' })).toBeFocused();
      await choose(page, 'Version history');
      await dialog.getByRole('button', { name: 'Restore version 1' }).click();
      await expect(page.getByRole('heading', { name: 'Tickets', exact: true })).toBeVisible();
      await expect(dialog).toHaveCount(0);
      expect(world.restored).toEqual([{ version: 3, shareRevision: 0, restore: 1 }]);
    });
  });
}

test.describe('on a desktop', () => {
  test.use({ viewport: DESKTOP });

  test('by keyboard: a tile goes to its place and keeps the focus', async ({ page }) => {
    const world = await serveDashboards(page, EVERYDAY);
    await page.goto(PAGE);
    await choose(page, 'Edit');
    const later = page.getByRole('button', { name: 'Move "Past due" later' });
    await later.focus();
    for (const place of [2, 3]) {
      await page.keyboard.press('Enter');
      await expect(later).toBeFocused();
      await expect(page.getByRole('status').filter({ hasText: `"Past due", place ${place} of 7` })).toHaveCount(1);
    }
    expect((await names(page)).slice(0, 3)).toEqual(['Due this week', 'Points left', 'Past due']);
    await page.keyboard.press('Shift+Tab');
    await expect(page.getByRole('button', { name: 'Move "Past due" earlier' })).toBeFocused();
    await page.keyboard.press('Enter');
    await page.getByRole('button', { name: 'Save' }).focus();
    await page.keyboard.press('Enter');
    await expect.poll(() => world.saved[0]?.definition?.tiles.slice(0, 3).map((one) => one.id)).toEqual(['t2', 't1', 't3']);
  });

  test('by mouse: a tile is dragged to its place', async ({ page }) => {
    await serveDashboards(page, EVERYDAY);
    await page.goto(PAGE);
    await choose(page, 'Edit');
    const from = (await page.getByTestId('drag-t1').boundingBox())!;
    const to = (await page.getByTestId('drag-t3').boundingBox())!;
    await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2);
    await page.mouse.down();
    await page.mouse.move(to.x + to.width / 2, to.y + to.height / 2, { steps: 12 });
    await page.mouse.up();
    await expect.poll(async () => (await names(page)).slice(0, 3)).toEqual(['Due this week', 'Points left', 'Past due']);
    await expectAccessible(page);
  });

  test('somebody else saved meanwhile: nothing is overwritten, and the new version is offered', async ({ page }) => {
    const world = await serveDashboards(page, EVERYDAY);
    await page.goto(PAGE);
    await choose(page, 'Edit');
    await page.getByRole('textbox', { name: 'Title', exact: true }).fill('Mine');
    world.saveElsewhere();
    await page.getByRole('button', { name: 'Save' }).click();
    await expect(page.getByRole('alert').filter({ hasText: 'This dashboard was saved again after you opened it' })).toBeVisible();
    await expect(page.getByRole('textbox', { name: 'Title', exact: true })).toHaveValue('Mine');
    await expectAccessible(page);
    await shoot(page, 'dashboard-edit-lost');
    await page.getByRole('button', { name: 'Load it' }).click();
    const sure = page.getByRole('alertdialog', { name: 'Discard your changes?' });
    await sure.getByRole('button', { name: 'Keep editing' }).click();
    await expect(page.getByRole('button', { name: 'Load it' })).toBeFocused();
    await expect(page.getByRole('textbox', { name: 'Title', exact: true })).toHaveValue('Mine');
    await page.getByRole('button', { name: 'Load it' }).click();
    await sure.getByRole('button', { name: 'Discard' }).click();
    await expect(page.getByRole('heading', { name: TITLE })).toBeVisible();
    await expect.poll(() => world.asked.at(-1)?.version).toBe(4);
  });
});

test.describe('on paper', () => {
  test.use({ viewport: DESKTOP });

  const LONG: ServedTile[] = [
    ...EVERYDAY,
    {
      definition: { type: 'table', title: 'A long table', width: 'third', columns: ['title', 'priority', 'due', 'status', 'labels', 'assignee', 'created', 'points'], rows: 50 },
      result: {
        value: 50, total: 50,
        rows: Array.from({ length: 50 }, (_, i) => ({ id: `l${i}`, title: `Row number ${i + 1} of the long table`, url: `/record/l${i}`, app: 'Jira', cells: { priority: 'HIGH', due: '2026-06-01', status: 'OPEN', labels: ['a-label-of-some-length'], created: '2026-05-28T20:26:40Z', points: 1_234_567.5 } })),
      },
    },
  ];

  /** The words on each page of a PDF. */
  async function wordsOf(pdf: Buffer): Promise<string[]> {
    const { getDocument } = await import('pdfjs-dist/legacy/build/pdf.mjs');
    const document = await getDocument({ data: new Uint8Array(pdf), verbosity: 0 }).promise;
    const pages: string[] = [];
    for (let n = 1; n <= document.numPages; n += 1) {
      const { items } = await (await document.getPage(n)).getTextContent();
      pages.push(items.map((item) => ('str' in item ? item.str : '')).join(' ').replace(/\s+/g, ' '));
    }
    return pages;
  }

  for (const format of ['A4', 'Letter'] as const) {
    test(`${format}: the dashboard alone, whole, saying what each tile counts and when`, async ({ page }) => {
      await serveDashboards(page, LONG);
      await page.goto(PAGE);
      await expect(page.getByText('Row number 50 of the long table')).toBeVisible();
      const pdf = await page.pdf({ format, preferCSSPageSize: false, printBackground: true });
      if (process.env.AF_SHOTS_DIR) writeFileSync(path.join(process.env.AF_SHOTS_DIR, `dashboard-${format}-${THEME}.pdf`), pdf);
      const pages = await wordsOf(pdf);
      const all = pages.join(' ');
      expect(pages.length).toBeGreaterThan(1);
      expect(pages[0]).toContain(TITLE);
      for (const { definition } of LONG) expect(all).toContain(definition.title);
      for (let row = 1; row <= 50; row += 1) expect(all).toContain(`Row number ${row} of the long table`);
      expect(all, 'times in full').toMatch(/Checked \d+ \w+ \d{4}/);
      expect(all, 'what a tile counts').toContain('where due is before today');
      // Nothing of the app around it, and nothing to press.
      for (const word of ['New chat', 'Refresh', 'Show more', 'Every 5 min']) expect(all).not.toContain(word);
      // The page is as it was.
      await expect(page.getByRole('button', { name: 'Refresh', exact: true })).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.classList.contains('dark'))).toBe(THEME === 'dark');
    });
  }

  test('is no wider than the sheet, and light also in the dark theme', async ({ page }) => {
    await serveDashboards(page, LONG);
    await page.goto(PAGE);
    await expect(page.getByText('Row number 50 of the long table')).toBeVisible();
    // Letter and A4 without their margins, in CSS pixels.
    for (const width of [725, 703]) {
      await page.setViewportSize({ width, height: 1000 });
      await page.emulateMedia({ media: 'print' });
      await page.evaluate(() => window.dispatchEvent(new Event('beforeprint')));
      expect(await sideways(page)).toBeLessThanOrEqual(0);
      const cut = await page.locator('[data-print="tile"] *').evaluateAll((all) =>
        all.filter((el) => el.clientWidth > 1 && el.scrollWidth - el.clientWidth > 1 && getComputedStyle(el).overflowX !== 'visible').map((el) => el.outerHTML.slice(0, 120)));
      expect(cut).toEqual([]);
      // The canvas follows the colour scheme, whatever background the page has: in the dark theme it would be a black sheet.
      expect(await page.evaluate(() => getComputedStyle(document.documentElement).colorScheme)).toBe('light');
      const broken = await page.locator('[data-print="tile"] :is(th, td)').evaluateAll((all) => all.filter((el) => {
        const words = document.createRange();
        words.selectNodeContents(el);
        return !/[\s-]/.test(el.textContent!.trim()) && new Set([...words.getClientRects()].map((box) => Math.round(box.top))).size > 1;
      }).map((el) => el.textContent));
      expect(broken, 'a column is not narrower than its word').toEqual([]);
      const frames = await page.locator('[data-print="tile"]:has(table) > *').evaluateAll((all) => all.map((el) => getComputedStyle(el).borderBottomWidth));
      expect(new Set(frames), 'no frame that ends before the table does').toEqual(new Set(['0px']));
      const ink = await page.getByRole('heading', { name: TITLE }).evaluate((el) => getComputedStyle(el).color);
      expect(Math.max(...ink.match(/[\d.]+/g)!.slice(0, 3).map(Number)), ink).toBeLessThan(90);
      await shoot(page, 'dashboard-paper');
      await page.evaluate(() => window.dispatchEvent(new Event('afterprint')));
      await page.emulateMedia({ media: null });
    }
  });
});
