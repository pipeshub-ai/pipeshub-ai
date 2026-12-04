/**
 * Journey J-S2 (TS-UIS-08) and TS-A11Y-01 on an answer's Sources tab: the filter row narrows the sources list only,
 * the answer text stays as written, and the note says so. A source the viewer cannot read now is not listed.
 *
 * The browser talks only to the route mocks below: an assistant conversation whose answer cites four records (one
 * of them unreadable to the viewer) is served from `GET /api/v1/conversations/{id}/`, with each citation's
 * provenance as the server works it out for the viewer. Agent answers render through the same Sources tab component.
 * It runs in light and dark at 1440 and 375 px (SN_THEME, SN_WIDTH), and writes screenshots to SN_SHOTS when set.
 */
import { expect, test, type Page } from '@playwright/test';
import { createRequire } from 'node:module';
import { json, ME, serveChatShell } from './support/chat-shell';

const AXE_PATH = createRequire(__filename).resolve('axe-core/axe.min.js');

const THEME = (process.env.SN_THEME ?? 'light') as 'light' | 'dark';
const WIDTH = Number(process.env.SN_WIDTH ?? 1440);
const PHONE = WIDTH < 768;
const SHOTS = process.env.SN_SHOTS;

const PRIYA = { id: 'u-priya', name: 'Priya Shah', isCurrentUser: false };
const ARJUN = { id: 'u-arjun', name: 'Arjun Rao', isCurrentUser: false };
const DAY = 86_400_000;
const CONVERSATION = 'conv-sources';
const ANSWER = 'The renewal list price is 120 per seat [1], with a 10% discount for three years [2]. Support is extra [3].';


function citation(n: number, name: string, meta: Record<string, unknown>) {
  return {
    citationId: `cit-${n}`,
    citationData: {
      _id: `cit-${n}`,
      content: `Cited passage ${n} about pricing.`,
      chunkIndex: n,
      citationType: 'vectordb|document',
      metadata: {
        orgId: ME.orgId,
        recordId: `rec-${n}`,
        recordName: name,
        recordType: 'FILE',
        recordVersion: 1,
        origin: 'CONNECTOR',
        connector: 'SHAREPOINT ONLINE',
        connectorId: 'sp-1',
        extension: 'pdf',
        mimeType: 'application/pdf',
        previewRenderable: true,
        webUrl: `https://example.test/doc/${n}`,
        updatedAt: new Date(Date.now() - 3 * 3600_000).toISOString(),
        sourceCreatedAtTimestamp: Date.now() - 120 * DAY,
        sourceLastModifiedTimestamp: Date.now() - 6 * DAY,
        location: ['Sales', 'Pricing'],
        ...meta,
      },
    },
  };
}

const CITATIONS = [
  citation(1, 'Price list 2026.pdf', { author: PRIYA, lastModifiedBy: ARJUN }),
  citation(2, 'Multi-year discounts.pdf', { author: ARJUN, lastModifiedBy: ARJUN }),
  citation(3, 'Support tiers.pdf', { author: null, lastModifiedBy: null, connector: 'CONFLUENCE', connectorId: 'cf-1', recordType: 'CONFLUENCE_PAGE', extension: '', mimeType: 'text/html' }),
  // A record the viewer cannot read now: only its number comes back.
  { citationId: 'cit-4', citationData: { _id: 'cit-4', chunkIndex: 4, unavailable: true } },
];

function conversation() {
  const now = new Date().toISOString();
  const messages = [
    { _id: 'm-1', messageType: 'user_query', content: 'What is the renewal price?', contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [], referenceData: [], feedback: [], createdAt: now, updatedAt: now },
    {
      _id: 'm-2',
      messageType: 'bot_response',
      content: ANSWER,
      contentFormat: 'MARKDOWN',
      citations: CITATIONS,
      followUpQuestions: [],
      referenceData: [],
      feedback: [],
      createdAt: now,
      updatedAt: now,
    },
  ];
  return {
    conversation: {
      id: CONVERSATION,
      _id: CONVERSATION,
      title: 'Renewal price',
      initiator: ME.userId,
      createdAt: now,
      isShared: false,
      sharedWith: [],
      status: 'Complete',
      messages,
      modelInfo: { modelKey: 'm1', modelName: 'Model One', modelFriendlyName: 'Model One', chatMode: 'quick' },
      access: { isOwner: true, accessLevel: 'write' },
      pagination: { page: 1, limit: 20, totalCount: 2, totalPages: 1, hasNextPage: false, hasPrevPage: false },
    },
    filters: {},
    meta: {},
  };
}


