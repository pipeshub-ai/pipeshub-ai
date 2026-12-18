/**
 * The signed-in chat with every API served by the spec (page.route), for the composer filter journeys: a fake
 * token, one model, an agent with knowledge, the people lookup and the chat streams. Each stream body is kept,
 * so a spec checks what the composer sent. No stack and no model are needed; the server's filtering itself is
 * covered by the backend suites, so citations here only echo what the request asked for.
 */
import { expect, type Page, type Route } from '@playwright/test';
import { buildAguiConversation, buildAguiSseBody } from '../../chat/agui-sse-builder';

export const USER_ID = 'aaaaaaaaaaaaaaaaaaaaaaaa';
export const ORG_ID = 'bbbbbbbbbbbbbbbbbbbbbbbb';
export const AGENT_ID = 'agent-af-composer';
export const CONV_ID = 'conv-af-composer';
export const PRIYA = { id: 'u-priya', name: 'Priya Shah', isCurrentUser: true };
export const ARJUN = { id: 'p-arjun', name: 'Arjun Rao', isCurrentUser: false };
const MODEL = { modelKey: 'm1', modelName: 'Model One', modelFriendlyName: 'Model One', chatMode: 'quick' };

const json = (route: Route, body: unknown, status = 200) =>
  route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });

function fakeToken(): string {
  const part = (value: unknown) => Buffer.from(JSON.stringify(value)).toString('base64url');
  return `${part({ alg: 'none', typ: 'JWT' })}.${part({ userId: USER_ID, orgId: ORG_ID, email: 'priya@example.com', exp: 4_102_444_800 })}.sig`;
}

export interface ComposerWorld {
  /** Each chat stream body, in order. */
  sent: Array<Record<string, unknown>>;
  /** Each people lookup's query parameters, in order. */
  lookups: Array<Record<string, string>>;
  /** Answer the next stream with this status instead of an answer (TS-FAIL-04). */
  failNextStream: (status: number) => void;
}

/**
 * `savedMessages` is what GET /conversations/:id returns, for the reload and replay checks.
 * The agent's knowledge is one connector, so its composer offers the filters.
 */
