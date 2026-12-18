/**
 * J-C1 (TS-UIC-02, TS-UIC-05, TS-FAIL-04, TS-A11Y-02): "Answer only from" in the assistant composer.
 * Every API is served by the spec (support/composer-world.ts), so it needs only the built app:
 *   npx playwright test tests/e2e/author-filters --project=served-ui
 */
import { expect, test, type Page } from '@playwright/test';
import { ARJUN, CONV_ID, ask, closeFilters, pickAuthor, serveComposerWorld } from './support/composer-world';
import { shoot } from './support/shots';

test.use({ viewport: { width: 1440, height: 900 } });

const filtersPanel = (page: Page) => page.getByTestId('composer-filters-panel');

async function openFilters(page: Page) {
  await page.getByTestId('composer-filters-button').click();
  await expect(filtersPanel(page)).toBeVisible();
}

test.describe('Composer filters in the assistant @smoke', () => {
  test('J-C1: filters go with every question until removed', async ({ page }) => {
    const world = await serveComposerWorld(page);
    await page.goto('/chat');
    await openFilters(page);
    await expect(filtersPanel(page).getByText('Answer only from')).toBeVisible();
    await expect(filtersPanel(page).getByText('Applies to your next question and stays until you remove it.')).toBeVisible();

    await pickAuthor(page, 'ar', ARJUN.name);
    expect(world.lookups.some((l) => l.q === 'ar' && !('agentKey' in l))).toBe(true);
    // Back on the home: the Author row now names who is chosen, and no kind this build lacks (Type) is offered.
    await expect(filtersPanel(page).getByRole('button', { name: `Author: ${ARJUN.name}` })).toBeVisible();
    await expect(filtersPanel(page).getByRole('button', { name: /^Type: / })).toHaveCount(0);
    await shoot(page, 'assistant-popover');
    await closeFilters(page);

    const row = page.getByTestId('composer-filters-row');
    await expect(row.getByRole('button', { name: `Author is ${ARJUN.name}` })).toBeVisible();
    await shoot(page, 'assistant-chips');

    // Keyboard and names (TS-A11Y-02; axe is not used): the button says how many are set and opens by keyboard.
    const filtersButton = page.getByRole('button', { name: 'Filters, 1 set' });
    await expect(filtersButton).toBeVisible();
    await expect(row).toHaveAttribute('aria-label', 'Answer only from');
    await filtersButton.focus();
    await page.keyboard.press('Enter');
    await expect(filtersPanel(page)).toBeVisible();
    await closeFilters(page);
    await expect(filtersButton).toBeFocused();

    await ask(page, 'What changed in pricing?');
    await expect.poll(() => world.sent.length).toBe(1);
    const first = world.sent[0];
    expect((first.filters as Record<string, unknown>).people).toEqual([{ roles: ['author'], ids: [ARJUN.id] }]);
    expect(first.filters).not.toHaveProperty('types');
    for (const key of ['createdAfter', 'createdBefore', 'modifiedAfter', 'modifiedBefore', 'strictDates']) {
      expect(first).not.toHaveProperty(key);
    }
    expect((first.appliedFilters as Record<string, unknown>).people).toEqual([
      { roles: ['author'], ids: [ARJUN.id], labels: [ARJUN.name] },
    ]);
    // The sent question shows what it was limited to under it. A wide screen opens the right column, which hides the
    // clauses by design (panelTakesTabs); a narrower window closes it, and the clause must show.
    if (await page.getByRole('tab', { name: 'Context' }).isVisible()) await page.setViewportSize({ width: 900, height: 860 });
    await expect(page.getByTestId('sent-composer-filter').first()).toBeVisible();

    // D5: the chips stay for the next question.
    await expect(row.getByRole('button', { name: `Author is ${ARJUN.name}` })).toBeVisible();
    await ask(page, 'And for enterprise?');
    await expect.poll(() => world.sent.length).toBe(2);
    expect((world.sent[1].filters as Record<string, unknown>).people).toEqual([{ roles: ['author'], ids: [ARJUN.id] }]);

    // Removing the last chip removes it from the next question (TS-A11Y-02).
    await row.getByRole('button', { name: 'Clear Author filter' }).focus();
    await page.keyboard.press('Enter');
    await expect(page.getByTestId('composer-filters-row')).toHaveCount(0);
    await ask(page, 'Anything else?');
    await expect.poll(() => world.sent.length).toBe(3);
    expect((world.sent[2].filters as Record<string, unknown> | undefined)?.people).toBeUndefined();
  });

  test('a large org: the Author list scrolls inside the fixed-height popover and says only the first 20 are listed', async ({ page }) => {
    await serveComposerWorld(page);
    // A full page from the lookup: 15 linked people (three with a "(Contractor)" suffix), then 5 members.
    const names = ['Asha Rao (Contractor)', 'Ben Ortiz (Contractor)', 'Kai Moreno (Contractor)'];
    const page20 = Array.from({ length: 20 }, (_, i) => ({
      id: `u-${i}`, name: names[i] ?? `Person ${String(i).padStart(2, '0')}`, isCurrentUser: false, linked: i < 15,
    }));
    await page.route('**/api/v1/search/people*', (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(page20) }));
    await page.goto('/chat');
    await openFilters(page);
    // The home lists only the kinds; the people list is in the Author view.
    await filtersPanel(page).getByRole('button', { name: /^Author: / }).click();
    const list = filtersPanel(page).getByRole('listbox');
    await expect(list.getByRole('option', { name: 'Asha Rao (Contractor)' })).toBeVisible();
    await shoot(page, 'composer-large-org');

    // The popover is one fixed height in every view (--space-9 * 8, 512px, never past the room the window leaves it): the list scrolls
    // inside it and the popover does not fill the screen. Measured against the popover itself, not a pixel constant.
    const popover = (await page.locator('.rt-PopoverContent').first().boundingBox())!;
    expect(popover.height).toBeLessThanOrEqual(512 + 1);
    expect(popover.height).toBeLessThan(page.viewportSize()!.height);
    const box = await list.boundingBox();
    expect(box!.height).toBeLessThanOrEqual(popover.height);
    expect(await list.evaluate((el) => el.scrollHeight > el.clientHeight)).toBe(true);
    const panel = await filtersPanel(page).boundingBox();
    expect(panel!.height).toBeLessThanOrEqual(popover.height);

    // Initials skip the suffix.
    await expect(list.getByRole('option', { name: 'Asha Rao (Contractor)' })).toContainText('AR');

    const note = filtersPanel(page).getByText('Showing the first 20 people. Type a name to find others.');
    await note.scrollIntoViewIfNeeded();
    await expect(note).toBeVisible();
    await shoot(page, 'composer-large-org-end');
  });

  test('TS-FAIL-04: a failed answer shows the error and keeps the chips', async ({ page }) => {
    const world = await serveComposerWorld(page);
    await page.goto('/chat');
    await openFilters(page);
    await pickAuthor(page, 'ar', ARJUN.name);
    await closeFilters(page);
    world.failNextStream(503);
    await ask(page, 'pricing');
    await expect.poll(() => world.sent.length).toBe(1);
    const row = page.getByTestId('composer-filters-row');
    await expect(row.getByRole('button', { name: `Author is ${ARJUN.name}` })).toBeVisible();
    await ask(page, 'pricing again');
    await expect.poll(() => world.sent.length).toBe(2);
    expect((world.sent[1].filters as Record<string, unknown>).people).toEqual([{ roles: ['author'], ids: [ARJUN.id] }]);
  });

  test('TS-UIC-05: reopening a conversation replays its last question as chips', async ({ page }) => {
    const world = await serveComposerWorld(page, {
      savedMessages: savedTurns({
        people: [{ roles: ['author'], ids: [ARJUN.id], labels: [ARJUN.name] }],
      }),
    });
    await page.goto(`/chat?conversationId=${CONV_ID}`);
    const row = page.getByTestId('composer-filters-row');
    await expect(row.getByRole('button', { name: `Author is ${ARJUN.name}` })).toBeVisible();
    await shoot(page, 'assistant-replay');
    await ask(page, 'follow-up');
    await expect.poll(() => world.sent.length).toBe(1);
    expect((world.sent[0].filters as Record<string, unknown>).people).toEqual([{ roles: ['author'], ids: [ARJUN.id] }]);
  });

  test("TS-UIC-05: another person's turn in a shared chat replays no people", async ({ page }) => {
    // The server removes `people` for anyone but the sender; the page shows what it gets and nothing more.
    await serveComposerWorld(page, { savedMessages: savedTurns({}) });
    await page.goto(`/chat?conversationId=${CONV_ID}`);
    await expect(page.getByRole('textbox').first()).toBeVisible();
    await expect(page.getByTestId('composer-filters-row')).toHaveCount(0);
    await expect(page.getByTestId('sent-composer-filter').filter({ hasText: 'Author' })).toHaveCount(0);
  });
});

function savedTurns(applied: Record<string, unknown>): Array<Record<string, unknown>> {
  const now = new Date().toISOString();
  const base = { contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [], referenceData: [], createdAt: now, updatedAt: now, feedback: [] };
  return [
    { ...base, _id: 'msg-u1', messageType: 'user_query', content: 'pricing', appliedFilters: { apps: [], kb: [], ...applied } },
    { ...base, _id: 'msg-b1', messageType: 'bot_response', content: 'Pricing is set per seat.', status: 'complete' },
  ];
}
