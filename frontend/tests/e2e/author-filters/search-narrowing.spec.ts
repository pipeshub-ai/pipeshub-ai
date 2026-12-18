/**
 * Journey J-S1 (TS-UIS-06, 07, 09), TS-FAIL-04, TS-A11Y-01 and TS-A11Y-02 on the search results page.
 *
 * The browser talks only to the route mocks below: `POST /api/v1/search` answers with 50 fixed results the first
 * time and, when the body carries `filters.people`, with the server's filtered answer. So the spec pins what the page
 * does with `author`, `lastModifiedBy`, the source dates and `location`, and what it sends, not what a store returns.
 * It runs in light and dark at 1440 and 375 px (SN_THEME, SN_WIDTH), and writes screenshots to SN_SHOTS when set.
 */
import { expect, test, type Page } from '@playwright/test';
import { createRequire } from 'node:module';
import { composer, json, ME, serveChatShell } from './support/chat-shell';

const AXE_PATH = createRequire(__filename).resolve('axe-core/axe.min.js');

const THEME = (process.env.SN_THEME ?? 'light') as 'light' | 'dark';
const WIDTH = Number(process.env.SN_WIDTH ?? 1440);
const PHONE = WIDTH < 768;
const SHOTS = process.env.SN_SHOTS;

const PRIYA = { id: 'u-priya', name: 'Priya Shah', isCurrentUser: false };
const ARJUN = { id: 'u-arjun', name: 'Arjun Rao', isCurrentUser: false };
const MEI = { id: ME.userId, name: 'Mei Lin', isCurrentUser: true };
const DAY = 86_400_000;


function hit(i: number, meta: Record<string, unknown>) {
  return {
    score: 0.9 - i / 200,
    citationType: 'vectordb|document',
    content: `Pricing passage ${i}: list prices and discounts for the renewal.`,
    metadata: {
      orgId: ME.orgId,
      recordId: `rec-${i}`,
      virtualRecordId: `v-${i}`,
      recordName: `Pricing doc ${String(i).padStart(2, '0')}`,
      recordType: 'FILE',
      origin: 'CONNECTOR',
      connector: 'SHAREPOINT ONLINE',
      connectorId: 'sp-1',
      extension: 'pdf',
      mimeType: 'application/pdf',
      webUrl: `https://example.test/doc/${i}`,
      updatedAt: new Date(Date.now() - 3 * 3600_000).toISOString(),
      sourceCreatedAtTimestamp: Date.now() - 90 * DAY,
      sourceLastModifiedTimestamp: Date.now() - 4 * DAY,
      location: ['Sales', 'Pricing', '2026'],
      ...meta,
    },
  };
}

/** 50 results: 12 by Priya (Arjun changed them last), 8 by Arjun, 30 that record no author (15 from Jira). */
const FIRST = Array.from({ length: 50 }, (_, i) => {
  if (i < 12) return hit(i, { author: PRIYA, lastModifiedBy: ARJUN });
  if (i < 20) return hit(i, { author: ARJUN, lastModifiedBy: MEI });
  if (i < 35) {
    return hit(i, { author: null, lastModifiedBy: null, connector: 'JIRA', connectorId: 'jira-1', recordType: 'TICKET', extension: '', mimeType: '', location: ['PRICE'] });
  }
  return hit(i, { author: null, lastModifiedBy: null });
});
/** The server's answer for Author = Priya over everything: more of hers than the first 50 held. */
const EVERYTHING = Array.from({ length: 15 }, (_, i) => hit(100 + i, { author: PRIYA, lastModifiedBy: ARJUN }));


interface Mock {
  searches: Record<string, unknown>[];
  failNext: boolean;
  /** The next search finds nothing. */
  emptyNext: boolean;
}

async function mockApp(page: Page): Promise<Mock> {
  const mock: Mock = { searches: [], failNext: false, emptyNext: false };
  await serveChatShell(page, THEME);
  await page.route('**/api/v1/search', (route) => {
    if (route.request().method() !== 'POST') return json(route, {});
    const body = route.request().postDataJSON() as Record<string, unknown>;
    mock.searches.push(body);
    if (mock.failNext) {
      mock.failNext = false;
      return json(route, { error: { message: 'Something went wrong' } }, 500);
    }
    if (mock.emptyNext) {
      mock.emptyNext = false;
      return json(route, { searchId: `s-${mock.searches.length}`, searchResponse: { searchResults: [] } });
    }
    const filtered = Boolean((body.filters as { people?: unknown } | undefined)?.people);
    return json(route, { searchId: `s-${mock.searches.length}`, searchResponse: { searchResults: filtered ? EVERYTHING : FIRST } });
  });
  return mock;
}

