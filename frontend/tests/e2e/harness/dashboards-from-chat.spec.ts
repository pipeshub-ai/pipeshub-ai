/**
 * A dashboard asked for in the chat, on the real stack with the scripted model: the answer brings a card with the asker's own
 * numbers, Save keeps it once however often it is pressed, and its page opens. Somebody the chat is shared with is given no
 * card, and nothing of what was suggested or counted. Then a saved one is changed in a chat, over the version it was made from
 * and never over a later one; what is suggested as a dashboard of its own is saved beside it; its history has every version, and
 * an older one comes back.
 */
import type { APIRequestContext } from '@playwright/test';
import { expect, test } from '../fixtures/base.fixture';
import { answersOf } from './support/answers';
import {
  ADMIN, COUNTED, lanesMember, lanesSeed, make, ownTitle, ROUTES, signedIn, takeAway, tile, titled, type Person, type Seed,
} from './support/dashboards';
import { chatInput, conversationPath, lane, noActiveRun, script, ScriptedModel, sendTurn, type Lane } from './support/lane';

let l: Lane;
let model: ScriptedModel;
let seed: Seed;
let reader: Person;

test.use({ storageState: { cookies: [], origins: [] }, timezoneId: 'UTC', locale: 'en-US' });
test.beforeAll(async () => {
  l = lane();
  seed = lanesSeed();
  reader = lanesMember();
  model = await ScriptedModel.open(l);
  await model.reset();
});
const title = ownTitle('My tickets at a glance');
const changedTitle = ownTitle('My tickets, changed in a chat');
const asideTitle = ownTitle('My tickets, beside the other');
let api: APIRequestContext | undefined;
let agentKey: string | undefined;
let chatId: string | null = null;
test.afterAll(async () => {
  await model.close();
  // Only what this journey made, also after it failed.
  for (const made of [title, changedTitle, asideTitle]) if (api) await takeAway(api, made);
  if (chatId) expect((await api!.delete(`/api/v1/conversations/${chatId}`)).ok()).toBe(true);
  if (agentKey) expect((await api!.delete(`/api/v1/agents/${agentKey}`)).ok()).toBe(true);
  await api?.dispose();
});

test('asked for in the chat, counted for the asker, saved once and opened; a reader of the chat sees no card', async ({ page, browser }) => {
  test.setTimeout(300_000);
  const { queries, tiles, ...rest } = seed.definition;
  const definition = { ...rest, title, queries: { all: queries.all, mine: queries.mine }, tiles: tiles.slice(0, 2) };
  const answer = 'Here is your dashboard.';
  const { all, mine } = seed.expected.admin;

  const asked = answersOf(page);
  const own = (api = await signedIn(page, ADMIN));
  // An agent that reads company knowledge: any other is offered no dashboards.
  const made = await own.post('/api/v1/agents/create', {
    data: { name: `Dashboards ${Date.now()}`, description: 'Counts tickets.', systemPrompt: 'You count tickets.', knowledge: [{ connectorId: seed.shared }] },
  });
  expect(made.ok(), `the agent: ${made.status()} ${await made.text()}`).toBe(true);
  const { agent } = (await made.json()) as { agent: { _key?: string; agentKey?: string } };
  const key = (agentKey = (agent._key ?? agent.agentKey)!);
  const conversationId = await sendTurn(page, key, script(
    'Show my tickets as a dashboard', `tool dashboards__propose ${JSON.stringify({ definition })}`, `say ${answer}`));
  const card = tile(page, title);
  const counted = async () => {
    await expect(tile(page, 'All tickets').getByTestId('tile-figure')).toHaveText(String(all), COUNTED);
    await expect(tile(page, 'My overdue tickets').getByTestId('tile-figure')).toHaveText(String(mine), COUNTED);
  };
  await expect(card).toBeVisible({ timeout: 90_000 });
  await counted();
  await expect(page.getByText(answer, { exact: true })).toBeVisible({ timeout: 90_000 });
  await noActiveRun(own, key, conversationId);
  const numbers = (await asked.all()).filter((a) => a.url.endsWith(`${ROUTES}/preview`)).flatMap((a) => (JSON.parse(a.body) as { tiles: { value?: number }[] }).tiles.map((t) => t.value));
  expect(numbers, 'the numbers come from the person’s own request').toEqual(expect.arrayContaining([all, mine]));
  expect(await titled(own, title), 'nothing is kept before it is saved').toEqual([]);
  await card.getByRole('button', { name: 'Save dashboard' }).click();
  await expect(card.getByText('Saved. Only you can see it.')).toBeVisible();
  const [first, ...more] = await titled(own, title);
  expect([first?.title, more.length]).toEqual([title, 0]);

  // The stored answer holds the same card, and it counts again. Pressed there, on a page that knows nothing of the first time, it
  // is the same dashboard, and the server says that it was there.
  await page.reload();
  await expect(card).toHaveCount(1, { timeout: 60_000 });
  await counted();
  await card.getByRole('button', { name: 'Save dashboard' }).click();
  await expect(card.getByText('You saved this before.')).toBeVisible();
  expect((await titled(own, title)).map((d) => d.id)).toEqual([first!.id]);
  await card.getByRole('link', { name: 'Open dashboard' }).click();
  await expect(page).toHaveURL(`/dashboards/?dashboardId=${first!.id}`);
  await expect(page.getByRole('heading', { name: title })).toBeVisible(COUNTED);
  await counted();

  const shared = await own.post(`${conversationPath(key, conversationId)}/share`, { data: { userIds: [reader.id], accessLevel: 'read' } });
  expect(shared.ok(), `sharing: ${shared.status()} ${await shared.text()}`).toBe(true);
  const theirs = await (await browser.newContext({ storageState: { cookies: [], origins: [] } })).newPage();
  const theirApi = await signedIn(theirs, reader);
  const theirAnswers = answersOf(theirs);
  await theirs.goto(`/chat/?agentId=${key}&conversationId=${conversationId}`);
  await expect(theirs.getByTestId('answer-hidden')).toBeVisible({ timeout: 60_000 });
  await expect(tile(theirs, title)).toHaveCount(0);
  await expect(theirs.getByTestId('tile-figure')).toHaveCount(0);
  expect((await theirAnswers.all()).filter((a) => a.url.includes(ROUTES)).map((a) => a.url), 'no numbers are asked for them').not.toContainEqual(expect.stringContaining('/preview'));
  // What the server gives them of the chat, read with their own session: the page showing no card would not say that it was not sent.
  // The question quotes the script, and with it the definition; so the answer alone is looked at.
  const read = await theirApi.get(conversationPath(key, conversationId));
  expect(read.status()).toBe(200);
  const { conversation } = (await read.json()) as { conversation: { messages: { messageType: string }[] } };
  const given = conversation.messages.filter((m) => m.messageType !== 'user_query');
  expect(given.length, 'the answer is there, as one that is hidden').toBeGreaterThan(0);
  const words = JSON.stringify(given);
  expect(words).toContain('answerHidden');
  for (const word of ['dashboard', 'dpr_', title, answer]) expect(words).not.toContain(word);
  await theirApi.dispose();
  await theirs.context().close();
});

