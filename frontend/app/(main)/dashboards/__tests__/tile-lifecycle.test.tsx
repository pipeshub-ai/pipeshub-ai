import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, screen } from '@testing-library/react';
import { clearSessionCache, onSessionEnd } from '@/lib/api/session-cache';
import { useServicesHealthStore, type AppServices } from '@/lib/store/services-health-store';
import { useToastStore } from '@/lib/store/toast-store';
import type { ResultsRequest, TileResult } from '../types';
import { SECRET, answer, dashboard, deferred, failure, result, tile } from './fixtures';
import { go } from './navigation';
import { renderPage, switchOn } from './setup-page';

vi.mock('next/navigation', async () => (await import('./navigation')).navigation);
vi.mock('@/app/components/pins/api', async () => (await import('./pins')).pinsModule);

const api = vi.hoisted(() => ({ capabilities: vi.fn(), list: vi.fn(), open: vi.fn(), results: vi.fn(), remove: vi.fn() }));
vi.mock('../api', () => ({ DashboardsApi: api }));

const MINUTE = 60_000;
const TILES = [
  tile({ id: 't1', title: SECRET.tileTitle }),
  tile({ id: 't2', type: 'table', width: 'full', title: 'The rows', columns: ['title'], rows: 25 }),
];
const ROW = { id: 'r1', title: SECRET.rowTitle, url: '/record/r1', app: 'Jira', cells: {} };
const RESULTS: Record<string, Partial<TileResult>> = { t1: { value: 4321, total: 4321 }, t2: { type: 'table', value: 1, total: 1, rows: [ROW] } };

const settle = () => act(async () => { await vi.advanceTimersByTimeAsync(0); });
const pass = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
const press = (name: string) => act(async () => { fireEvent.click(screen.getByRole('button', { name })); await vi.advanceTimersByTimeAsync(0); });
const everything = () => document.documentElement.outerHTML;

/** Every word a person is not to see once the dashboard is closed to them. */
function expectNothingLeft() {
  for (const word of [...Object.values(SECRET), '4,321', '4321', 'The rows']) expect(everything()).not.toContain(word);
}

function answering(over: (request: ResultsRequest) => Record<string, Partial<TileResult>> = () => RESULTS) {
  api.results.mockImplementation(async (_id: string, request: ResultsRequest) => {
    const now = over(request);
    return answer(request.tiles.map((id) => result(id, now[id])), { sources: [{ name: 'Jira', lastSyncedAt: Date.now() - 40 * MINUTE }] });
  });
}

const consoles = ['log', 'info', 'warn', 'error', 'debug'] as const;

beforeEach(() => {
  vi.useFakeTimers({ now: 1_781_501_400_000 });
  consoles.forEach((level) => vi.spyOn(console, level).mockImplementation(() => {}));
  switchOn();
  go('dashboardId=d-1');
  api.capabilities.mockResolvedValue({ available: true, reasons: [] });
  api.open.mockResolvedValue(dashboard(TILES));
  answering();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  Object.values(api).forEach((mock) => mock.mockReset());
  useToastStore.setState({ toasts: [] });
});

async function open() {
  renderPage();
  await settle();
  await settle();
  expect(screen.getByRole('heading', { name: SECRET.dashboardTitle })).toBeTruthy();
  expect(screen.getByText('4,321')).toBeTruthy();
  expect(screen.getByRole('link', { name: SECRET.rowTitle })).toBeTruthy();
}

