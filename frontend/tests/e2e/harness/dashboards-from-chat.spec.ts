/**
 * A dashboard asked for in the chat, on the real stack with the scripted model: the answer brings a card with the asker's own
 * numbers, Save keeps it once however often it is pressed, and its page opens. Somebody the chat is shared with is given no
 * card, and nothing of what was suggested or counted.
 */
import type { APIRequestContext } from '@playwright/test';
import { expect, test } from '../fixtures/base.fixture';
import {
  ADMIN, answersOf, COUNTED, lanesMember, lanesSeed, ownTitle, ROUTES, signedIn, takeAway, tile, titled, type Person, type Seed,
} from './support/dashboards';
import { conversationPath, lane, noActiveRun, script, ScriptedModel, sendTurn, type Lane } from './support/lane';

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
let api: APIRequestContext | undefined;
let agentKey: string | undefined;
test.afterAll(async () => {
  await model.close();
  // Only what this journey made, also after it failed.
  if (api) await takeAway(api, title);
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
  const numbers = asked.filter((a) => a.url.endsWith(`${ROUTES}/preview`)).flatMap((a) => (JSON.parse(a.body) as { tiles: { value?: number }[] }).tiles.map((t) => t.value));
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
  expect(theirAnswers.filter((a) => a.url.includes(ROUTES)).map((a) => a.url), 'no numbers are asked for them').not.toContainEqual(expect.stringContaining('/preview'));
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
