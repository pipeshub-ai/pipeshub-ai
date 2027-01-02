/**
 * A report of a dashboard in a browser: kept from the options of a dashboard, read on its own page and printed. Every answer is
 * served here. AF_THEME=dark runs it in the dark theme, and what is printed must be ink on paper in both.
 */
import { expect as base, test, type Page } from '@playwright/test';
import type { DashboardReport, ReportTile } from '../../../app/(main)/artifacts/report/report';
import { json } from '../author-filters/support/chat-shell';
import { shoot } from '../author-filters/support/shots';
import { expectAccessible } from './support/accessible';
import { EVERYDAY, TITLE, serveDashboards } from './support/dashboards-world';

const expect = base.configure({ timeout: 30_000 });

const PAGE = '/artifacts/report/?artifactId=a-1';
const DESKTOP = { width: 1280, height: 900 };
const PHONE = { width: 375, height: 812 };
const SAYS = [{ text: 'The number of records where due is before today and assignee is ', kind: 'plain' as const }, { text: 'a person', kind: 'plain' as const }];

const TILES = [
  ...EVERYDAY.map(({ definition: { query: _query, rows: _rows, ...drawn }, result }, i) => {
    const { nextPageMark: _mark, ...kept } = (result ?? {}) as Partial<ReportTile> & { nextPageMark?: string };
    return { tile: `t${i + 1}`, status: 'ok', reason: null, value: 7, total: 7, ...(drawn.type === 'text' ? {} : { sentence: SAYS }), ...drawn, ...kept };
  }),
  {
    tile: 't8', type: 'bar', status: 'ok', reason: null, title: 'By person', width: 'half', group_by: { person_role: 'assignee' }, value: 9, total: 9, otherGroups: 0, sentence: SAYS,
    groups: [{ key: 'u-1', label: null, count: 5 }, { key: 'u-2', label: 'Mei Lin', count: 3 }, { key: 'u-3', label: null, count: 1 }],
  },
] as ReportTile[];

const REPORT: DashboardReport = {
  id: 'a-1', own: true, title: TITLE, layout: 'grid', madeAt: Date.UTC(2026, 5, 15, 5, 30), timezone: 'Europe/Berlin', onlyForMaker: [{ tile: 't2', reason: 'zero' }],
  namesUnread: false, tiles: TILES,
};

async function serve(page: Page, report: DashboardReport = REPORT): Promise<{ kept: unknown[] }> {
  await serveDashboards(page, EVERYDAY);
  const kept: unknown[] = [];
  await page.route('**/api/v1/artifacts/a-1/report', (route) => json(route, report));
  await page.route('**/api/v1/dashboards/d-1/snapshots', (route) => {
    kept.push(route.request().postDataJSON());
    return json(route, { id: 'a-1', onlyForMaker: report.onlyForMaker }, 201);
  });
  return { kept };
}

/** How much of what is painted is dark. The styles alone would not say what the browser puts behind them. */
async function darkShare(page: Page): Promise<number> {
  const png = (await page.screenshot()).toString('base64');
  return page.evaluate(async (data) => {
    const image = await createImageBitmap(new Blob([Uint8Array.from(atob(data), (c) => c.charCodeAt(0))], { type: 'image/png' }));
    const canvas = new OffscreenCanvas(image.width, image.height).getContext('2d')!;
    canvas.drawImage(image, 0, 0);
    const { data: rgba } = canvas.getImageData(0, 0, image.width, image.height);
    let dark = 0;
    for (let i = 0; i < rgba.length; i += 4) if (0.2126 * rgba[i] + 0.7152 * rgba[i + 1] + 0.0722 * rgba[i + 2] < 77) dark += 1;
    return dark / (rgba.length / 4);
  }, png);
}

const tile = (page: Page, title: string) => page.getByRole('region', { name: title, exact: true });