describe('what stays and what goes', () => {
  it('opens with one question for the dashboard and one for its tiles, naming the version and the viewer’s zone', async () => {
    await open();
    const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    expect(api.open.mock.calls.map(([id, zone]) => [id, zone])).toEqual([['d-1', timezone]]);
    expect(api.results.mock.calls.map(([id, request]) => [id, request])).toEqual([['d-1', { version: 3, timezone, tiles: ['t1', 't2'] }]]);
    expect(screen.getByText('Showing what you can open')).toBeTruthy();
    expect(screen.getByText('Checked now')).toBeTruthy();
    expect(screen.getByText('Jira synced 40 minutes ago')).toBeTruthy();
  });

  it.each([401, 403, 404])('clears everything at once when a refresh is answered %i', async (status) => {
    await open();
    api.results.mockRejectedValue(failure(status));
    await press('Refresh');
    expect(screen.getByText("You can't open this any more.")).toBeTruthy();
    expectNothingLeft();
    const asked = api.results.mock.calls.length;
    await pass(60 * MINUTE);
    expect(api.results).toHaveBeenCalledTimes(asked);
  });

  it('clears everything when one of several requests is refused, whatever the others say', async () => {
    api.open.mockResolvedValue(dashboard([...TILES, tile({ id: 't3', query: 'keyed' })], { requests: [['t1', 't2'], ['t3']] }));
    await open();
    const slow = deferred<ReturnType<typeof answer>>();
    api.results.mockImplementation((_id: string, request: ResultsRequest) => (request.tiles[0] === 't3' ? Promise.reject(failure(403)) : slow.promise));
    await press('Refresh');
    expectNothingLeft();
    await act(async () => { slow.resolve(answer([result('t1', RESULTS.t1), result('t2', RESULTS.t2)])); await vi.advanceTimersByTimeAsync(0); });
    expectNothingLeft();
  });

  it.each([500, 503, undefined])('keeps values for 5 minutes after another failure (%s), marked, and clears them then', async (status) => {
    await open();
    await pass(MINUTE);
    api.results.mockRejectedValue(failure(status));
    await press('Refresh');
    expect(screen.getByText('4,321')).toBeTruthy();
    expect(screen.getAllByText(/^Could not refresh\. Values from /)).toHaveLength(2);
    await pass(5 * MINUTE - 1);
    expect(screen.getByText('4,321')).toBeTruthy();
    await pass(1);
    expect(screen.queryByText('4,321')).toBeNull();
    expect(everything()).not.toContain(SECRET.rowTitle);
    expect(screen.getAllByText('This could not be read. Try again.')).toHaveLength(2);
  });

  it('counts the 5 minutes from the first failure, and a good answer ends them', async () => {
    await open();
    api.results.mockRejectedValue(failure(500));
    await press('Refresh');
    await pass(3 * MINUTE);
    await press('Refresh');
    await pass(2 * MINUTE);
    expect(screen.queryByText('4,321')).toBeNull();
    answering();
    await press('Refresh');
    await pass(6 * MINUTE);
    expect(screen.getByText('4,321')).toBeTruthy();
    expect(screen.queryByText(/Could not refresh/)).toBeNull();
  });

  it('a tile that shows nothing any more loses its value at once', async () => {
    await open();
    answering(() => ({ ...RESULTS, t1: { status: 'partial', reason: 'nothing_visible', value: null, total: undefined } }));
    await press('Refresh');
    expect(screen.queryByText('4,321')).toBeNull();
    expect(screen.getByText('Nothing here that you can open.')).toBeTruthy();
  });

  it('opens the dashboard again when somebody saved another version', async () => {
    await open();
    api.results.mockRejectedValueOnce(failure(409));
    api.open.mockResolvedValue({ ...dashboard(TILES), version: 4 });
    await press('Refresh');
    await settle();
    expect(api.results.mock.calls.at(-1)![1]).toMatchObject({ version: 4 });
    expect(screen.getByText('4,321')).toBeTruthy();
  });

  it('says so when the version somebody saved meanwhile needs a newer release', async () => {
    await open();
    api.results.mockRejectedValueOnce(failure(409, { reasonCode: 'newer_version' }));
    api.open.mockResolvedValue({ ...dashboard(TILES), version: 4, definition: null, description: null });
    await press('Refresh');
    await settle();
    expect(screen.getByText('This dashboard needs a newer version of PipesHub.')).toBeTruthy();
    expectNothingLeft();
  });

  it('does not ask for ever when the server goes on refusing the version it gave', async () => {
    api.results.mockRejectedValue(failure(409));
    renderPage();
    for (let i = 0; i < 5; i += 1) await settle();
    expect(api.open).toHaveBeenCalledTimes(2);
    expect(screen.getByText("Couldn't load this dashboard")).toBeTruthy();
  });

  it.each([403, 404])('a dashboard that may not be opened (%i): no title, no number', async (status) => {
    api.open.mockRejectedValue(failure(status));
    renderPage();
    await settle();
    expect(screen.getByText("You can't open this any more.")).toBeTruthy();
    expect(api.results).not.toHaveBeenCalled();
  });

  it('a dashboard only a newer version can read', async () => {
    api.open.mockResolvedValue(dashboard(TILES, { definition: null }));
    renderPage();
    await settle();
    expect(screen.getByText('This dashboard needs a newer version of PipesHub.')).toBeTruthy();
  });
});

