/**
 * Pinned files and dashboards in a browser: the group in the chat rail and in All artifacts, by keyboard, without an accessibility
 * violation and nothing wider than the screen. AF_THEME=dark runs it in the dark theme. Every answer is served here.
 */
import { expect, test, type Page } from '@playwright/test';
import { injectAxe } from '../author-filters/support/axe';
import { json, serveChatShell } from '../author-filters/support/chat-shell';
import { shoot } from '../author-filters/support/shots';
import { EVERYDAY, TITLE, serveDashboards } from './support/dashboards-world';

const THEME = process.env.AF_THEME === 'dark' ? 'dark' : 'light';
const GROUP = 'Pinned files and dashboards';
const FILES = ['Quarterly numbers.xlsx', 'Architecture overview of the payments service, second draft.pdf', 'chart.png'];

interface Pin {
  kind: string;
  id: string;
  title: string;
  mimeType?: string;
  pinnedAt: string;
}

const dashboard = (n: number): Pin => ({ kind: 'dashboard', id: `d-${n}`, title: `Dashboard ${n}`, pinnedAt: new Date(Date.UTC(2026, 5, 1, 0, 60 - n)).toISOString() });

/** The signed-in app with these pins. */
async function servePins(page: Page, pins: Pin[], { incomplete = false } = {}): Promise<{ asked: string[] }> {
  await serveChatShell(page, THEME);
  await page.route('**/api/v1/configurationManager/platform/feature-flags/effective', (route) =>
    json(route, { featureFlags: { ENABLE_DASHBOARDS: true }, agentHarness: { useHarness: false, harnessMajor: 2, reason: 'disabled', resumeInFlightRuns: false, harnessOn: false } }));
  // The shell signs an administrator in, whose set-up list would take the rail's room.
  await page.route(/\/api\/v1\/users\/[^/?]+(\?|$)/, (route) =>
    json(route, { _id: 'u-mei', userId: 'u-mei', orgId: 'org-a', fullName: 'Mei Lin', firstName: 'Mei', lastName: 'Lin', email: 'mei@example.test', hasLoggedIn: true, role: 'member' }));
  await page.route(/\/api\/v1\/artifacts(\?|$)/, (route) =>
    json(route, {
      items: FILES.map((name, i) => ({ artifactId: `f-${i + 1}`, name, artifactType: 'DOCUMENT', mimeType: null, sizeInBytes: 2048, version: 1, createdAt: 1_780_000_000_000, updatedAt: 1_780_000_000_000, role: 'OWNER' })),
      pagination: { page: 1, limit: 50, totalCount: FILES.length, totalPages: 1 },
      counts: { all: FILES.length, mine: FILES.length, shared: 0 },
    }));
  return answerPins(page, pins, incomplete);
}

/** The pins' API over these pins; `asked` holds every change that was sent. */
async function answerPins(page: Page, pins: Pin[], incomplete = false): Promise<{ asked: string[] }> {
  const world = { asked: [] as string[] };
  let now = [...pins];
  await page.route(/\/api\/v1\/pins(\/|\?|$)/, (route) => {
    const method = route.request().method();
    const [, kind, id] = /\/pins\/(\w+)\/([^/?]+)/.exec(route.request().url()) ?? [];
    if (method === 'GET') return json(route, { items: now, incomplete });
    world.asked.push(`${method} ${kind}/${id}`);
    now = now.filter((p) => p.kind !== kind || p.id !== id);
    if (method === 'DELETE') return route.fulfill({ status: 204 });
    const made = { kind: kind!, id: id!, title: (kind === 'dashboard' ? TITLE : FILES[Number(id!.slice(2)) - 1]) ?? id!, pinnedAt: new Date(Date.UTC(2026, 6, 1)).toISOString() };
    now = [made, ...now];
    return json(route, made);
  });
  return world;
}

async function expectAccessible(page: Page): Promise<void> {
  // An icon is a word in the icon font: until that font is there, the word counts as visible text of its button.
  await page.evaluate(() => document.fonts.load('24px "Material Symbols Outlined"'));
  await injectAxe(page);
  const violations = await page.evaluate(async (name) => {
    const { axe } = window as unknown as { axe: { run: (ctx: unknown) => Promise<{ violations: { id: string; nodes: { html: string; failureSummary?: string }[] }[] }> } };
    const groups = [...document.querySelectorAll('section, [role="group"]')].filter((s) => s.textContent?.includes(name));
    const found = await axe.run({ include: groups });
    return found.violations.map((v) => ({ id: v.id, nodes: v.nodes.map((n) => `${n.html.slice(0, 160)} ${n.failureSummary ?? ''}`) }));
  }, GROUP);
  expect(violations).toEqual([]);
}

const sideways = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
/** The page's is a landmark, the rail's a group. */
const onPage = (page: Page) => page.getByRole('region', { name: GROUP });
const inRail = (page: Page) => page.getByRole('group', { name: GROUP });

