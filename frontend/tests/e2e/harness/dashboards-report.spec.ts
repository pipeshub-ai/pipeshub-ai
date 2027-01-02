/**
 * A report of a dashboard on the real stack: its maker keeps what they see, shares it, and the other person reads the maker's
 * numbers from then and not their own. One made from tickets the other cannot open is not given to them, though they are an
 * administrator, and tells them nothing. Who makes them is new on the stack: what ran before has counted nothing for them.
 */
import type { APIRequestContext, Browser, Page } from '@playwright/test';
import { expect, test } from '../fixtures/base.fixture';
import { adminApi } from '../helpers/labs-flag.helper';
import { shareKbWith } from '../helpers/members.helper';
import { answersOf } from './support/answers';
import {
  COUNTED, lanesMember, lanesSeed, make, newPerson, ownTitle, removePerson, signedIn, takeAway, tile, type Person, type Seed,
} from './support/dashboards';

let seed: Seed;
let member: Person;
/** Makes the reports. They open the shared collection, as the administrator does. */
let maker: Person;
/** An administrator who was given nothing. */
let other: Person;
const people: Person[] = [];

test.use({ storageState: { cookies: [], origins: [] }, timezoneId: 'UTC', locale: 'en-US' });

const shared = ownTitle('Kept for both');
const closed = ownTitle('Kept for one');
/** What each made, taken away also after a failure. */
const made: { api: APIRequestContext; title: string; reports: string[] }[] = [];

test.beforeAll(async () => {
  test.setTimeout(240_000);
  seed = lanesSeed();
  member = lanesMember();
  const admin = await adminApi();
  people.push((maker = await newPerson(admin, 'Robin Report')));
  people.push((other = await newPerson(admin, 'Odette Other', 'admin')));
  await shareKbWith(admin, seed.shared, maker.email);
  await admin.dispose();
});
test.afterAll(async () => {
  for (const { api, title, reports } of made) {
    for (const id of reports) expect((await api.delete(`/api/v1/artifacts/${id}`)).status()).toBe(204);
    await takeAway(api, title);
    await api.dispose();
  }
  const admin = await adminApi();
  for (const person of people) await removePerson(admin, person);
  await admin.dispose();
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
  const work = await atWork(browser, maker, shared);
  const id = await keep(work, theirs.all);

  await work.page.emulateMedia({ media: 'print' });
  await expect(figure(work.page)).toBeVisible();
  await expect(work.page.getByRole('button', { name: 'Print' })).toBeHidden();
  await work.page.emulateMedia({ media: null });

  const reader = await signedIn(page, member);
  const address = `/api/v1/artifacts/${id}/report`;
  expect((await reader.get(address)).status(), 'nobody opens it before it is shared').toBe(404);
  const given = await work.api.post(`/api/v1/artifacts/${id}/share`, { data: { userIds: [member.id] } });
  expect(given.ok(), `sharing: ${given.status()} ${await given.text()}`).toBe(true);
  await page.goto(`/artifacts/report/?artifactId=${id}`);
  await expect(page.getByRole('heading', { name: shared })).toBeVisible(COUNTED);
  await expect(figure(page)).toHaveText(String(theirs.all));
  await expect(page.getByText('Counted from what the person who made it could open then.')).toBeVisible();
  expect((await reader.delete(`/api/v1/artifacts/${id}`)).ok(), 'a reader deletes nothing').toBe(false);
  await reader.dispose();
});

test('made from tickets the other cannot open: not shared with them, and nothing of it is told', async ({ page, browser }) => {
  test.setTimeout(240_000);
  const work = await atWork(browser, maker, closed);
  const id = await keep(work, seed.expected.admin.all);

  const answers = answersOf(page);
  const others = await signedIn(page, other);
  const refused = await work.api.post(`/api/v1/artifacts/${id}/share`, { data: { userIds: [other.id] } });
  expect(refused.status(), await refused.text()).toBe(400);
  await page.goto(`/artifacts/report/?artifactId=${id}`);
  await expect(page.getByText('This report is not available.')).toBeVisible(COUNTED);
  await page.goto('/artifacts/');
  await expect(page.getByRole('heading', { name: 'All artifacts' })).toBeVisible(COUNTED);
  // The heading is there before the list is asked for.
  for (const asked of [`/artifacts/${id}/report`, '/artifacts?']) {
    await expect.poll(async () => (await answers.all()).some((a) => a.url.includes(asked)), { message: `${asked} was answered`, ...COUNTED }).toBe(true);
  }
  for (const { url, text } of await answers.all()) for (const word of [closed, ...seed.expected.admin.myTitles]) expect(text, url).not.toContain(word);
  await others.dispose();
});