export async function serveComposerWorld(
  page: Page,
  opts: { savedMessages?: Array<Record<string, unknown>> } = {},
): Promise<ComposerWorld> {
  const world: ComposerWorld = { sent: [], lookups: [], failNextStream: () => undefined };
  let failWith: number | null = null;
  world.failNextStream = (status) => {
    failWith = status;
  };
  const token = fakeToken();
  await page.addInitScript(([access, org]) => {
    window.localStorage.setItem('jwt_access_token', access);
    window.localStorage.setItem('jwt_refresh_token', access);
    // A build that keeps one session per organisation reads its tokens from here.
    window.localStorage.setItem('pipeshub_org_tokens', JSON.stringify({ [org]: { accessToken: access, refreshToken: access } }));
    window.sessionStorage.setItem('pipeshub_current_org_id', org);
  }, [token, ORG_ID]);

  // Registered first, so every route below takes precedence.
  await page.route('**/api/**', (route) => json(route, {}));
  await page.route('**/socket.io/**', (route) => route.abort());
  await page.route('**/api/v1/configurationManager/platform/feature-flags/effective', (route) =>
    json(route, { featureFlags: {}, agentHarness: { useHarness: false, harnessMajor: 2, reason: 'disabled', resumeInFlightRuns: false, harnessOn: false } }),
  );
  await page.route('**/api/v1/users/by-ids', (route) => json(route, []));
  // The caller's permissions (a build that reads them to decide what an agent page shows).
  await page.route('**/api/v1/userGroups/users/*/permissions', (route) => json(route, { userId: USER_ID, permissions: {} }));
  // No licence notice: the catch-all's `{}` is not a notice, and the page's banner reads `connectors` from it.
  await page.route('**/api/v1/license/notice', (route) => json(route, { error: { message: 'Not found' } }, 404));
  await page.route(`**/api/v1/users/${USER_ID}`, (route) =>
    json(route, { _id: USER_ID, userId: USER_ID, orgId: ORG_ID, fullName: 'Priya Shah', firstName: 'Priya', lastName: 'Shah', email: 'priya@example.com', hasLoggedIn: true, role: 'admin' }),
  );
  await page.route('**/api/v1/configurationManager/ai-models/available/llm', (route) =>
    json(route, {
      status: 'success',
      models: [{ ...MODEL, modelType: 'chat', provider: 'openAI', isMultimodal: false, isReasoning: false, isDefault: true }],
      message: 'Success',
    }),
  );
  await page.route('**/api/v1/agent-harness/inbox/count', (route) =>
    json(route, { unread: 0, waiting: 0, badge: 0, paused: false, pausedUntil: null }),
  );

  const saved = opts.savedMessages ?? [];
  // As the server does, the stored question keeps the appliedFilters it was sent with.
  const lastApplied = () => (world.sent.at(-1)?.appliedFilters as Record<string, unknown> | undefined) ?? undefined;
  const withStoredFilters = (c: { messages: Record<string, unknown>[] }) => {
    const applied = lastApplied();
    if (!applied) return c;
    return { ...c, messages: c.messages.map((m) => (m.messageType === 'user_query' ? { ...m, appliedFilters: applied } : m)) };
  };
  const conversation = () => ({
    ...withStoredFilters(buildAguiConversation({
      conversationId: CONV_ID,
      userMessageId: 'msg-user-af',
      botMessageId: 'msg-bot-af',
      question: 'pricing',
      answer: 'Pricing is set per seat.',
      modelInfo: MODEL,
    })),
    ...(saved.length ? { messages: saved } : {}),
    id: CONV_ID,
    _id: CONV_ID,
    access: { isOwner: true, accessLevel: 'OWNER' },
  });
  const list = { conversations: [], source: 'owned', pagination: { page: 1, limit: 20, totalCount: 0, totalPages: 0, hasNextPage: false, hasPrevPage: false } };
  await page.route('**/api/v1/conversations*', (route) =>
    route.request().method() === 'GET' ? json(route, list) : route.fallback(),
  );
  await page.route(
    (url) => /^\/api\/v1\/(agents\/[^/]+\/)?conversations\/conv-af-composer\/?$/.test(url.pathname),
    (route) => (route.request().method() === 'GET' ? json(route, { conversation: conversation(), filters: {}, meta: {} }) : route.fallback()),
  );

  await page.route(`**/api/v1/agents/${AGENT_ID}`, (route) =>
    route.request().method() === 'GET'
      ? json(route, {
          status: 'success',
          agent: {
            id: AGENT_ID,
            _id: AGENT_ID,
            _key: AGENT_ID,
            name: 'Pricing agent',
            description: '',
            systemPrompt: '',
            instructions: '',
            startMessage: '',
            isActive: true,
            isDeleted: false,
            tags: [],
            models: [{ ...MODEL, provider: 'openAI', isReasoning: false, isMultimodal: false, isDefault: true, modelType: 'chat' }],
            toolsets: [],
            knowledge: [{ connectorId: 'conn-jira', type: 'jira', name: 'Jira' }],
            shareWithOrg: false,
            access_type: 'owned',
            user_role: 'owner',
            can_edit: true,
            can_delete: true,
            can_share: true,
            can_view: true,
            createdBy: USER_ID,
            updatedBy: USER_ID,
            createdAtTimestamp: Date.now(),
            updatedAtTimestamp: Date.now(),
          },
        })
      : route.fallback(),
  );
  await page.route(`**/api/v1/agents/${AGENT_ID}/conversations?*`, (route) =>
    route.request().method() === 'GET' ? json(route, list) : route.fallback(),
  );

  // The people lookup: an empty query answers the caller only; a prefix answers whoever matches it.
  await page.route('**/api/v1/search/people*', (route) => {
    const params = Object.fromEntries(new URL(route.request().url()).searchParams.entries());
    world.lookups.push(params);
    const q = (params.q ?? '').toLowerCase();
    const people = q === '' ? [PRIYA] : [PRIYA, ARJUN].filter((p) => p.name.toLowerCase().split(' ').some((w) => w.startsWith(q)));
    return json(route, people);
  });

  const stream = (route: Route) => {
    if (route.request().method() !== 'POST') return route.fallback();
    const body = route.request().postDataJSON() as Record<string, unknown>;
    world.sent.push(body);
    if (failWith !== null) {
      const status = failWith;
      failWith = null;
      return json(route, { error: { message: 'The search service is unavailable.' } }, status);
    }
    return route.fulfill({
      status: 200,
      headers: { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache' },
      body: buildAguiSseBody({
        conversationId: CONV_ID,
        userMessageId: `msg-user-${world.sent.length}`,
        botMessageId: `msg-bot-${world.sent.length}`,
        question: String(body.query ?? ''),
        answer: `Answer ${world.sent.length}.`,
        modelInfo: MODEL,
        appliedFilters: body.appliedFilters as Record<string, unknown> | undefined,
      }),
    });
  };
  await page.route('**/api/v1/conversations/stream*', stream);
  await page.route('**/api/v1/conversations/*/messages/stream*', stream);
  await page.route(`**/api/v1/agents/${AGENT_ID}/conversations/stream*`, stream);
  await page.route(`**/api/v1/agents/${AGENT_ID}/conversations/*/messages/stream*`, stream);
  return world;
}

export async function ask(page: Page, text: string): Promise<void> {
  const box = page.locator('textarea').last();
  await box.click();
  await box.fill(text);
  await box.press('Enter');
}

/** Closes the filters (popover or phone sheet) with Escape, however many layers are open. */
export async function closeFilters(page: Page): Promise<void> {
  const panel = page.getByTestId('composer-filters-panel');
  await expect(async () => {
    if (await panel.isVisible()) await page.keyboard.press('Escape');
    await expect(panel).toBeHidden({ timeout: 500 });
  }).toPass({ timeout: 5000 });
}

/**
 * Opens the Author row, types `q` in its search field, ticks `name`, and steps back to the filters home. The back
 * arrow is used, not Escape: the popover steps back on Escape, but the phone sheet closes.
 */
export async function pickAuthor(page: Page, q: string, name: string): Promise<void> {
  const panel = page.getByTestId('composer-filters-panel');
  await panel.getByRole('button', { name: /^Author: / }).click();
  await panel.getByRole('combobox', { name: 'Search people' }).fill(q);
  await panel.getByRole('option', { name: new RegExp(name) }).click();
  await panel.getByRole('button', { name: 'Back to filters' }).click();
  await expect(panel.getByTestId('composer-filter-kinds')).toBeVisible();
}