describe('at sign-out', () => {
  // The switch belongs to the session too and takes the whole page away. It stays on here, so that what the page holds
  // has to go by itself.
  let forget: () => void;
  beforeEach(() => {
    forget = onSessionEnd(switchOn);
  });
  afterEach(() => forget());

  it('drops the values, gives up what is on its way, and shows no late answer', async () => {
    await open();
    const late = deferred<ReturnType<typeof answer>>();
    api.results.mockImplementation(() => late.promise);
    await press('Refresh');
    const signal: AbortSignal = api.results.mock.calls.at(-1)![2];
    expect(signal.aborted).toBe(false);
    act(() => clearSessionCache());
    expect(signal.aborted).toBe(true);
    expectNothingLeft();
    await act(async () => { late.resolve(answer([result('t1', RESULTS.t1), result('t2', RESULTS.t2)])); await vi.advanceTimersByTimeAsync(60 * MINUTE); });
    expectNothingLeft();
  });

  it('opens the dashboard anew, as the new person, when the page stays open', async () => {
    await open();
    api.open.mockRejectedValue(failure(404));
    act(() => clearSessionCache({ refetch: true }));
    expectNothingLeft();
    await settle();
    expect(api.open).toHaveBeenCalledTimes(2);
    expect(screen.getByText("You can't open this any more.")).toBeTruthy();
  });

  it('leaves nothing in the browser’s storage or in the address', async () => {
    await open();
    const kept = JSON.stringify([{ ...localStorage }, { ...sessionStorage }, window.location.href, document.title]);
    for (const word of [...Object.values(SECRET), '4321']) expect(kept).not.toContain(word);
  });
});

describe('what others hear', () => {
  it('no title, filter value or result reaches the console or an error report', async () => {
    const reported: string[] = [];
    const report = (event: Event) => reported.push(String((event as ErrorEvent).message ?? (event as PromiseRejectionEvent).reason));
    window.addEventListener('error', report);
    window.addEventListener('unhandledrejection', report);
    await open();
    for (const error of [failure(500, { message: `no part ${SECRET.filterValue}` }), failure(429), failure(400, { message: SECRET.tileTitle }), new Error(SECRET.rowTitle)]) {
      api.results.mockRejectedValue(error);
      await press('Refresh');
      await pass(10_000);
    }
    api.results.mockRejectedValue(failure(403, { message: SECRET.dashboardTitle }));
    await press('Refresh');
    window.removeEventListener('error', report);
    window.removeEventListener('unhandledrejection', report);
    const said = JSON.stringify([
      reported,
      consoles.flatMap((level) => vi.mocked(console[level]).mock.calls.map((args) => args.map((a) => (a instanceof Error ? `${a.message}${a.stack}` : a)))),
      useToastStore.getState().toasts,
    ]);
    for (const word of [...Object.values(SECRET), '4321', '4,321']) expect(said).not.toContain(word);
  });

  it('says once that a refresh the person asked for is done, and nothing for an automatic one', async () => {
    await open();
    const spoken = () => screen.getByRole('status').textContent;
    expect(spoken()).toBe('');
    await pass(6 * MINUTE);
    expect(api.results.mock.calls.length).toBeGreaterThan(1);
    expect(spoken()).toBe('');
    await press('Refresh');
    expect(spoken()).toBe('Refreshed.');
    api.results.mockRejectedValue(failure(500));
    await press('Refresh');
    expect(spoken()).toBe('Refreshed, but some tiles could not be checked.');
  });
});

