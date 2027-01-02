/**
 * The signed-in chat shell with every API it calls on load served by the spec (page.route): a fake token, the
 * caller, one model, harness off, an empty conversation list and an empty inbox. A catch-all answers `{}` for the
 * rest. Specs register their own routes after this, so theirs take precedence.
 */
import type { Page, Route } from '@playwright/test';

export const ME = { userId: 'u-mei', orgId: 'org-a' };
export const MODEL = { modelKey: 'm1', modelName: 'Model One', modelFriendlyName: 'Model One', chatMode: 'quick' };

export const json = (route: Route, body: unknown, status = 200) =>
  route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });

function fakeJwt(): string {
  const enc = (o: object) => Buffer.from(JSON.stringify(o)).toString('base64url');
  return `${enc({ alg: 'none', typ: 'JWT' })}.${enc({ ...ME, email: 'mei@example.test', exp: Math.floor(Date.now() / 1000) + 3600 })}.sig`;
}

export async function serveChatShell(page: Page, theme: 'light' | 'dark', seen?: string[]): Promise<void> {
  await page.addInitScript(
    ([t, mark]) => {
      window.localStorage.setItem('pipeshub_signed_in', mark);
      window.localStorage.setItem('pipeshub-theme-preference', t);
    },
    [theme, `${ME.userId}:${ME.orgId}`],
  );
  await page.route('**/api/**', (route) => {
    seen?.push(`${route.request().method()} ${new URL(route.request().url()).pathname}`);
    return json(route, {});
  });
  await page.route('**/socket.io/**', (route) => route.abort());
  await page.route('**/api/v1/userAccount/refresh/token', (route) => json(route, { accessToken: fakeJwt() }));
  await page.route(/\/api\/v1\/users\/[^/?]+(\?|$)/, (route) =>
    json(route, { _id: ME.userId, userId: ME.userId, orgId: ME.orgId, fullName: 'Mei Lin', firstName: 'Mei', lastName: 'Lin', email: 'mei@example.test', hasLoggedIn: true, role: 'admin' }),
  );
  await page.route('**/api/v1/users/by-ids', (route) => json(route, []));
  // No licence notice: the catch-all's `{}` is not a notice, and the page's banner reads `connectors` from it.
  await page.route('**/api/v1/license/notice', (route) => json(route, { error: { message: 'Not found' } }, 404));
  await page.route('**/api/v1/configurationManager/platform/feature-flags/effective', (route) =>
    json(route, { featureFlags: {}, agentHarness: { useHarness: false, harnessMajor: 2, reason: 'disabled', resumeInFlightRuns: false, harnessOn: false } }),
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
  const list = { conversations: [], source: 'owned', pagination: { page: 1, limit: 20, totalCount: 0, totalPages: 0, hasNextPage: false, hasPrevPage: false } };
  await page.route('**/api/v1/conversations*', (route) => (route.request().method() === 'GET' ? json(route, list) : route.fallback()));
}

/** The composer's text box: the last textarea on the page (the phone layout keeps a hidden one above). */
export const composer = (page: Page) => page.locator('textarea').last();
