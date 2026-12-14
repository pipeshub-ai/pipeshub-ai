/**
 * Journeys J-K1 (All records) and J-K2 (Collections): the Author chip and column on Knowledge. Collections show
 * neither: an uploaded file has no author edge, so there they could only list nothing.
 *
 * The browser talks only to the route mocks below: the listing answers with fixed records and the people lookup
 * (`GET /search/people`) with fixed people, so the spec pins what the page does with the lookup, `author`,
 * `lastModifiedBy` and `authorIds`, not what a store returns. It runs in light and dark at 1440 and 375 px (KA_THEME, KA_WIDTH), and writes screenshots to
 * KA_SHOTS when that is set.
 */
import { expect, test, type Page, type Route } from '@playwright/test';
import { createRequire } from 'node:module';

const AXE_PATH = createRequire(__filename).resolve('axe-core/axe.min.js');

const THEME = (process.env.KA_THEME ?? 'light') as 'light' | 'dark';
const WIDTH = Number(process.env.KA_WIDTH ?? 1440);
const PHONE = WIDTH < 768;
const SHOTS = process.env.KA_SHOTS;

const ME = { userId: 'u-mei', orgId: 'org-a' };
const PRIYA = { id: 'u-priya', name: 'Priya Shah' };
const ARJUN = { id: 'u-arjun', name: 'Arjun Rao' };
const COLLECTION = { id: 'kb-legal', name: 'Legal' };

function fakeJwt(): string {
  const enc = (o: object) => Buffer.from(JSON.stringify(o)).toString('base64url');
  return `${enc({ alg: 'none', typ: 'JWT' })}.${enc({ ...ME, email: 'mei@example.test', exp: Math.floor(Date.now() / 1000) + 3600 })}.sig`;
}

const DAY = 86_400_000;
const NOW = Date.UTC(2026, 10, 20);

function record(id: string, name: string, extra: Record<string, unknown> = {}) {
  return {
    id,
    name,
    nodeType: 'record',
    parentId: null,
    origin: 'CONNECTOR',
    connector: 'SHAREPOINT ONLINE',
    recordType: 'FILE',
    extension: 'docx',
    hasChildren: false,
    indexingStatus: 'COMPLETED',
    sizeInBytes: 20_480,
    createdAt: NOW - 30 * DAY,
    updatedAt: NOW - 2 * DAY,
    permission: { role: 'READER', canEdit: false, canDelete: false },
    ...extra,
  };
}

const P1 = record('rec-p1', 'P1 Renewal terms.docx', { author: { ...PRIYA, isCurrentUser: false }, lastModifiedBy: { ...ARJUN, isCurrentUser: false } });
const D1 = record('rec-d1', 'D1 Board notes.docx', { author: null });
const UPLOAD = record('rec-u1', 'U1 Uploaded contract.pdf', {
  origin: 'COLLECTION',
  connector: 'KB',
  connectorId: COLLECTION.id,
  extension: 'pdf',
  author: null,
});

const AVAILABLE = {
  nodeTypes: [],
  recordTypes: [{ id: 'FILE', label: 'File' }],
  origins: [
    { id: 'COLLECTION', label: 'Collections' },
    { id: 'CONNECTOR', label: 'Connectors' },
  ],
  connectors: [{ id: 'sp-1', label: 'SharePoint' }],
  indexingStatus: [{ id: 'COMPLETED', label: 'Completed' }],
};

const PEOPLE = [
  { id: ME.userId, name: 'Mei Lin', isCurrentUser: true },
  { ...PRIYA, isCurrentUser: false },
];

