/**
 * "Edit in chat": from a dashboard to a new chat about it, the change shown with its numbers and its differences, and saved by
 * keyboard, without an accessibility violation, on a desktop and on a phone.
 */
import { expect as base, test, type Page } from '@playwright/test';
import { composer, json, MODEL } from '../author-filters/support/chat-shell';
import { shoot } from '../author-filters/support/shots';
import { buildAguiSseBody } from '../chat/agui-sse-builder';
import { expectAccessible } from './support/accessible';
import { EVERYDAY, serveDashboards, TITLE } from './support/dashboards-world';

// As in states.spec.ts: a first look waits for all scripts of the page.
const expect = base.configure({ timeout: 30_000 });

const CHAT = 'conv-edit-in-chat';
const TILES = EVERYDAY.slice(0, 3);
const sideways = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);

/** What the assistant makes of it: one tile renamed, one gone, one new and so without an id. */
const CHANGED = {
  schemaVersion: 1, title: TITLE, timezone: 'viewer', refreshSeconds: 300,
  queries: { overdue: { where: [{ field: 'due', to: 'today-1d' }] } },
  tiles: [
    { ...TILES[0].definition, id: 't1', query: 'overdue', title: 'Late' },
    { ...TILES[2].definition, id: 't3', query: 'overdue' },
    { type: 'number', title: 'Late and unassigned', width: 'third', query: 'overdue' },
  ],
};