for (const [name, viewport] of [['desktop', DESKTOP], ['phone', PHONE]] as const) {
  test(`${name}: what was counted then, no violation, no sideways scroll`, async ({ page }) => {
    await page.setViewportSize(viewport);
    await serve(page);
    await page.goto(PAGE);
    await expect(page.getByRole('heading', { name: TITLE })).toBeVisible();
    await expect(page.getByText('Values as they were on June 15, 2026 at 7:30 AM (Europe/Berlin)')).toBeVisible();
    await expect(tile(page, 'Past due').getByText('7', { exact: true })).toBeVisible();
    await expect(tile(page, 'Points left').getByText('No value for Points: 60 of 100')).toBeVisible();
    await expect(tile(page, 'By person').getByRole('img', { name: 'By person. Bar chart. Largest: A person, 5.' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Show more' })).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)).toBeLessThanOrEqual(0);
    await expectAccessible(page);
    await shoot(page, 'report');
  });
}

test('printed: all of the report and nothing of the app around it, as ink on paper', async ({ page }) => {
  await page.setViewportSize(DESKTOP);
  await serve(page);
  await page.goto(PAGE);
  await expect(tile(page, 'By person')).toBeVisible();
  // The width of a sheet of A4 between its margins.
  await page.setViewportSize({ width: 718, height: 1000 });
  await page.emulateMedia({ media: 'print' });
  // As the browser says it before it draws the sheet.
  await page.evaluate(() => window.dispatchEvent(new Event('beforeprint')));

  const paper = await page.evaluate(() => {
    const sheet = document.querySelector('[data-print="page"]')!;
    const drawn = (el: Element) => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
    const luminance = (color: string) => {
      const [r, g, b] = color.match(/[\d.]+/g)!.map(Number);
      return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255;
    };
    const tiles = [...sheet.querySelectorAll('section')];
    return {
      around: [...document.body.querySelectorAll('*')].filter((el) => !sheet.contains(el) && !el.contains(sheet) && drawn(el)).map((el) => el.outerHTML.slice(0, 120)),
      buttons: [...sheet.querySelectorAll('button, .rt-IconButton')].filter(drawn).length,
      // Whatever scrolled is as high as what is in it, or paper would show its first screen.
      cut: [sheet, ...tiles, ...sheet.querySelectorAll('[data-table-scroll-area]')].filter((el) => el.scrollHeight - el.clientHeight > 1 || el.scrollWidth - el.clientWidth > 1).map((el) => el.outerHTML.slice(0, 120)),
      height: document.documentElement.scrollHeight,
      last: tiles[tiles.length - 1].getBoundingClientRect().bottom + window.scrollY,
      split: [...sheet.querySelectorAll('[data-print="tile"]')].filter((el) => !el.querySelector('table') && getComputedStyle(el).breakInside !== 'avoid').length,
      text: Math.max(...[...sheet.querySelectorAll('h1, h2, p, td, th, text')].map((el) => luminance(getComputedStyle(el).color))),
      behind: [...tiles, sheet, document.body].map((el) => getComputedStyle(el).backgroundColor).filter((color) => !/, 0\)$/.test(color)).map(luminance).filter((l) => l < 0.95),
    };
  });
  expect(paper.around).toEqual([]);
  expect(paper.buttons).toBe(0);
  expect(paper.cut).toEqual([]);
  expect(paper.height).toBeGreaterThan(1000);
  expect(paper.last).toBeLessThanOrEqual(paper.height);
  expect(paper.split).toBe(0);
  expect(paper.text).toBeLessThan(0.4);
  expect(paper.behind).toEqual([]);
  expect(await darkShare(page), 'paper, and not the dark theme behind it').toBeLessThan(0.1);
  await expect(page.getByText('Values as they were on June 15, 2026 at 7:30 AM (Europe/Berlin)')).toBeVisible();
  await shoot(page, 'report-printed');
});

test('by keyboard: kept from the options of a dashboard, with why it is for nobody else, then opened', async ({ page }) => {
  await page.setViewportSize(DESKTOP);
  const world = await serve(page);
  await page.goto('/dashboards/?dashboardId=d-1');
  await expect(tile(page, 'Past due').getByText('7', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Options for this dashboard' }).focus();
  await page.keyboard.press('Enter');
  await page.keyboard.press('s');
  await expect(page.getByRole('menuitem', { name: 'Save as report' })).toBeFocused();
  await page.keyboard.press('Enter');

  const dialog = page.getByRole('alertdialog', { name: 'Save as report' });
  await expect(dialog.getByText('If a record behind it is deleted, this report is removed.')).toBeVisible();
  await expectAccessible(page, '[role="alertdialog"]');
  await dialog.getByRole('button', { name: 'Save report' }).focus();
  await page.keyboard.press('Enter');

  const made = page.getByRole('alertdialog', { name: 'Report saved' });
  await expect(made.getByText("“Due this week” found nothing, which can't be checked for somebody else.")).toBeVisible();
  expect(world.kept).toEqual([{ version: 3, timezone: expect.any(String) }]);
  await expectAccessible(page, '[role="alertdialog"]');
  await made.getByRole('button', { name: 'Open report' }).click();
  await expect(page).toHaveURL(/\/artifacts\/report\/?\?artifactId=a-1$/);
  await expect(page.getByText(/^Values as they were on /)).toBeVisible();
});