function listing(items: unknown[], applied: Record<string, string | null> = {}, inCollection = false) {
  const node = { id: COLLECTION.id, name: COLLECTION.name, nodeType: 'app', origin: 'COLLECTION' };
  return {
    success: true,
    error: null,
    id: inCollection ? COLLECTION.id : null,
    currentNode: inCollection ? node : null,
    parentNode: null,
    ...(inCollection ? { breadcrumbs: [node] } : {}),
    items,
    pagination: { page: 1, limit: 50, totalItems: items.length, totalPages: 1, hasNext: false, hasPrev: false, nextCursor: null, prevCursor: null },
    filters: {
      applied: { q: null, nodeTypes: null, recordTypes: null, origins: null, connectorIds: null, authorIds: null, indexingStatus: null, createdAt: null, updatedAt: null, size: null, sortBy: 'name', sortOrder: 'asc', ...applied },
      available: AVAILABLE,
    },
    permissions: { role: 'READER', canUpload: false, canCreateFolders: false, canEdit: false, canDelete: false, canManagePermissions: false },
  };
}

const json = (route: Route, body: unknown, status = 200) =>
  route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });

interface Mock {
  /** Every listing request, so a test can read the authorIds it carried. */
  listings: URL[];
  /** Answer the next listings with a server error. */
  failListings: boolean;
  /** Every people lookup, so a test can read its q and connectorIds. */
  people: URL[];
}

