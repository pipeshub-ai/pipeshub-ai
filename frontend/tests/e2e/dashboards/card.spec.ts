/**
 * The card of a dashboard an answer suggested, in the chat: the person's own numbers with what each tile counts, saved by
 * keyboard, without an accessibility violation, on a desktop and on a phone.
 */
import { expect as base, test } from '@playwright/test';
import { CONV_ID, ORG_ID, serveComposerWorld, USER_ID } from '../author-filters/support/composer-world';
import { json } from '../author-filters/support/chat-shell';
import { shoot } from '../author-filters/support/shots';
import { expectAccessible } from './support/accessible';
import { EVERYDAY, servePreview, TITLE } from './support/dashboards-world';

// The first look at a page waits for all of its scripts, which takes a busy machine longer than the usual five seconds.
const expect = base.configure({ timeout: 30_000 });

const TILES = EVERYDAY.slice(0, 5);
const DEFINITION = {
  schemaVersion: 1, title: TITLE, layout: 'grid', timezone: 'viewer', weekStartsOn: 'monday', refreshSeconds: 300,
  queries: { overdue: { where: [{ field: 'due', to: 'today-1d' }] } },
  tiles: TILES.map((t) => ({ query: 'overdue', ...t.definition })),
};

// Not a field of a suggestion: were a number of the run ever sent along, the card must still ask for the person's own.
const COUNTED_IN_THE_RUN = {
  timezone: 'UTC', timezoneOf: 'viewer', narrowed: false,
  tiles: TILES.map((t, tile) => ({ tile, type: t.definition.type, status: 'ok', reason: null, value: 999, total: 999 })),
};

function answered(): Record<string, unknown>[] {
  const now = new Date().toISOString();
  const base = { contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [], referenceData: [], createdAt: now, updatedAt: now, feedback: [] };
  const text = 'Here is a dashboard of your tickets.';
  return [
    { ...base, _id: 'msg-u1', messageType: 'user_query', content: 'Show my overdue tickets as a dashboard' },
    {
      ...base, _id: 'msg-b1', messageType: 'bot_response', content: text, status: 'complete',
      parts: [{ type: 'text', content: text, isFinal: true }, { type: 'dashboard_proposal', proposalId: 'dpr_1', definition: DEFINITION, counted: COUNTED_IN_THE_RUN }],
    },
  ];
}

for (const [name, viewport] of [['desktop', { width: 1280, height: 900 }], ['phone', { width: 375, height: 812 }]] as const) {
  test.describe(name, () => {
    test.use({ viewport, hasTouch: name === 'phone', isMobile: name === 'phone' });

    test('shows the numbers, says what is counted, and is saved with the keyboard', async ({ page }) => {
      await serveComposerWorld(page, { savedMessages: answered() });
      // An administrator of a new workspace would get its set-up tour over the page.
      await page.route(`**/api/v1/users/${USER_ID}`, (route) =>
        json(route, { _id: USER_ID, userId: USER_ID, orgId: ORG_ID, fullName: 'Priya Shah', email: 'priya@example.com', hasLoggedIn: true, role: 'member' }));
      const { saved } = await servePreview(page, TILES);
      await page.goto(`/chat?conversationId=${CONV_ID}`);

      const card = page.getByRole('region', { name: TITLE, exact: true });
      await expect(card.getByRole('region', { name: 'Past due', exact: true }).getByTestId('tile-figure')).toHaveText('7');
      await expect(card.getByText('999')).toHaveCount(0);
      await expect(card.getByText('The records where due is before today')).toHaveCount(TILES.length);
      expect(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)).toBeLessThanOrEqual(0);
      await card.scrollIntoViewIfNeeded();
      await expectAccessible(page, `section[aria-labelledby="${await card.getAttribute('aria-labelledby')}"]`);
      await shoot(page, 'dashboard-card');

      await card.getByRole('button', { name: 'Save dashboard' }).focus();
      await page.keyboard.press('Enter');
      await expect(card.getByText('Saved. Only you can see it.')).toBeVisible();
      await expect(card.getByRole('link', { name: 'Open dashboard' })).toHaveAttribute('href', /^\/dashboards\/\?dashboardId=d-9$/);
      expect(saved).toEqual([{ key: 'dpr_1', body: { definition: DEFINITION, suggestedIn: { conversationId: CONV_ID, messageId: 'msg-b1', proposalId: 'dpr_1' } } }]);
      await expectAccessible(page, `section[aria-labelledby="${await card.getAttribute('aria-labelledby')}"]`);
    });
  });
}