for (const [name, viewport] of [['desktop', { width: 1280, height: 900 }], ['phone', { width: 375, height: 812 }]] as const) {
  test.describe(name, () => {
    test.use({ viewport, hasTouch: name === 'phone', isMobile: name === 'phone' });

    test('All artifacts: every pin above the files, no violation, no sideways scroll', async ({ page }) => {
      await servePins(page, [...Array.from({ length: 6 }, (_, i) => dashboard(i + 1)), { kind: 'artifact', id: 'f-2', title: FILES[1]!, pinnedAt: '2026-05-01T00:00:00.000Z' }], { incomplete: true });
      await page.goto('/artifacts/');
      const group = onPage(page);
      await expect(group.getByRole('listitem')).toHaveCount(7);
      await expect(group.getByRole('status')).toContainText('Some pinned items could not be loaded.');
      expect(await sideways(page)).toBeLessThanOrEqual(0);
      await expectAccessible(page);
      if (name === 'phone') {
        const small = await group.evaluate((el) =>
          [...el.querySelectorAll<HTMLElement>('a, button')]
            .map((e) => {
              const after = getComputedStyle(e, '::after');
              const tap = (side: 'width' | 'height') => Math.max(e.getBoundingClientRect()[side], after.content === 'none' ? 0 : parseFloat(after[side]) || 0);
              return { text: e.getAttribute('aria-label') ?? e.textContent, width: tap('width'), height: tap('height') };
            })
            .filter((e) => e.width < 44 || e.height < 44));
        expect(small).toEqual([]);
      }
      await shoot(page, 'pins-all-artifacts');
    });
  });
}

test.describe('with a keyboard', () => {
  test.use({ viewport: { width: 1280, height: 900 } });

  test('the rail has no group before the first pin; a file is pinned from its menu and is there at once, and goes again', async ({ page }) => {
    const world = await servePins(page, []);
    await page.goto('/artifacts/');
    const menu = page.getByRole('button', { name: `More options for ${FILES[0]!}` });
    await expect(menu).toBeVisible();
    await expect(inRail(page).or(onPage(page))).toHaveCount(0);
    await menu.focus();
    await page.keyboard.press('Enter');
    await page.getByRole('menuitem', { name: 'Pin', exact: true }).press('Enter');
    for (const group of [inRail(page), onPage(page)]) await expect(group.getByRole('link', { name: FILES[0]! })).toBeVisible();
    const unpin = page.getByRole('button', { name: `Unpin ${FILES[0]!}` });
    await unpin.focus();
    await page.keyboard.press('Enter');
    await expect(inRail(page).or(onPage(page))).toHaveCount(0);
    // The page is ahead of its request.
    await expect.poll(() => world.asked).toEqual(['PUT artifact/f-1', 'DELETE artifact/f-1']);
  });

  test('a dashboard is pinned from its page, is in the rail and above the list, and is unpinned there', async ({ page }) => {
    await serveDashboards(page, EVERYDAY);
    const world = await answerPins(page, []);
    await page.goto('/dashboards/?dashboardId=d-1');
    await page.getByRole('button', { name: 'Options for this dashboard' }).focus();
    await page.keyboard.press('Enter');
    await page.getByRole('menuitem', { name: 'Pin', exact: true }).press('Enter');
    await expect(inRail(page).getByRole('link', { name: TITLE })).toHaveAttribute('href', /^\/dashboards\/?\?dashboardId=d-1$/);
    await expect.poll(() => world.asked).toEqual(['PUT dashboard/d-1']);

    await page.goto('/dashboards/');
    await expect(onPage(page).getByRole('link', { name: TITLE })).toBeVisible();
    await expectAccessible(page);
    await shoot(page, 'pins-dashboards');
    await onPage(page).getByRole('button', { name: `Unpin ${TITLE}` }).focus();
    await page.keyboard.press('Enter');
    await expect(inRail(page).or(onPage(page))).toHaveCount(0);
    await expect(page.getByRole('group', { name: 'Dashboards', exact: true })).toBeFocused();
    await expect.poll(() => world.asked).toEqual(['PUT dashboard/d-1', 'DELETE dashboard/d-1']);
  });

  test('the rail shows five and See all, apart from the chats, without a violation', async ({ page }) => {
    await servePins(page, Array.from({ length: 6 }, (_, i) => dashboard(i + 1)));
    await page.goto('/chat/');
    const group = inRail(page);
    await expect(group.getByRole('link')).toHaveCount(6);
    await expect(group.getByRole('link').first()).toHaveAttribute('href', /^\/dashboards\/?\?dashboardId=d-1$/);
    await expect(group.getByRole('link', { name: 'Dashboard 6' })).toHaveCount(0);
    await expectAccessible(page);
    await shoot(page, 'pins-rail');
    await group.getByRole('link', { name: 'See all' }).focus();
    await page.keyboard.press('Enter');
    await expect(page).toHaveURL(/\/artifacts\/?$/);
    await expect(onPage(page).getByRole('listitem')).toHaveCount(6);
  });
});
