/**
 * One person shares a dashboard with another, in the browser, on the real stack. The owner reads every word the other will get
 * before it is shared. The other sees their own numbers and no word of what only the owner can open, and neither does their copy.
 * An administrator stops the sharing: the page closes for the reader, and the owner is told.
 */
import type { Page } from '@playwright/test';
import { expect, test } from '../fixtures/base.fixture';
import {
  ADMIN, answersOf, COUNTED, expectNumbers, lanesMember, lanesSeed, make, ownTitle, ROUTES, signedIn, takeAway, tile, type Person, type Seed,
} from './support/dashboards';

let seed: Seed;
let MEMBER: Person;
let title = '';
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
  ownersWords = [seed.hidden, ...new Set(JSON.stringify(seed.definition).match(/[^"]+-dash-[^"]+/g) ?? [])];
  expect(ownersWords, 'the project, the ticket and the project that never was').toHaveLength(4);
});
// The owner's dashboard and the reader's copy, also after a failure. The owner first: whoever only reads one cannot delete it.
test.afterAll(async ({ browser }) => {
  for (const who of [MEMBER, ADMIN]) {
    const page = await browser.newPage(SOMEBODY);
    const api = await signedIn(page, who);
    await takeAway(api, title);
    await api.dispose();
    await page.close();
  }
});

const share = (page: Page) => page.getByRole('button', { name: /Share$/ });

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
  await panel.getByRole('textbox').fill(ADMIN.email);
  await panel.getByRole('checkbox').filter({ hasText: ADMIN.email }).click();
  await panel.getByRole('button', { name: /^Share$/ }).click();
  await expect(page.getByText('People who can read it: 1 · Everybody sees their own numbers')).toBeVisible();
  await api.dispose();
});

test('the reader sees their own numbers and no word only the owner can open, in the dashboard and in their copy of it', async ({ page }) => {
  const answers = answersOf(page);
  const nothingOfTheOwners = () => {
    for (const { url, body } of answers) for (const word of ownersWords) expect(body, url).not.toContain(word);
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
  expect(answers.some((a) => a.url.includes(`${shared}/results`)), 'the answers were read').toBe(true);
  nothingOfTheOwners();
  expect((await api.put(`${ROUTES}/${shared}`, { data: { version: 1, shareRevision: 1, definition: { ...seed.definition, title } } })).status(), 'a reader changes nothing').toBe(404);
  expect((await api.delete(`${ROUTES}/${shared}`)).status(), 'and deletes nothing').toBe(404);

  await page.getByRole('button', { name: 'Make my own copy' }).click();
  await page.waitForURL((url) => ![null, shared].includes(url.searchParams.get('dashboardId')));
  await expect(share(page), 'the copy is theirs').toBeVisible(COUNTED);
  await expect(tile(page, 'All tickets').getByTestId('tile-figure')).toHaveText(String(seed.expected.admin.all), COUNTED);
  for (const narrowed of ['Under one ticket', 'In one project', 'In a project that never was']) {
    await expect(tile(page, narrowed).getByText(/It counts nothing until its filter is repaired/)).toBeVisible(COUNTED);
  }
  nothingOfTheOwners();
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