describe('opened while nothing can be counted', () => {
  const unread = (descriptionReason: 'unavailable' | 'too_many_requests') => dashboard(TILES, { description: null, descriptionReason });
  const words = 'This could not be read. Try again.';

  async function openUnread(reason: 'unavailable' | 'too_many_requests' = 'unavailable') {
    api.open.mockResolvedValue(unread(reason));
    renderPage();
    await settle();
    await settle();
  }

  it.each(['unavailable', 'too_many_requests'] as const)('shows the title and every tile by its name, and says that they cannot be read: %s', async (reason) => {
    await openUnread(reason);
    for (const name of [SECRET.dashboardTitle, SECRET.tileTitle, 'The rows']) expect(screen.getByRole('heading', { name })).toBeTruthy();
    expect(screen.getAllByText(words)).toHaveLength(2);
    expect(screen.queryByText(/^Checked/)).toBeNull();
    expect(api.results).not.toHaveBeenCalled();
    // A dashboard can be deleted all the same; there is no interval to choose while there is nothing to count.
    expect(screen.getByRole('button', { name: 'Options for this dashboard' })).toBeTruthy();
    expect(screen.queryByRole('combobox')).toBeNull();
  });

  it('asks at growing pauses, up to about five minutes', async () => {
    await openUnread('too_many_requests');
    const at: number[] = [];
    for (let i = 0; i < 40 * 60; i += 1) {
      const before = api.open.mock.calls.length;
      await pass(1_000);
      if (api.open.mock.calls.length > before) at.push(i);
    }
    const pauses = at.map((t, i) => t - (at[i - 1] ?? 0));
    expect(pauses[0]).toBeGreaterThanOrEqual(26);
    expect(pauses[0]).toBeLessThanOrEqual(34);
    expect(pauses[2]).toBeGreaterThan(100);
    expect(Math.max(...pauses)).toBeLessThanOrEqual(331);
    expect(pauses.at(-1)).toBeGreaterThan(260);
    // A press does not wait.
    const calls = api.open.mock.calls.length;
    await press('Refresh');
    expect(api.open).toHaveBeenCalledTimes(calls + 1);
  });

  it('asks again when the person presses, and by itself about every half minute, but not behind another window', async () => {
    await openUnread();
    await press('Refresh');
    expect(api.open).toHaveBeenCalledTimes(2);
    expect(screen.getAllByText(words)).toHaveLength(2);
    await pass(68_000);
    expect(api.open).toHaveBeenCalledTimes(3);
    const hidden = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
    await pass(5 * MINUTE);
    expect(api.open).toHaveBeenCalledTimes(3);
    hidden.mockReturnValue('visible');
    api.open.mockResolvedValue(dashboard(TILES));
    await act(async () => { document.dispatchEvent(new Event('visibilitychange')); });
    await settle();
    expect(screen.getByText('4,321')).toBeTruthy();
    expect(screen.queryByText(words)).toBeNull();
    const opened = api.open.mock.calls.length;
    await pass(4 * MINUTE);
    expect(api.open).toHaveBeenCalledTimes(opened);
  });

  it('is asked for once, however often it is pressed', async () => {
    await openUnread();
    const slow = deferred<ReturnType<typeof dashboard>>();
    api.open.mockReturnValue(slow.promise);
    await press('Refresh');
    await press('Refresh');
    expect(api.open).toHaveBeenCalledTimes(2);
    slow.resolve(dashboard(TILES));
    await settle();
    await settle();
    expect(screen.getByText('4,321')).toBeTruthy();
  });

  it.each([401, 403, 404])('clears everything when it is asked for again and answered %i', async (status) => {
    await openUnread();
    api.open.mockRejectedValue(failure(status));
    await press('Refresh');
    expect(screen.getByText("You can't open this any more.")).toBeTruthy();
    expectNothingLeft();
  });

  it('asks nothing more once it is closed', async () => {
    await openUnread();
    cleanup();
    await pass(10 * MINUTE);
    expect(api.open).toHaveBeenCalledTimes(1);
  });
});