async function shot(page: Page, name: string) {
  if (!SHOTS) return;
  await page.screenshot({ path: `${SHOTS}/${name}-${THEME}-${WIDTH}.png`, fullPage: false });
}

const cards = (page: Page) => page.getByText(/^Pricing doc \d+$/);
const count = (page: Page) => page.getByTestId('narrowing-count');

async function search(page: Page, query: string, opts: { reload?: boolean } = { reload: true }) {
  if (opts.reload) await page.goto('/chat/');
  await page.getByRole('button', { name: 'Switch to search view' }).filter({ visible: true }).first().click({ timeout: 30_000 });
  await expect(page.getByRole('button', { name: 'Back to chat' }).filter({ visible: true }).first()).toBeVisible();
  const box = composer(page);
  await box.fill(query);
  await box.press('Enter');
  await expect(cards(page).first()).toBeVisible();
}

async function chooseAuthor(page: Page, name: string) {
  await page.getByRole('group', { name: 'Narrow these results' }).getByRole('button', { name: 'Author' }).click();
  await page.getByRole('checkbox', { name }).click();
  await page.keyboard.press('Escape');
}

async function seriousAxe(page: Page): Promise<string[]> {
  await page.addScriptTag({ path: AXE_PATH });
  return page.evaluate(async () => {
    const axe = (window as unknown as { axe: { run: (ctx: unknown) => Promise<{ violations: { id: string; impact: string; nodes: { target: string[] }[] }[] }> } }).axe;
    const root = document.querySelector('[data-record-provenance]')?.closest('main') ?? document.body;
    const { violations } = await axe.run(root);
    return violations
      .filter((v) => v.impact === 'serious' || v.impact === 'critical')
      .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(' ')).join(', ')}`);
  });
}

test.use({ viewport: { width: WIDTH, height: PHONE ? 812 : 900 }, colorScheme: THEME, storageState: { cookies: [], origins: [] } });

test.describe('Search results narrowing', () => {
  test('J-S1: narrow by Author with no request, then search everything, then Clear all @smoke', async ({ page }) => {
    const mock = await mockApp(page);
    await search(page, 'pricing');
    expect(mock.searches).toHaveLength(1);
    expect(mock.searches[0]).toMatchObject({ query: 'pricing', limit: 50 });
    await expect(cards(page)).toHaveCount(10);

    // Provenance on a card: source and folder trail, author, dates, and no sync time on the line.
    const first = page.locator('[data-record-provenance]').first();
    await expect(first).toContainText('Sales › Pricing › 2026');
    await expect(first).toContainText('Priya Shah');
    await expect(first).toContainText('Last modified 4 days ago');
    await expect(first).not.toContainText(/Synced|Unknown/);
    await shot(page, 'js1-results');

    await chooseAuthor(page, 'Priya Shah');
    await expect(count(page)).toHaveText('Showing 12 of 50 results');
    await expect(page.getByTestId('hidden-no-person')).toContainText("30 results don't record an author, so they're hidden");
    await expect(page.getByRole('button', { name: 'Author is Priya Shah' })).toBeVisible();
    expect(mock.searches).toHaveLength(1);
    await shot(page, 'js1-narrowed');

    expect(await seriousAxe(page)).toEqual([]);

    await page.getByRole('button', { name: 'Search everything with these filters' }).click();
    await expect(count(page)).toHaveText('15 results from searching everything with these filters');
    expect(mock.searches).toHaveLength(2);
    expect(mock.searches[1]).toMatchObject({
      query: 'pricing',
      filters: { people: [{ roles: ['author'], ids: [PRIYA.id] }] },
    });
    expect(mock.searches[1]).not.toHaveProperty('strictDates');
    await shot(page, 'js1-everything');

    // Two filters set: Clear all is offered and puts back the first list.
    await page.getByRole('button', { name: 'Show only items Arjun Rao last changed' }).first().click();
    await page.getByRole('button', { name: 'Clear all' }).click();
    await expect(count(page)).toHaveCount(0);
    await expect(cards(page)).toHaveCount(10);
    await expect(cards(page).first()).toHaveText('Pricing doc 00');
    expect(mock.searches).toHaveLength(2);

    // A new search resets the narrowing.
    await chooseAuthor(page, 'Arjun Rao');
    await expect(count(page)).toHaveText('Showing 8 of 50 results');
    // The results page has no composer of its own: a new search starts from chat, as a person would.
    await page.getByRole('button', { name: 'Back to chat' }).filter({ visible: true }).first().click();
    await search(page, 'pricing again', { reload: false });
    expect(mock.searches).toHaveLength(3);
    expect(mock.searches[2]).toMatchObject({ query: 'pricing again' });
    expect(mock.searches[2]).not.toHaveProperty('strictDates');
    await expect(count(page)).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Author is Arjun Rao' })).toHaveCount(0);
  });

  test('TS-UIS-07: a name on a card adds that person as the filter, with their mark', async ({ page }) => {
    await mockApp(page);
    await search(page, 'pricing');
    await page.getByRole('button', { name: 'Show only items Arjun Rao last changed' }).first().click();
    const chip = page.getByRole('button', { name: 'Last modified by is Arjun Rao' });
    await expect(chip).toBeVisible();
    // The mark is aria-hidden and decorative; its initials sit in the chip beside the name.
    await expect(chip).toContainText('AR');
    await expect(count(page)).toHaveText('Showing 12 of 50 results');
  });

  test('TS-UIS-09: filters that leave nothing show the filtered empty state and keep the chips', async ({ page }) => {
    const mock = await mockApp(page);
    await search(page, 'pricing');
    await chooseAuthor(page, 'Priya Shah');
    await page.getByRole('button', { name: 'Show only items Arjun Rao last changed' }).first().click();
    // Each filter offers only values the others leave, so nothing is left only after searching everything.
    mock.emptyNext = true;
    await page.getByRole('button', { name: 'Search everything with these filters' }).click();
    await expect(page.getByText('No results match these filters')).toBeVisible();
    await expect(cards(page)).toHaveCount(0);
    await expect(page.getByTestId('results-count')).toHaveText('0');
    await expect(page.getByRole('button', { name: 'Author is Priya Shah' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Last modified by is Arjun Rao' })).toBeVisible();
    await shot(page, 'js1-empty');
  });

  test('TS-FAIL-04: a failed search with filters shows the error and the chips stay', async ({ page }) => {
    const mock = await mockApp(page);
    await search(page, 'pricing');
    await chooseAuthor(page, 'Priya Shah');
    mock.failNext = true;
    await page.getByRole('button', { name: 'Search everything with these filters' }).click();
    // Next's route announcer is also role=alert; the error is the one with words in it.
    await expect(page.getByRole('alert').filter({ hasText: /\S/ })).toHaveText("Couldn't search with these filters. Try again.");
    await expect(page.getByRole('button', { name: 'Author is Priya Shah' })).toBeVisible();
    await expect(count(page)).toHaveText('Showing 12 of 50 results');
  });

  test('TS-A11Y-02: keyboard only, open a filter, choose a value, clear it, focus stays on the chip', async ({ page }) => {
    await mockApp(page);
    await search(page, 'pricing');
    const author = page.getByRole('group', { name: 'Narrow these results' }).getByRole('button', { name: 'Author' });
    await author.focus();
    await page.keyboard.press('Enter');
    const option = page.getByRole('checkbox', { name: 'Priya Shah' });
    await option.focus();
    await page.keyboard.press('Space');
    await page.keyboard.press('Escape');
    const clear = page.getByRole('button', { name: 'Clear Author filter' });
    await expect(clear).toBeVisible();
    await clear.focus();
    await page.keyboard.press('Enter');
    await expect(page.getByRole('button', { name: 'Clear Author filter' })).toHaveCount(0);
    await expect(author).toBeFocused();
    // A person-name button has a name and a tooltip.
    const name = page.getByRole('button', { name: 'Show only items by Priya Shah' }).first();
    await name.focus();
    await expect(page.getByRole('tooltip')).toHaveText('Show only items by Priya Shah');
  });
});
