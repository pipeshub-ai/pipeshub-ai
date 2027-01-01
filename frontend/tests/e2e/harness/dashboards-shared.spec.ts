/**
 * One person shares a dashboard with another, in the browser, on the real stack. The owner reads every word the other will get
 * before it is shared. The other sees their own numbers and no word of what only the owner can open, and neither does their copy.
 * An administrator stops the sharing: the page closes for the reader, and the owner is told. When the owner ends it while the reader
 * has the page open, the page closes at the next refresh, and the reader's pin of it goes with its title.
 */
import type { Page } from '@playwright/test';
import { expect, test } from '../fixtures/base.fixture';
import { answersOf } from './support/answers';
import {
  ADMIN, COUNTED, expectNumbers, lanesMember, lanesSeed, make, ownTitle, ROUTES, signedIn, takeAway, tile, type Person, type Seed,
} from './support/dashboards';

let seed: Seed;
let MEMBER: Person;
let title = '';
let pinned = '';
let shared = '';
/** The name of the project only the owner can open, and the ids of the places the three narrowed tiles name. */
let ownersWords: string[] = [];

// Each test signs in by itself, as the person it is about.
const SOMEBODY = { storageState: { cookies: [], origins: [] }, timezoneId: 'UTC', locale: 'en-US' };
test.use(SOMEBODY);
test.describe.configure({ mode: 'serial' });

test.beforeAll(() => {
  seed = lanesSeed();
  MEMBER = lanesMember();
  title = ownTitle('What we have to do');
  pinned = ownTitle('Pinned by two');
  ownersWords = [seed.hidden, ...new Set(JSON.stringify(seed.definition).match(/[^"]+-dash-[^"]+/g) ?? [])];
  expect(ownersWords, 'the project, the ticket and the project that never was').toHaveLength(4);
});
// The reader's copy and the owner's dashboard, also after a failure.
test.afterAll(async ({ browser }) => {
  for (const who of [ADMIN, MEMBER]) {
    const page = await browser.newPage(SOMEBODY);
    const api = await signedIn(page, who);
    for (const made of [title, pinned]) await takeAway(api, made);
    await api.dispose();
    await page.close();
  }
});

const share = (page: Page) => page.getByRole('button', { name: /Share$/ });

/** In the open panel: the administrator is found, picked and given the dashboard to read. */
async function giveToAdmin(page: Page): Promise<void> {
  const panel = page.getByRole('dialog');
  await panel.getByRole('textbox').fill(ADMIN.email);
  await panel.getByRole('checkbox').filter({ hasText: ADMIN.email }).click();
  await panel.getByRole('button', { name: /^Share$/ }).click();
  await expect(page.getByText('People who can read it: 1 · Everybody sees their own numbers')).toBeVisible();
}

test('the owner reads what the other will read, then shares it', async ({ page }) => {
  const api = await signedIn(page, MEMBER);
  shared = await make(api, { ...seed.definition, title });
  await page.goto(`/dashboards/?dashboardId=${shared}`);
  await expectNumbers(page, title, seed.expected.member);
  await share(page).click();
  const panel = page.getByRole('dialog');
  const words = panel.getByRole('group', { name: 'What they will read' });
  await expect(words).toContainText(title);
  for (const { title: named } of seed.definition.tiles) await expect(words).toContainText(named);
  await expect(panel.getByText(/nobody gets to open a record they could not open before/)).toBeVisible();
  await giveToAdmin(page);
  await api.dispose();
});

test('the reader sees their own numbers and no word only the owner can open, in the dashboard and in their copy of it', async ({ page }) => {
  const answers = answersOf(page);
  const nothingOfTheOwners = async () => {
    for (const { url, text } of await answers.all()) for (const word of ownersWords) expect(text, url).not.toContain(word);
  };
  const api = await signedIn(page, ADMIN);
  await page.goto('/dashboards/');
  const row = page.getByRole('row').filter({ has: page.getByRole('link', { name: title }) });
  await expect(row.getByText(/^Shared by /)).toBeVisible(COUNTED);
  await expect(row.getByRole('button'), 'nothing to delete it with').toHaveCount(0);
  await row.getByRole('link').click();
  await expect(page.getByText(/^Shared by .* · Everybody sees their own numbers$/)).toBeVisible(COUNTED);
  await expect(share(page)).toHaveCount(0);
  await expectNumbers(page, title, seed.expected.admin);
  expect((await answers.all()).some((a) => a.url.includes(`${shared}/results`)), 'the answers were read').toBe(true);
  await nothingOfTheOwners();
  expect((await api.put(`${ROUTES}/${shared}`, { data: { version: 1, shareRevision: 1, definition: { ...seed.definition, title } } })).status(), 'a reader changes nothing').toBe(404);
  expect((await api.delete(`${ROUTES}/${shared}`)).status(), 'and deletes nothing').toBe(404);

  await page.getByRole('button', { name: 'Make my own copy' }).click();
  await page.waitForURL((url) => ![null, shared].includes(url.searchParams.get('dashboardId')));
  await expect(share(page), 'the copy is theirs').toBeVisible(COUNTED);
  await expect(tile(page, 'All tickets').getByTestId('tile-figure')).toHaveText(String(seed.expected.admin.all), COUNTED);
  for (const narrowed of ['Under one ticket', 'In one project', 'In a project that never was']) {
    await expect(tile(page, narrowed).getByText(/It counts nothing until its filter is repaired/)).toBeVisible(COUNTED);
  }
  await nothingOfTheOwners();
  await api.dispose();
});

