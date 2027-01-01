/**
 * Two people keep the same dashboard on the real stack: each reads their own numbers, counted from the thirty tickets
 * deployment/e2e/seed_dashboards.py wrote, and nothing of a project only one of them can open reaches the other, on the
 * page or in any answer. Then the one who sees more signs out and the other signs in, in the same browser, and nothing of the
 * first is left.
 */
import type { Page } from '@playwright/test';
import { expect, test } from '../fixtures/base.fixture';
import { adminApi } from '../helpers/labs-flag.helper';
import {
  ADMIN, answersOf, COUNTED, lanesMember, lanesSeed, make, ownTitle, ROUTES, signedIn, takeAway, tile, titled, type Expected, type Person,
  type Seed,
} from './support/dashboards';

let seed: Seed;
let MEMBER: Person;
const MONTH = new Intl.DateTimeFormat('en-US', { month: 'short', year: 'numeric', timeZone: 'UTC' });
const PRIORITY: Record<string, string> = { HIGHEST: 'Highest', HIGH: 'High', MEDIUM: 'Medium', LOW: 'Low' };

// Each test signs in by itself, as the person it is about.
test.use({ storageState: { cookies: [], origins: [] }, timezoneId: 'UTC', locale: 'en-US' });
test.describe.configure({ mode: 'serial' });

async function asTable(page: Page, title: string): Promise<string[][]> {
  await tile(page, title).getByRole('button', { name: `Options for ${title}` }).click();
  await page.getByRole('menuitem', { name: 'View as table' }).click();
  const table = tile(page, title).getByRole('table');
  await expect(table).toBeVisible();
  const rows = table.getByRole('row');
  return (await rows.evaluateAll((all) => all.map((row) => [...row.querySelectorAll('th,td')].map((c) => c.textContent ?? '')))).slice(1);
}

async function expectNumbers(page: Page, title: string, want: Expected): Promise<void> {
  await expect(page.getByRole('heading', { name: title })).toBeVisible(COUNTED);
  for (const [title, value] of [['All tickets', want.all], ['My overdue tickets', want.mine], ['Points', want.points]] as const) {
    await expect(tile(page, title).getByTestId('tile-figure')).toHaveText(String(value), COUNTED);
  }
  expect(Object.fromEntries(await asTable(page, 'By priority'))).toEqual(
    Object.fromEntries(Object.entries(want.byPriority).map(([key, n]) => [PRIORITY[key], String(n)])),
  );
  expect(await asTable(page, 'Created')).toEqual(
    Object.keys(want.byMonth).sort().map((month) => [MONTH.format(new Date(`${month}-15T00:00:00Z`)), String(want.byMonth[month])]),
  );
  const links = tile(page, 'What I have to do').getByRole('table').getByRole('link');
  await expect(links).toHaveCount(want.myTitles.length);
  expect((await links.allTextContents()).sort()).toEqual(want.myTitles);
  // For whoever cannot open it, a project reads as one that never was.
  for (const [title, count] of [['Under one ticket', want.underOneTicket], ['In one project', want.inOneProject], ['In a project that never was', null]] as const) {
    const one = tile(page, title);
    if (count === null) {
      await expect(one.getByText('Nothing here that you can open.')).toBeVisible(COUNTED);
      await expect(one.getByTestId('tile-figure')).toHaveCount(0);
    } else await expect(one.getByTestId('tile-figure')).toHaveText(String(count), COUNTED);
  }
}

/** What the answers say of a tile, each thing once, without its title and id. */
function toldOf(answers: { url: string; body: string }[], title: string): string[] {
  const bodies = answers.filter((a) => a.url.includes(`${ROUTES}/${ofAdmin}`)).map((a) => JSON.parse(a.body) as Record<string, never>);
  const listed = bodies.flatMap((b: { definition?: { tiles: { id: string; title: string }[] } }) => b.definition?.tiles ?? []);
  const id = listed.find((t) => t.title === title)?.id;
  expect(id, title).toBeTruthy();
  const said = bodies.flatMap((b: { tiles?: { tile: string }[]; description?: { tiles: { tile: string }[] } }) => [...(b.tiles ?? []), ...(b.description?.tiles ?? [])]);
  return [...new Set(said.filter((t) => t.tile === id).map((t) => JSON.stringify({ ...t, tile: '' })))].sort();
}