test('a saved one is changed in a chat: over the version it was made from, and never over a later one', async ({ page }) => {
  test.setTimeout(300_000);
  const { queries, tiles, ...rest } = seed.definition;
  const { all, mine } = seed.expected.admin;
  const own = (api = await signedIn(page, ADMIN));
  const id = await make(own, { ...rest, title: changedTitle, queries: { all: queries.all, mine: queries.mine }, tiles: tiles.slice(0, 2) });
  const stored = async () => {
    const read = await own.get(`${ROUTES}/${id}`, { params: { timezone: 'UTC' } });
    expect(read.status(), await read.text()).toBe(200);
    return (await read.json()) as { version: number; shareRevision: number; definition: Seed['definition'] };
  };
  const first = await stored();
  const [everything, ...others] = first.definition.tiles;

  await page.goto(`/dashboards/?dashboardId=${id}`);
  await expect(tile(page, 'All tickets').getByTestId('tile-figure')).toHaveText(String(all), COUNTED);
  await page.getByRole('button', { name: 'Options for this dashboard' }).click();
  await page.getByRole('menuitem', { name: 'Edit in chat' }).click();
  await expect(page.getByRole('group', { name: `This chat changes the dashboard "${changedTitle}"` })).toBeVisible(COUNTED);

  const ask = async (words: string, definition: unknown) => {
    await chatInput(page).fill(script(words, `tool dashboards__propose ${JSON.stringify({ definition })}`, 'say It is on the card.'));
    await chatInput(page).press('Enter');
  };
  // A new tile has no id; the one that stays keeps its own.
  const next = { ...first.definition, tiles: [{ ...everything, title: 'Every ticket' }, ...others, { ...everything, id: undefined, title: 'All of them again' }] };
  await ask('Call the first one every ticket, and show it once more', next);
  await expect(page).toHaveURL(/conversationId=/, { timeout: 60_000 });
  chatId = new URL(page.url()).searchParams.get('conversationId');
  const card = tile(page, changedTitle).first();
  await expect(card.getByRole('listitem')).toHaveText(['"All tickets" is renamed "Every ticket"', 'New tile: "All of them again"'], { timeout: 90_000 });
  await expect(tile(page, 'Every ticket').getByTestId('tile-figure')).toHaveText(String(all), COUNTED);
  await expect(tile(page, 'My overdue tickets').getByTestId('tile-figure')).toHaveText(String(mine), COUNTED);
  expect((await stored()).version, 'nothing is saved before it is asked for').toBe(first.version);
  await card.getByRole('button', { name: 'Save changes' }).click(COUNTED);
  await expect(card.getByText('These changes are in your dashboard.')).toBeVisible();
  const second = await stored();
  expect([second.version, second.definition.tiles.map((one) => one.title)]).toEqual([first.version + 1, ['Every ticket', 'My overdue tickets', 'All of them again']]);
  expect((await titled(own, changedTitle)).map((one) => one.id), 'the same dashboard, not another').toEqual([id]);

  // Named by the page, but not read into the turn, as where it has no room: the server names no dashboard then. Such a suggestion
  // is one of its own, and never saved over the one the chat is about.
  let sent: unknown;
  await page.route('**/messages/stream**', async (route) => {
    const { dashboardId, ...body } = route.request().postDataJSON() as Record<string, unknown>;
    sent = dashboardId;
    await route.continue({ postData: body });
  }, { times: 1 });
  await ask('Something beside it', { ...second.definition, title: asideTitle, queries: { all: second.definition.queries.all }, tiles: [{ ...second.definition.tiles[0], id: undefined }] });
  const aside = tile(page, asideTitle);
  await aside.getByRole('button', { name: 'Save dashboard' }).click({ timeout: 90_000 });
  await expect(aside.getByText('Saved. Only you can see it.')).toBeVisible();
  expect(sent, 'the chat was about the dashboard').toBe(id);
  const beside = await titled(own, asideTitle);
  expect(beside).toHaveLength(1);
  expect(beside[0]!.id).not.toBe(id);
  const untouched = await stored();
  expect([untouched.version, untouched.definition]).toEqual([second.version, second.definition]);

  // The next turn is about it as it is by now. Saved somewhere else before the card is used, it is not saved over.
  await ask('Only the first one', { ...second.definition, queries: { all: second.definition.queries.all }, tiles: second.definition.tiles.slice(0, 1) });
  const later = tile(page, changedTitle).last();
  await expect(later.getByRole('listitem')).toHaveText(['"My overdue tickets" is removed', '"All of them again" is removed'], { timeout: 90_000 });
  const elsewhere = await own.put(`${ROUTES}/${id}`, {
    data: { version: second.version, shareRevision: second.shareRevision, definition: { ...second.definition, tiles: second.definition.tiles.slice(0, 2) } },
  });
  expect(elsewhere.ok(), await elsewhere.text()).toBe(true);
  await chatInput(page).fill('And only those of this week');
  await later.getByRole('button', { name: 'Save changes' }).click(COUNTED);
  await expect(later.getByText('This dashboard was saved again after this was suggested. Ask for the change once more.')).toBeVisible();
  await expect(later.getByRole('button', { name: 'Save changes' })).toHaveCount(0);
  await expect(chatInput(page), 'what was typed stays').toHaveValue('And only those of this week');
  await expect(later.getByTestId('tile-figure'), 'and what was suggested').toHaveText(String(all));
  const third = await stored();
  expect([third.version, third.definition.tiles.map((one) => one.title)]).toEqual([second.version + 1, ['Every ticket', 'My overdue tickets']]);

  // Asked again in a chat that was opened anew, where nothing is above the box, the answer is about the same dashboard.
  await page.reload();
  await expect(tile(page, changedTitle)).toHaveCount(2, { timeout: 60_000 });
  await page.getByTestId('answer-more').last().click();
  await page.getByRole('menuitem', { name: 'Regenerate' }).click();
  await expect(later.getByRole('listitem')).toHaveText(['"My overdue tickets" is removed'], { timeout: 90_000 });
  await later.getByRole('button', { name: 'Save changes' }).click(COUNTED);
  await expect(later.getByText('These changes are in your dashboard.')).toBeVisible();
  const last = await stored();
  expect([last.version, last.definition.tiles.map((one) => one.title)]).toEqual([third.version + 1, ['Every ticket']]);

  // Each save is in its history, and the one before comes back as a new version.
  await later.getByRole('link', { name: 'Open dashboard' }).click();
  await expect(tile(page, 'Every ticket').getByTestId('tile-figure')).toHaveText(String(all), COUNTED);
  await page.getByRole('button', { name: 'Options for this dashboard' }).click();
  await page.getByRole('menuitem', { name: 'Version history' }).click();
  const history = page.getByRole('dialog', { name: 'Version history' });
  await expect(history.getByRole('listitem')).toHaveCount(last.version);
  await history.getByRole('button', { name: `Restore version ${third.version}` }).click();
  await expect(tile(page, 'My overdue tickets').getByTestId('tile-figure')).toHaveText(String(mine), COUNTED);
  const back = await stored();
  expect([back.version, back.definition]).toEqual([last.version + 1, third.definition]);
});
