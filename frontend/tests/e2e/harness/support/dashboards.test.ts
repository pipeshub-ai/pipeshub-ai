/** The sign-in of the journeys of dashboards, with a page and a clock of its own: it lasts as long as `loginViaUI` tries again. */
import type { Page } from '@playwright/test';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { signedIn } from './dashboards';

const playwright = vi.hoisted(() => ({
  info: { timeout: 90_000, setTimeout: vi.fn() },
  newContext: vi.fn(async (options: unknown) => options),
}));
vi.mock('@playwright/test', () => ({ expect: () => undefined, request: { newContext: playwright.newContext } }));
vi.mock('../../fixtures/base.fixture', () => ({ test: { info: () => playwright.info } }));
vi.mock('../../fixtures/api-context.fixture', () => ({ apiBaseURL: () => 'http://api.test' }));

const WHO = { email: 'priya@example.com', password: 'not-a-real-one' };
const within = <T>(wait: Promise<T>, timeout: number, what: string): Promise<T> =>
  Promise.race([wait, new Promise<never>((_, refuse) => { setTimeout(() => refuse(new Error(`${what} timed out after ${timeout}`)), timeout); })]);

/** A page whose sign-in is answered with each of `statuses` in turn, the last one from then on. */
function signInPage(...statuses: number[]): Page {
  const answers: ((response: unknown) => void)[] = [];
  let signed!: (request: unknown) => void;
  const request = new Promise((resolve) => { signed = resolve; });
  return {
    addLocatorHandler: async () => undefined,
    goto: async () => undefined,
    waitForSelector: async () => undefined,
    fill: async () => undefined,
    locator: () => ({ isVisible: async () => true }),
    getByRole: () => ({}),
    waitForURL: async () => undefined,
    waitForTimeout: (ms: number) => new Promise((done) => { setTimeout(done, ms); }),
    waitForRequest: (_: unknown, { timeout }: { timeout: number }) => within(request, timeout, 'the token'),
    waitForResponse: () => new Promise((resolve) => { answers.push(resolve); }),
    click: async () => {
      const status = statuses.length > 1 ? statuses.shift()! : statuses[0];
      if (status === 200) signed({ headers: () => ({ authorization: 'Bearer of-the-page' }) });
      answers.shift()!({ status: () => status });
    },
  } as unknown as Page;
}

const unhandled = vi.fn();
beforeEach(() => {
  vi.useFakeTimers();
  process.on('unhandledRejection', unhandled);
});
afterEach(() => {
  vi.useRealTimers();
  process.off('unhandledRejection', unhandled);
  vi.clearAllMocks();
});

/** What came of it, and after how long, once nothing is left to happen. */
async function outcome(page: Page) {
  const began = Date.now();
  const ended = signedIn(page, WHO).then(
    (api) => ({ api, error: null, after: Date.now() - began }),
    (error: Error) => ({ api: null, error: error.message, after: Date.now() - began }),
  );
  await vi.advanceTimersByTimeAsync(10 * 60_000);
  vi.useRealTimers();
  await new Promise((done) => { setTimeout(done, 0); });
  return ended;
}

it('has the session of a person whose sign-in was refused four times for its rate', async () => {
  const { api, after } = await outcome(signInPage(429, 429, 429, 429, 200));
  expect(after).toBe(80_000);
  expect(api).toEqual({ baseURL: 'http://api.test', extraHTTPHeaders: { Authorization: 'Bearer of-the-page' } });
  expect(unhandled).not.toHaveBeenCalled();
});

it('has it also after the last try that the sign-in makes, and the test has that much more time', async () => {
  const { api, after } = await outcome(signInPage(...Array<number>(7).fill(429), 200));
  expect(api).not.toBeNull();
  expect(playwright.info.setTimeout).toHaveBeenCalledTimes(1);
  expect(playwright.info.setTimeout.mock.calls[0]![0] - playwright.info.timeout).toBeGreaterThan(after);
});

it('ends with the sign-in’s own words when it is refused for good, and nothing fails behind it', async () => {
  const { error } = await outcome(signInPage(429));
  expect(error).toBe('sign-in still refused by the rate limit after two minutes');
  expect(unhandled).not.toHaveBeenCalled();
});