test('after an administrator stops the sharing the reader cannot open it, and the owner is told', async ({ page, browser }) => {
  const api = await signedIn(page, ADMIN);
  await page.goto(`/dashboards/?dashboardId=${shared}`);
  await expect(tile(page, 'All tickets').getByTestId('tile-figure')).toBeVisible(COUNTED);
  // The page has no button for it.
  const stopped = await api.post(`${ROUTES}/${shared}/admin-unshare`);
  expect(stopped.status(), await stopped.text()).toBe(200);
  await page.reload();
  await expect(page.getByText("You can't open this any more.")).toBeVisible(COUNTED);
  await expect(page.getByText(title)).toHaveCount(0);
  await api.dispose();

  const owners = await browser.newPage(SOMEBODY);
  const own = await signedIn(owners, MEMBER);
  await owners.goto(`/dashboards/?dashboardId=${shared}`);
  await expect(owners.getByText(/ stopped the sharing .*\. Only you can open this now\.$/)).toBeVisible(COUNTED);
  await own.dispose();
  await owners.close();
});

test('the reader’s pin goes, with its title, when the owner ends the sharing while the page is open', async ({ page, browser }) => {
  const own = await signedIn(page, MEMBER);
  // The one tile whose number both can have: nothing in it has to be taken out first.
  const tiles = seed.definition.tiles.filter((one) => one.title === 'All tickets') as { title: string; query: string }[];
  const queries = Object.fromEntries(tiles.map(({ query }) => [query, seed.definition.queries[query]]));
  const id = await make(own, { ...seed.definition, title: pinned, queries, tiles });
  await page.goto(`/dashboards/?dashboardId=${id}`);
  await expect(tile(page, 'All tickets').getByTestId('tile-figure')).toHaveText(String(seed.expected.member.all), COUNTED);
  await share(page).click();
  await giveToAdmin(page);
  await page.keyboard.press('Escape');
  await expect(page.getByRole('dialog')).toHaveCount(0);

  const theirs = await browser.newPage(SOMEBODY);
  const api = await signedIn(theirs, ADMIN);
  const pins = async () => JSON.stringify(await (await api.get('/api/v1/pins')).json());
  await theirs.goto(`/dashboards/?dashboardId=${id}`);
  await expect(tile(theirs, 'All tickets').getByTestId('tile-figure')).toHaveText(String(seed.expected.admin.all), COUNTED);
  await theirs.getByRole('button', { name: `Pin ${pinned}` }).click();
  const beside = theirs.getByRole('group', { name: 'Pinned files and dashboards' });
  await expect(beside.getByRole('link', { name: pinned })).toBeVisible();
  await expect.poll(pins).toContain(id);

  await share(page).click();
  await page.getByRole('dialog').getByRole('button', { name: /^Can view, / }).click();
  await page.getByRole('menuitem', { name: 'Remove' }).click();
  await page.getByRole('alertdialog', { name: 'Remove access?' }).getByRole('button', { name: 'Remove' }).click();
  await expect(page.getByText(/^People who can read it/)).toHaveCount(0);

  await expect(beside.getByRole('link', { name: pinned }), 'nobody has asked the server yet').toBeVisible();
  await theirs.getByRole('button', { name: 'Refresh' }).click();
  await expect(theirs.getByText("You can't open this any more.")).toBeVisible(COUNTED);
  // Without another page being opened: nothing else would ask for the pins again.
  await expect(theirs.getByText(pinned)).toHaveCount(0);
  const left = await pins();
  for (const word of [id, pinned]) expect(left, 'nor does the server say that it was there').not.toContain(word);
  expect((await api.put(`/api/v1/pins/dashboard/${id}`)).status(), 'and it cannot be pinned again').toBe(404);
  expect((await api.delete(`/api/v1/pins/dashboard/${id}`)).status(), 'their own row can still go').toBe(204);
  await api.dispose();
  await theirs.close();
  await own.dispose();
});