/** The chat and the preview beside the dashboard's own routes. */
async function serveChat(page: Page) {
  const world = { turns: [] as Record<string, unknown>[], refuseNext: false };
  await page.route(/\/api\/v1\/conversations\/(.+\/)?(messages\/)?stream/, (route) => {
    const body = route.request().postDataJSON() as Record<string, unknown>;
    world.turns.push(body);
    if (world.refuseNext) {
      world.refuseNext = false;
      return json(route, { error: { code: 'HTTP_NOT_FOUND', message: 'Not found', reasonCode: 'dashboard_not_found' } }, 404);
    }
    const n = world.turns.length;
    const answer = 'I renamed one, took one out and added one.';
    return route.fulfill({
      status: 200,
      headers: { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache' },
      body: buildAguiSseBody({
        conversationId: CHAT, userMessageId: `u${n}`, botMessageId: `b${n}`, question: String(body.query), answer, modelInfo: MODEL,
        answerParts: [{ type: 'text', content: answer, isFinal: true }, { type: 'dashboard_proposal', proposalId: `dpr_${n}`, definition: CHANGED, dashboardId: 'd-1', baseVersion: 3 }],
      }),
    });
  });
  await page.route('**/api/v1/dashboards/preview', (route) => {
    const { definition, tiles } = route.request().postDataJSON() as { definition: { tiles: { id?: string }[] }; tiles?: (string | number)[] };
    const all = definition.tiles.map((tile, place) => tile.id ?? place);
    return json(route, tiles
      ? { timezone: 'Europe/Berlin', timezoneOf: 'viewer', narrowed: false, tiles: tiles.map((tile) => ({ tile, type: 'number', status: 'ok', reason: null, value: 7, total: 7 })) }
      : {
        tiles: all.map((tile) => ({ tile, status: 'ok', namesNothingYouCanOpen: false, sentence: [{ text: 'The records where due is before today', kind: 'plain' }] })),
        requests: [{ tiles: all, keyed: false }],
      });
  });
  return world;
}

for (const [name, viewport] of [['desktop', { width: 1280, height: 900 }], ['phone', { width: 375, height: 812 }]] as const) {
  test.describe(name, () => {
    test.use({ viewport, hasTouch: name === 'phone', isMobile: name === 'phone' });

    test('a dashboard is changed in a chat, and saved with the keyboard after a yes for its readers', async ({ page }) => {
      const { saved } = await serveDashboards(page, TILES, { shared: true });
      const chat = await serveChat(page);
      await page.goto('/dashboards/?dashboardId=d-1');
      await page.getByRole('button', { name: 'Options for this dashboard' }).click();
      const entry = page.getByRole('menuitem', { name: 'Edit in chat' });
      await expect(entry).toBeVisible();
      await expectAccessible(page, '[role="menu"]');
      await shoot(page, 'dashboard-edit-in-chat');
      await entry.click();

      const attached = page.getByRole('group', { name: `This chat changes the dashboard "${TITLE}"` });
      await expect(attached).toBeVisible();
      await expect(page).toHaveURL('/chat/?dashboardId=d-1');
      await expectAccessible(page, '[data-testid="attached-dashboard"]');
      await shoot(page, 'chat-dashboard-attached');
      await composer(page).fill('Say late, and add those without a person');
      await composer(page).press('Enter');

      const card = page.getByRole('region', { name: TITLE, exact: true });
      await expect(card.getByRole('listitem')).toHaveText(['"Past due" is renamed "Late"', 'New tile: "Late and unassigned"', '"Due this week" is removed']);
      await expect(card.getByTestId('tile-figure')).toHaveText(['7', '7', '7']);
      expect(chat.turns.map((turn) => turn.dashboardId)).toEqual(['d-1']);
      // The chat goes on about it, though its address names the chat now.
      await expect(attached).toBeVisible();
      expect(await sideways(page)).toBeLessThanOrEqual(0);
      const part = `section[aria-labelledby="${await card.getAttribute('aria-labelledby')}"]`;
      await card.scrollIntoViewIfNeeded();
      await expectAccessible(page, part);
      await shoot(page, 'chat-dashboard-change');

      await card.getByRole('button', { name: 'Save changes' }).focus();
      await page.keyboard.press('Enter');
      const asked = page.getByRole('alertdialog', { name: 'Show this to the people who read it?' });
      await expect(asked.getByText('People who can read it: 1')).toBeVisible();
      await expectAccessible(page, '[role="alertdialog"]');
      await page.keyboard.press('Escape');
      await expect(card.getByRole('button', { name: 'Save changes' })).toBeFocused();
      await page.keyboard.press('Enter');
      await asked.getByRole('button', { name: 'Save' }).click();
      await expect(card.getByText('These changes are in your dashboard.')).toBeVisible();
      expect(saved.map(({ version, confirmAudience }) => [version, confirmAudience])).toEqual([[3, undefined], [3, undefined], [3, 1]]);
      expect(saved[2]).toMatchObject({ definition: CHANGED, suggestedIn: { conversationId: CHAT, messageId: 'b1', proposalId: 'dpr_1' } });
      await card.getByRole('link', { name: 'Open dashboard' }).click();
      await expect(page.getByRole('region', { name: 'Late', exact: true })).toBeVisible();
    });

    test('a refused question is back in the box with the reason, and goes on without the dashboard', async ({ page }) => {
      await serveDashboards(page, TILES);
      const chat = await serveChat(page);
      chat.refuseNext = true;
      await page.goto('/chat/?dashboardId=d-1');
      await expect(page.getByTestId('attached-dashboard')).toBeVisible();
      await composer(page).fill('Say late');
      await composer(page).press('Enter');
      const attached = page.getByTestId('attached-dashboard');
      await expect(attached.getByRole('alert')).toHaveText("This dashboard can't be opened any more. Remove it here to go on.");
      // A box that has the focus begins the next line after words that come back.
      await expect(composer(page)).toHaveValue(/^Say late\n?$/);
      await expectAccessible(page, '[data-testid="attached-dashboard"]');
      await shoot(page, 'chat-dashboard-refused');

      await page.getByRole('button', { name: `Stop changing "${TITLE}" in this chat` }).click();
      await expect(attached).toHaveCount(0);
      await expect(composer(page)).toBeFocused();
      await expect(page).toHaveURL('/chat/');
      await composer(page).press('Enter');
      await expect(page.getByText('I renamed one, took one out and added one.')).toBeVisible();
      expect(chat.turns.map((turn) => [turn.query, turn.dashboardId])).toEqual([['Say late', 'd-1'], ['Say late', undefined]]);
    });
  });
}