const adminsTitle = ownTitle('Our tickets');
const membersTitle = ownTitle('All we have to do');
let ofAdmin = '';

test.beforeAll(() => {
  seed = lanesSeed();
  MEMBER = lanesMember();
});
test.afterAll(async ({ browser }) => {
  const admin = await adminApi();
  await takeAway(admin, adminsTitle);
  await admin.dispose();
  // The member's session of the journey has ended: a new one takes away what they made.
  const page = await (await browser.newContext({ storageState: { cookies: [], origins: [] } })).newPage();
  const member = await signedIn(page, MEMBER);
  await takeAway(member, membersTitle);
  await member.dispose();
  await page.context().close();
});

test('each reads their own numbers, and the project of one is in no answer to the other', async ({ page }) => {
  expect(seed.expected.admin, 'the seed gives the two different numbers').not.toEqual(seed.expected.member);
  const answers = answersOf(page);
  const api = await signedIn(page, ADMIN);
  ofAdmin = await make(api, { ...seed.definition, title: adminsTitle });
  await page.goto(`/dashboards/?dashboardId=${ofAdmin}`);
  await expectNumbers(page, adminsTitle, seed.expected.admin);

  expect(answers.some((a) => a.url.includes(`${ofAdmin}/results`)), 'the answers were read').toBe(true);
  // Every field the two tiles were sent, and every word they show: the project that is hidden and the one that never was.
  const [hidden, missing] = ['In one project', 'In a project that never was'].map((title) => toldOf(answers, title));
  expect(hidden!.length, 'described and counted').toBeGreaterThanOrEqual(2);
  expect(hidden).toEqual(missing);
  const [shown, never] = await Promise.all(['In one project', 'In a project that never was'].map(async (title) => (await tile(page, title).innerText()).replace(title, '')));
  expect(shown).toBe(never);
  for (const { url, body } of answers) expect(body, url).not.toContain(seed.hidden);
  await expect(page.getByText(seed.hidden)).toHaveCount(0);
  await api.dispose();
});

// The member signs out and not the administrator: a sign-out ends every session the person has, and the administrator's is the one
// that all specs of the lane share. The member is also who can open what nobody else may see.
test('after one signs out, the other finds nothing of the first in the same browser', async ({ page }) => {
  const first = await signedIn(page, MEMBER);
  const ofMember = await make(first, { ...seed.definition, title: membersTitle });
  await page.goto(`/dashboards/?dashboardId=${ofMember}`);
  await expectNumbers(page, membersTitle, seed.expected.member);
  await page.goto(`/dashboards/?dashboardId=${ofAdmin}`);
  await expect(page.getByText("You can't open this any more.")).toBeVisible(COUNTED);
  await expect(page.getByText(adminsTitle)).toHaveCount(0);
  expect((await first.delete(`${ROUTES}/${ofAdmin}`)).status(), 'nobody deletes another person’s').toBe(404);
  await page.goto(`/dashboards/?dashboardId=${ofMember}`);
  await expect(tile(page, 'All tickets').getByTestId('tile-figure')).toHaveText(String(seed.expected.member.all), COUNTED);

  // As the menu does it: the server ends the session, and the page forgets its own.
  await page.getByRole('button', { name: /Workspace and account menu$/ }).click();
  await page.getByRole('button', { name: 'Log out' }).click();
  await page.waitForURL('**/login/**');
  await first.dispose();
  const ofTheFirst = [membersTitle, ofMember, seed.hidden, ...seed.expected.member.myTitles];
  const held = await page.evaluate(() => JSON.stringify([{ ...localStorage }, { ...sessionStorage }, document.body.innerText]));
  for (const word of ofTheFirst) expect(held).not.toContain(word);

  const answers = answersOf(page);
  const second = await signedIn(page, ADMIN);
  expect(await titled(second, membersTitle), 'nothing of the first is listed').toEqual([]);
  await page.goto('/dashboards/');
  await expect(page.getByRole('link', { name: adminsTitle })).toBeVisible(COUNTED);
  await expect(page.getByText(membersTitle)).toHaveCount(0);
  await page.goto(`/dashboards/?dashboardId=${ofMember}`);
  await expect(page.getByText("You can't open this any more.")).toBeVisible(COUNTED);
  for (const { url, body } of answers) for (const word of [membersTitle, seed.hidden]) expect(body, url).not.toContain(word);
  await second.dispose();
});