async function mockApp(page: Page): Promise<{ requests: string[] }> {
  const seen = { requests: [] as string[] };
  await serveChatShell(page, THEME, seen.requests);
  await page.route(
    (url) => new RegExp(`^/api/v1/conversations/${CONVERSATION}/?$`).test(url.pathname),
    (route) => (route.request().method() === 'GET' ? json(route, conversation()) : route.fallback()),
  );
  return seen;
}

async function shot(page: Page, name: string) {
  if (!SHOTS) return;
  await page.screenshot({ path: `${SHOTS}/${name}-${THEME}-${WIDTH}.png`, fullPage: false });
}

const answer = (page: Page) => page.getByText(/The renewal list price is 120 per seat/).first();

/** Opens the conversation and its Sources tab; returns the answer as it read before. */
async function openSources(page: Page): Promise<string> {
  await page.goto(`/chat/?conversationId=${CONVERSATION}`);
  await expect(answer(page)).toBeVisible();
  const before = (await answer(page).textContent()) ?? '';
  await page.getByRole('tab', { name: /Sources/ }).first().click();
  await expect(page.getByText('Price list 2026.pdf').first()).toBeVisible();
  return before;
}

const sourceNames = (page: Page) =>
  page.locator('[data-record-provenance]').evaluateAll((lines) => lines.length);

test.use({ viewport: { width: WIDTH, height: PHONE ? 812 : 900 }, colorScheme: THEME, storageState: { cookies: [], origins: [] } });

test.describe('Sources tab narrowing', () => {
  test('J-S2: narrows the sources only, the answer is unchanged and the note says so @smoke', async ({ page }) => {
    const seen = await mockApp(page);
    const answerBefore = await openSources(page);
    expect(await sourceNames(page)).toBe(3);
    await shot(page, 'js2-sources');

    await page.getByRole('group', { name: 'Narrow these results' }).getByRole('button', { name: 'Author' }).click();
    await page.getByRole('checkbox', { name: 'Priya Shah' }).click();
    await page.keyboard.press('Escape');

    const note = page.getByTestId('sources-narrowing-note');
    await expect(note).toContainText('Showing 1 of 3 sources.');
    await expect(note).toContainText("Filtering this list doesn't change the answer.");
    expect(await sourceNames(page)).toBe(1);
    await expect(page.getByText('Multi-year discounts.pdf')).toHaveCount(0);
    // Narrowing a list is never a request: no search and no new message went out.
    expect(seen.requests.filter((r) => /POST .*\/(search|messages?|stream)/.test(r))).toEqual([]);
    await shot(page, 'js2-narrowed');

    await page.addScriptTag({ path: AXE_PATH });
    const serious = await page.evaluate(async () => {
      const axe = (window as unknown as { axe: { run: (ctx: unknown) => Promise<{ violations: { id: string; impact: string; nodes: { target: string[] }[] }[] }> } }).axe;
      const root = document.querySelector('[data-testid="sources-narrowing-note"]')?.parentElement ?? document.body;
      const { violations } = await axe.run(root);
      return violations
        .filter((v) => v.impact === 'serious' || v.impact === 'critical')
        .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(' ')).join(', ')}`);
    });
    expect(serious).toEqual([]);

    // The Sources tab sits in place of the answer; back on the Answer tab, the answer reads as it did.
    await page.getByRole('tab', { name: /Answer/ }).first().click();
    await expect(answer(page)).toHaveText(answerBefore);
  });

  test('TS-UIS-07 on Sources: a name on a source card adds that person', async ({ page }) => {
    await mockApp(page);
    await openSources(page);
    await page.getByRole('button', { name: 'Show only items by Arjun Rao' }).first().click();
    await expect(page.getByRole('button', { name: 'Author is Arjun Rao' })).toBeVisible();
    expect(await sourceNames(page)).toBe(1);
    await expect(page.getByTestId('sources-narrowing-note')).toContainText("1 source doesn't record an author");
  });
});