async function mockApp(page: Page): Promise<Mock> {
  const mock: Mock = { listings: [], failListings: false, people: [] };
  await page.addInitScript(
    ([theme, mark]) => {
      window.localStorage.setItem('pipeshub_signed_in', mark);
      window.localStorage.setItem('pipeshub-theme-preference', theme);
    },
    [THEME, `${ME.userId}:${ME.orgId}`],
  );
  // Anything the page asks that this spec does not answer gets an empty success, never the network.
  await page.route('**/api/**', (route) => json(route, {}));
  await page.route('**/socket.io/**', (route) => route.abort());
  await page.route('**/api/v1/userAccount/refresh/token', (route) => json(route, { accessToken: fakeJwt() }));
  await page.route(/\/api\/v1\/users\/[^/?]+(\?|$)/, (route) =>
    json(route, { _id: ME.userId, userId: ME.userId, orgId: ME.orgId, fullName: 'Mei Lin', email: 'mei@example.test', hasLoggedIn: true, role: 'member' }),
  );
  await page.route(/\/api\/v1\/userGroups\/users\//, (route) => json(route, []));
  await page.route('**/api/v1/users/by-ids', (route) => json(route, []));
  // No licence notice: the catch-all's `{}` is not a notice, and the page's banner reads `connectors` from it.
  await page.route('**/api/v1/license/notice', (route) => json(route, { error: { message: 'Not found' } }, 404));
  await page.route('**/api/v1/configurationManager/platform/feature-flags/effective', (route) =>
    json(route, { featureFlags: {}, agentHarness: { useHarness: false, harnessMajor: 2, reason: 'disabled', resumeInFlightRuns: false, harnessOn: false } }),
  );
  await page.route('**/api/v1/agent-harness/inbox/count', (route) =>
    json(route, { unread: 0, waiting: 0, badge: 0, paused: false, pausedUntil: null }),
  );
  const chats = { conversations: [], source: 'owned', pagination: { page: 1, limit: 20, totalCount: 0, totalPages: 0, hasNextPage: false, hasPrevPage: false } };
  await page.route('**/api/v1/conversations*', (route) => (route.request().method() === 'GET' ? json(route, chats) : route.fallback()));
  // A crash leaves a blank page; say why in the test output.
  page.on('pageerror', (error) => console.log(`pageerror: ${error.message}`));
  page.on('console', (msg) => {
    if (msg.type() === 'error') console.log(`console.error: ${msg.text().slice(0, 300)}`);
  });
  await page.route('**/api/v1/search/people**', (route) => {
    const url = new URL(route.request().url());
    mock.people.push(url);
    const q = (url.searchParams.get('q') ?? '').trim().toLowerCase();
    const found = q ? PEOPLE.filter((p) => p.name.toLowerCase().split(' ').some((w) => w.startsWith(q))) : PEOPLE.filter((p) => p.isCurrentUser);
    return json(route, found);
  });
  await page.route('**/api/v1/knowledgeBase/knowledge-hub/nodes**', (route) => {
    const url = new URL(route.request().url());
    mock.listings.push(url);
    if (mock.failListings) return json(route, { error: { message: 'Something went wrong' } }, 500);
    const inCollection = url.pathname.includes(`/nodes/app/${COLLECTION.id}`);
    const authorIds = url.searchParams.get('authorIds');
    const browsingCollectionsRoot = url.searchParams.get('nodeTypes') === 'app';
    if (browsingCollectionsRoot) {
      return json(route, listing([{ id: COLLECTION.id, name: COLLECTION.name, nodeType: 'app', parentId: null, origin: 'COLLECTION', connector: 'KB', hasChildren: true, permission: { role: 'OWNER', canEdit: true, canDelete: true } }]));
    }
    const pool = inCollection ? [UPLOAD, { ...P1, origin: 'COLLECTION', connector: 'KB', connectorId: COLLECTION.id }] : [P1, D1, UPLOAD];
    const items = authorIds
      ? pool.filter((r) => {
          const author = (r as { author?: { id: string } | null }).author;
          return !!author && authorIds.split(',').includes(author.id);
        })
      : pool;
    return json(route, listing(items, { authorIds }, inCollection));
  });
  return mock;
}

async function shot(page: Page, name: string) {
  if (!SHOTS) return;
  await page.screenshot({ path: `${SHOTS}/${name}-${THEME}-${WIDTH}.png`, fullPage: false });
}

const chipLabels = (page: Page) =>
  page.getByTestId('kb-filter-chips').locator('button').evaluateAll((buttons) =>
    buttons
      .map((b) => Array.from(b.querySelectorAll('span')).map((s) => s.textContent ?? ''))
      .map((texts) => ['Type', 'Status', 'Source', 'Connector', 'Author', 'Size'].find((l) => texts.includes(l)))
      .filter(Boolean),
  );

async function chooseAuthor(page: Page, name: string) {
  await page.getByTestId('kb-filter-chips').getByRole('button', { name: /^Author/ }).click();
  // The options come from the people lookup, by name, once the filter is open.
  await page.getByRole('dialog').getByRole('textbox').fill(name.split(' ')[0]!.slice(0, 4));
  await page.getByRole('dialog').getByText(name, { exact: true }).click();
  await page.keyboard.press('Escape');
  await page.getByRole('button', { name: 'Apply filters' }).click();
}

test.use({ viewport: { width: WIDTH, height: PHONE ? 812 : 900 }, colorScheme: THEME });

test.describe('Knowledge Author filter', () => {
  test('J-K1: All records, Author after Connector, filter in the URL, blank cell, modifier tooltip', async ({ page }) => {
    const mock = await mockApp(page);
    await page.goto('/knowledge-base/?view=all-records');
    await expect(page.getByRole('row', { name: P1.name })).toBeVisible();

    expect(await chipLabels(page)).toEqual(['Type', 'Status', 'Source', 'Connector', 'Author', 'Size']);
    // The page loads without asking for people; the filter asks when it is opened.
    expect(mock.people).toEqual([]);
    for (const listed of mock.listings) expect(listed.searchParams.get('include') ?? '').not.toContain('authors');

    if (!PHONE) {
      await expect(page.getByRole('columnheader', { name: 'Author' })).toBeVisible();
      const p1 = page.getByRole('row', { name: P1.name });
      await expect(p1.getByText(PRIYA.name)).toBeVisible();
      await expect(p1.getByText('PS', { exact: true })).toBeVisible();
      // D3: no author recorded is a blank cell, not a word.
      for (const blank of [D1.name, UPLOAD.name]) {
        const row = page.getByRole('row', { name: blank });
        await expect(row.getByText(/^[A-Z]{1,2}$/)).toHaveCount(0);
        await expect(row).not.toContainText(/Unknown|Not recorded/);
      }
      await p1.getByText(/2026/).last().hover();
      await expect(page.getByRole('tooltip')).toHaveText(`Last modified by ${ARJUN.name}`);
      await page.mouse.move(0, 0);
      await shot(page, 'jk1-all-records');
    } else {
      // TS-UIK-04: hidden on phones like Size and Created.
      await expect(page.getByRole('columnheader', { name: 'Author' })).toHaveCount(0);
      await expect(page.getByRole('columnheader', { name: 'Size' })).toHaveCount(0);
    }

    await chooseAuthor(page, PRIYA.name);
    await expect(page).toHaveURL(/authorIds=u-priya/);
    await expect(page.getByRole('row', { name: P1.name })).toBeVisible();
    await expect(page.getByRole('row', { name: D1.name })).toHaveCount(0);
    expect(mock.listings.at(-1)?.searchParams.get('authorIds')).toBe(PRIYA.id);
    await shot(page, 'jk1-filtered');

    await page.reload();
    await expect(page).toHaveURL(/authorIds=u-priya/);
    await expect(page.getByRole('row', { name: P1.name })).toBeVisible();
    await expect(page.getByRole('row', { name: D1.name })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Clear Author filter' })).toBeVisible();
    expect(mock.listings.at(-1)?.searchParams.get('authorIds')).toBe(PRIYA.id);
  });

  test('TS-A11Y-01: no serious or critical axe violations on Knowledge with the Author filter set', async ({ page }) => {
    await mockApp(page);
    await page.goto(`/knowledge-base/?view=all-records&authorIds=${PRIYA.id}`);
    await expect(page.getByRole('row', { name: P1.name })).toBeVisible();
    await page.addScriptTag({ path: AXE_PATH });
    const serious = await page.evaluate(async () => {
      const axe = (window as unknown as { axe: { run: (ctx: unknown) => Promise<{ violations: { id: string; impact: string; nodes: { target: string[]; html: string; failureSummary?: string }[] }[] }> } }).axe;
      const { violations } = await axe.run(document.querySelector('[data-testid="kb-filter-chips"]')?.closest('main') ?? document.body);
      return violations
        .filter((v) => v.impact === 'serious' || v.impact === 'critical')
        .map((v) => `${v.id}: ${v.nodes.map((n) => `${n.target.join(' ')} ${n.html.slice(0, 160)} ${(n.failureSummary ?? '').replace(/\s+/g, ' ').slice(0, 200)}`).join(', ')}`);
    });
    expect(serious).toEqual([]);
  });

  test('J-K2: Collections show no Author chip or column, and a link with authorIds still lists the files', async ({ page }) => {
    const mock = await mockApp(page);
    await page.goto(`/knowledge-base/?nodeType=app&nodeId=${COLLECTION.id}`);
    await expect(page.getByRole('row', { name: UPLOAD.name })).toBeVisible();

    expect(await chipLabels(page)).toEqual(['Type', 'Status', 'Size']);
    await expect(page.getByRole('columnheader', { name: 'Author' })).toHaveCount(0);
    await shot(page, 'jk2-collection');

    // An older link that names an author applies no hidden filter: the files are listed and no authorIds is sent.
    await page.goto(`/knowledge-base/?nodeType=app&nodeId=${COLLECTION.id}&authorIds=${PRIYA.id}`);
    await expect(page.getByRole('row', { name: UPLOAD.name })).toBeVisible();
    expect(await chipLabels(page)).toEqual(['Type', 'Status', 'Size']);
    expect(mock.listings.length).toBeGreaterThan(0);
    for (const listing of mock.listings) expect(listing.searchParams.has('authorIds')).toBe(false);
    expect(mock.people).toEqual([]);
    await shot(page, 'jk2-old-author-link');
  });

  test('TS-FAIL-04: a failed listing shows the error state and the chips stay', async ({ page }) => {
    const mock = await mockApp(page);
    await page.goto(`/knowledge-base/?view=all-records&authorIds=${PRIYA.id}`);
    await expect(page.getByRole('row', { name: P1.name })).toBeVisible();

    mock.failListings = true;
    await page.getByRole('button', { name: 'Clear Author filter' }).click();
    await page.getByRole('button', { name: 'Apply filters' }).click();
    await expect(page.getByText(/went wrong|couldn.t|could not|failed/i).first()).toBeVisible();
    expect(await chipLabels(page)).toEqual(['Type', 'Status', 'Source', 'Connector', 'Author', 'Size']);
  });
});
