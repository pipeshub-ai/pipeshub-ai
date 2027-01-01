/** What the journeys of dashboards share: the two people and their tickets (deployment/e2e/seed_dashboards.py), and their sessions. */
import { randomBytes } from 'node:crypto';
import { expect, request as playwrightRequest, type APIRequestContext, type Page } from '@playwright/test';
import { apiBaseURL } from '../../fixtures/api-context.fixture';
import { test } from '../../fixtures/base.fixture';
import { loginViaUI, SIGN_IN_RETRIES } from '../../helpers/login.helper';
import { deleteUserByEmail, knownInGraph } from '../../helpers/members.helper';
import { closeTourWhenShown } from '../../helpers/tour.helper';

export interface Expected {
  all: number;
  mine: number;
  points: number;
  byPriority: Record<string, number>;
  byMonth: Record<string, number>;
  myTitles: string[];
  inOneProject: number | null;
  underOneTicket: number | null;
}

export interface Seed {
  definition: { title: string; queries: Record<string, unknown>; tiles: { title: string }[] } & Record<string, unknown>;
  /** The name of the project the admin cannot open; its tickets' titles begin with it. */
  hidden: string;
  /** The collection both can open. */
  shared: string;
  expected: Record<'admin' | 'member', Expected>;
}

function fromLane<T>(name: string): T {
  const value = process.env[name];
  // A skip on this lane would read as a pass.
  if (!value) throw new Error(`not on a stack with dashboards (run.sh harness): ${name} unset`);
  return JSON.parse(value) as T;
}

export interface Person {
  id?: string;
  email: string;
  password: string;
}

// Read when asked, not as a file loads: on a stack without dashboards their tests fail, and no other file with them.
export const lanesSeed = (): Seed => fromLane('E2E_DASHBOARDS_SEED');
export const lanesMember = (): Person => fromLane('E2E_DASHBOARDS_MEMBER');
/**
 * A person of this journey's own, for the seed's two have used up part of their minute by the time a later journey begins (see
 * COUNTED), and a report says so instead of waiting for it. `admin` makes them, and takes them away with `removePerson`.
 */
export async function newPerson(admin: APIRequestContext, fullName: string, role: 'admin' | 'member' = 'member'): Promise<Person> {
  // The one domain whose accounts take a starting password, as the seed's member has one.
  const email = `report-${randomBytes(4).toString('hex')}@${lanesMember().email.split('@')[1]}`;
  const password = `E2e-${randomBytes(6).toString('hex')}!Aa1`;
  const made = await admin.post('/api/v1/users', { data: { fullName, email, role, password } });
  expect(made.ok(), `the account: ${made.status()} ${await made.text()}`).toBe(true);
  return { id: await knownInGraph(admin, email), email, password };
}

export async function removePerson(admin: APIRequestContext, { id, email }: Person): Promise<void> {
  // An administrator is not deleted before they are none.
  const demoted = await admin.put(`/api/v1/users/${id}`, { data: { role: 'member' } });
  expect(demoted.ok(), `no administrator any more: ${demoted.status()} ${await demoted.text()}`).toBe(true);
  await deleteUserByEmail(admin, email);
}

export const ADMIN: Person = { email: process.env.TEST_USER_EMAIL ?? '', password: process.env.TEST_USER_PASSWORD ?? '' };
export const ROUTES = '/api/v1/dashboards';
/**
 * A dashboard that names something hidden opens after three seconds by design, and its tiles are counted after that. The server
 * counts a person sixty queries a minute: the journeys follow each other faster than people do, and past that the page waits for
 * the minute to end and then counts by itself.
 */
export const COUNTED = { timeout: 90_000 };

/** The longest a sign-in lasts: all its tries, and a minute for the pages around them on a slow machine. */
const SIGN_IN = SIGN_IN_RETRIES + 60_000;

/** The person's own session, for what the page has no button for yet. */
export async function signedIn(page: Page, who: Person): Promise<APIRequestContext> {
  await closeTourWhenShown(page);
  // A journey keeps its own time for what it does once signed in. 0 is no limit, as under the debugger.
  const { timeout } = test.info();
  if (timeout) test.info().setTimeout(timeout + SIGN_IN);
  const [request] = await Promise.all([
    page.waitForRequest((r) => /^Bearer /.test(r.headers().authorization ?? ''), { timeout: SIGN_IN }),
    loginViaUI(page, who.email, who.password),
  ]);
  const { authorization } = request.headers();
  return playwrightRequest.newContext({ baseURL: apiBaseURL(), extraHTTPHeaders: { Authorization: authorization! } });
}

/** A title nobody used before: a journey looks for its own dashboards and leaves alone what a person keeps on the same stack. */
export const ownTitle = (title: string): string => `${title} ${randomBytes(3).toString('hex')}`;

/** The person's dashboards with this title. */
export async function titled(api: APIRequestContext, title: string): Promise<{ id: string; title: string }[]> {
  const listed = await api.get(ROUTES, { params: { search: title } });
  expect(listed.status(), await listed.text()).toBe(200);
  return ((await listed.json()) as { items: { id: string; title: string }[] }).items;
}

export async function make(api: APIRequestContext, definition: unknown): Promise<string> {
  const made = await api.post(ROUTES, { data: { definition } });
  expect(made.status(), await made.text()).toBe(201);
  return ((await made.json()) as { id: string }).id;
}

/** Takes away what a journey made under its own title, also after it failed. */
export async function takeAway(api: APIRequestContext, title: string): Promise<void> {
  for (const { id } of await titled(api, title)) expect((await api.delete(`${ROUTES}/${id}`)).status()).toBe(204);
}

export const tile = (page: Page, title: string) => page.getByRole('region', { name: title, exact: true });

const MONTH = new Intl.DateTimeFormat('en-US', { month: 'short', year: 'numeric', timeZone: 'UTC' });
const PRIORITY: Record<string, string> = { HIGHEST: 'Highest', HIGH: 'High', MEDIUM: 'Medium', LOW: 'Low' };

async function asTable(page: Page, title: string): Promise<string[][]> {
  await tile(page, title).getByRole('button', { name: `Options for ${title}` }).click();
  await page.getByRole('menuitem', { name: 'View as table' }).click();
  const table = tile(page, title).getByRole('table');
  await expect(table).toBeVisible();
  const rows = table.getByRole('row');
  return (await rows.evaluateAll((all) => all.map((row) => [...row.querySelectorAll('th,td')].map((c) => c.textContent ?? '')))).slice(1);
}

/** Every tile of the seed's dashboard shows what this person can open, and no more. */
export async function expectNumbers(page: Page, title: string, want: Expected): Promise<void> {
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
