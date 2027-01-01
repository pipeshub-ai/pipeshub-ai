/**
 * A report of a dashboard on the real stack: its maker keeps what they see, shares it, and the other person reads the maker's
 * numbers from then and not their own. One made from a project the other cannot open is given to nobody, and tells them nothing.
 */
import type { APIRequestContext, Browser, Page } from '@playwright/test';
import { expect, test } from '../fixtures/base.fixture';
import { answersOf } from './support/answers';
import {
  ADMIN, COUNTED, lanesMember, lanesSeed, make, ownTitle, signedIn, takeAway, tile, type Person, type Seed,
} from './support/dashboards';

let seed: Seed;
let member: Person;

test.use({ storageState: { cookies: [], origins: [] }, timezoneId: 'UTC', locale: 'en-US' });

const shared = ownTitle('Kept for both');
const closed = ownTitle('Kept for one');
/** What each made, taken away also after a failure. */
const made: { api: APIRequestContext; title: string; reports: string[] }[] = [];

test.beforeAll(() => {
  seed = lanesSeed();
  member = lanesMember();
});
test.afterAll(async () => {
  for (const { api, title, reports } of made) {
    for (const id of reports) expect((await api.delete(`/api/v1/artifacts/${id}`)).status()).toBe(204);
    await takeAway(api, title);
    await api.dispose();
  }
});

/** Somebody at their own screen, with a dashboard of two tiles under `title`. */
async function atWork(browser: Browser, who: Person, title: string) {
  const page = await (await browser.newContext({ storageState: { cookies: [], origins: [] }, timezoneId: 'UTC', locale: 'en-US' })).newPage();
  const api = await signedIn(page, who);
  const reports: string[] = [];
  made.push({ api, title, reports });
  const { queries, tiles, ...rest } = seed.definition;
  const only = tiles.filter((t) => ['All tickets', 'By priority'].includes(t.title));
  const dashboard = await make(api, { ...rest, title, queries: { all: queries.all }, tiles: only });
  return { page, api, reports, dashboard };
}

const figure = (page: Page) => tile(page, 'All tickets').getByTestId('tile-figure');

async function keep({ page, reports, dashboard }: Awaited<ReturnType<typeof atWork>>, all: number): Promise<string> {
  await page.goto(`/dashboards/?dashboardId=${dashboard}`);
  await expect(figure(page)).toHaveText(String(all), COUNTED);
  await page.getByRole('button', { name: 'Options for this dashboard' }).click();
  await page.getByRole('menuitem', { name: 'Save as report' }).click();
  await page.getByRole('alertdialog', { name: 'Save as report' }).getByRole('button', { name: 'Save report' }).click();
  const saved = page.getByRole('alertdialog', { name: 'Report saved' });
  await expect(saved).toBeVisible(COUNTED);
  await expect(saved.getByText('Only you can open it until you share it.')).toBeVisible();
  await saved.getByRole('button', { name: 'Open report' }).click();
  await expect(page).toHaveURL(/\/artifacts\/report\/?\?artifactId=/);
  const id = new URL(page.url()).searchParams.get('artifactId')!;
  reports.push(id);
  await expect(page.getByText(/^Values as they were on .* \(UTC\)$/)).toBeVisible(COUNTED);
  await expect(figure(page)).toHaveText(String(all));
  return id;
}

test('kept, opened, printed and shared: the other person reads the numbers of its maker', async ({ page, browser }) => {
  test.setTimeout(240_000);
  const { admin: theirs, member: own } = seed.expected;
  expect(theirs.all, 'the seed gives the two different numbers').not.toBe(own.all);
  const maker = await atWork(browser, ADMIN, shared);
  const id = await keep(maker, theirs.all);

  await maker.page.emulateMedia({ media: 'print' });
  await expect(figure(maker.page)).toBeVisible();
  await expect(maker.page.getByRole('button', { name: 'Print' })).toBeHidden();
  await maker.page.emulateMedia({ media: null });

  const reader = await signedIn(page, member);
  const address = `/api/v1/artifacts/${id}/report`;
  expect((await reader.get(address)).status(), 'nobody opens it before it is shared').toBe(404);
  const given = await maker.api.post(`/api/v1/artifacts/${id}/share`, { data: { userIds: [member.id] } });
  expect(given.ok(), `sharing: ${given.status()} ${await given.text()}`).toBe(true);
  await page.goto(`/artifacts/report/?artifactId=${id}`);
  await expect(page.getByRole('heading', { name: shared })).toBeVisible(COUNTED);
  await expect(figure(page)).toHaveText(String(theirs.all));
  await expect(page.getByText('Counted from what the person who made it could open then.')).toBeVisible();
  expect((await reader.delete(`/api/v1/artifacts/${id}`)).ok(), 'a reader deletes nothing').toBe(false);
  await reader.dispose();
});

test('made from a project the other cannot open: shared with nobody, and nothing of it is told', async ({ page, browser }) => {
  test.setTimeout(240_000);
  const maker = await atWork(browser, member, closed);
  const id = await keep(maker, seed.expected.member.all);

  const answers = answersOf(page);
  const other = await signedIn(page, ADMIN);
  const listed = await other.get('/api/v1/users/graph/list', { params: { search: ADMIN.email.split('@')[0], limit: 50 } });
  const { users } = (await listed.json()) as { users: { userId?: string; email?: string }[] };
  // The id of the account, which sharing takes.
  const them = users.find((u) => u.email?.toLowerCase() === ADMIN.email.toLowerCase())?.userId;
  expect(them, 'the administrator is known').toBeTruthy();
  const refused = await maker.api.post(`/api/v1/artifacts/${id}/share`, { data: { userIds: [them] } });
  expect(refused.status(), await refused.text()).toBe(400);
  await page.goto(`/artifacts/report/?artifactId=${id}`);
  await expect(page.getByText('This report is not available.')).toBeVisible(COUNTED);
  await page.goto('/artifacts/');
  await expect(page.getByRole('heading', { name: 'All artifacts' })).toBeVisible(COUNTED);
  // The heading is there before the list is asked for.
  for (const asked of [`/artifacts/${id}/report`, '/artifacts?']) {
    await expect.poll(async () => (await answers.all()).some((a) => a.url.includes(asked)), { message: `${asked} was answered`, ...COUNTED }).toBe(true);
  }
  for (const { url, body } of await answers.all()) for (const word of [closed, seed.hidden]) expect(body, url).not.toContain(word);
  await other.dispose();
});
