/**
 * J-C2 (TS-UIC-03): the same filters inside an agent. The lookup names the agent, so it answers only with people
 * on records inside the agent's knowledge, and the turn keeps the agent's own scope beside the people.
 */
import { expect, test } from '@playwright/test';
import { AGENT_ID, ARJUN, ask, closeFilters, pickAuthor, serveComposerWorld } from './support/composer-world';
import { shoot } from './support/shots';

test.use({ viewport: { width: 1440, height: 900 } });

test.describe('Composer filters in an agent @smoke', () => {
  test('J-C2: the lookup sends agentKey and the turn keeps the agent scope', async ({ page }) => {
    const world = await serveComposerWorld(page);
    await page.goto(`/chat?agentId=${AGENT_ID}`);
    await page.getByTestId('composer-filters-button').click();
    await expect(page.getByTestId('composer-filters-panel')).toBeVisible();
    await pickAuthor(page, 'ar', ARJUN.name);
    expect(world.lookups.length).toBeGreaterThan(0);
    for (const lookup of world.lookups) expect(lookup.agentKey).toBe(AGENT_ID);
    await closeFilters(page);
    await shoot(page, 'agent-chips');

    await ask(page, 'What did Arjun write about pricing?');
    await expect.poll(() => world.sent.length).toBe(1);
    const filters = world.sent[0].filters as Record<string, unknown>;
    expect(filters.apps).toEqual(['conn-jira']);
    expect(filters.kb).toEqual([]);
    expect(filters.people).toEqual([{ roles: ['author'], ids: [ARJUN.id] }]);
  });
});