describe('while the query service is marked as down', () => {
  const health = (query: 'healthy' | 'unhealthy') => act(async () => {
    useServicesHealthStore.setState({ appServices: { ...(useServicesHealthStore.getState().appServices ?? {}), query } as AppServices });
    await vi.advanceTimersByTimeAsync(0);
  });
  afterEach(() => useServicesHealthStore.setState({ appServices: null }));

  it('an open dashboard keeps its titles and values, and nobody asks at the moment it returns', async () => {
    await open();
    await health('unhealthy');
    expect(screen.getByRole('heading', { name: SECRET.dashboardTitle })).toBeTruthy();
    expect(screen.getByText('4,321')).toBeTruthy();
    const calls = () => [api.capabilities, api.open, api.results].map((mock) => mock.mock.calls.length);
    const before = calls();
    await health('healthy');
    expect(calls()).toEqual(before);
    expect(screen.getByText('4,321')).toBeTruthy();
  });

  it('a dashboard opens with its titles', async () => {
    await health('unhealthy');
    api.open.mockResolvedValue(dashboard(TILES, { description: null, descriptionReason: 'unavailable' }));
    renderPage();
    await settle();
    await settle();
    expect(screen.getByRole('heading', { name: SECRET.dashboardTitle })).toBeTruthy();
    expect(screen.getAllByText('This could not be read. Try again.')).toHaveLength(2);
  });

  it('does not wait for a server that cannot say whether it counts; a no that comes later still counts', async () => {
    const said = deferred<{ available: boolean; reasons: string[] }>();
    api.capabilities.mockReturnValue(said.promise);
    renderPage();
    await pass(1_000);
    expect(api.open).not.toHaveBeenCalled();
    await pass(1_500);
    await settle();
    expect(screen.getByText('4,321')).toBeTruthy();
    said.resolve({ available: true, reasons: [] });
    await settle();
    expect(api.open).toHaveBeenCalledTimes(1);

    cleanup();
    const no = deferred<{ available: boolean; reasons: string[] }>();
    api.capabilities.mockReturnValue(no.promise);
    renderPage();
    await pass(2_500);
    no.resolve({ available: false, reasons: [] });
    await settle();
    expectNothingLeft();
  });

  it('the list, which needs no counting, is there', async () => {
    await health('unhealthy');
    go('');
    api.list.mockResolvedValue({ items: [{ id: 'd-1', title: 'Releases', savedAt: new Date().toISOString() }], pagination: { page: 1, limit: 25, totalCount: 1, totalPages: 1 } });
    renderPage();
    await settle();
    await settle();
    expect(screen.getByRole('link', { name: 'Releases' })).toBeTruthy();
  });
});

describe('what narrows the numbers', () => {
  it('is said: the dashboard\u2019s own zone, a limit on the app, and apps that are not named', async () => {
    api.results.mockImplementation(async (_id: string, request: ResultsRequest) =>
      answer(request.tiles.map((id) => result(id, RESULTS[id])), { timezone: 'Asia/Tokyo', timezoneOf: 'dashboard', narrowed: true, moreSources: 4, sources: [] }));
    await open();
    for (const words of ['Days are counted in the time zone Asia/Tokyo.', 'A limit on the app you are signed in through narrows these numbers.', 'More apps: 4']) {
      expect(screen.getByText(words)).toBeTruthy();
    }
  });

  it('is said why numbers are not there yet while the server takes no more questions, and no longer once they are', async () => {
    api.results.mockRejectedValueOnce(failure(429, { originalError: { response: { headers: { 'retry-after': '40' } } } }));
    renderPage();
    await settle();
    await settle();
    const why = () => screen.queryByText('Many numbers were just counted for you. The next ones can take up to a minute.');
    expect(why()?.getAttribute('role')).toBe('status');
    await pass(MINUTE);
    expect(screen.getByText('4,321')).toBeTruthy();
    expect(why()).toBeNull();
  });

  it('shows no dashboard that answers after the session ended', async () => {
    const late = deferred<ReturnType<typeof dashboard>>();
    api.open.mockReturnValueOnce(late.promise);
    renderPage();
    await settle();
    await settle();
    expect(api.open).toHaveBeenCalledTimes(1);
    act(() => clearSessionCache());
    late.resolve(dashboard([tile({ id: 't9', title: 'Of the one before' })]));
    await settle();
    await settle();
    expect(everything()).not.toContain('Of the one before');
    expect(api.results).not.toHaveBeenCalled();
  });
});
