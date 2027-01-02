import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { TileRefresher, type RefresherOptions } from '../refresh';
import type { ResultsAnswer, ResultsRequest, TileDefinition, TileResult } from '../types';
import { answer, dashboard, deferred, failure, result, tile } from './fixtures';

type Asked = Omit<ResultsRequest, 'version' | 'timezone'>;
const MINUTE = 60_000;

let visibility: DocumentVisibilityState = 'visible';
Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => visibility });

const live: TileRefresher[] = [];
let send: ReturnType<typeof vi.fn<(asked: Asked, signal: AbortSignal) => Promise<ResultsAnswer>>>;

function refresher(tiles: TileDefinition[], over: Parameters<typeof dashboard>[1] & { random?: () => number } = {}): TileRefresher {
  const { random = () => 0.5, ...rest } = over;
  const shown = dashboard(tiles, rest);
  const options: RefresherOptions = { definition: shown.definition!, description: shown.description!, send, random };
  const made = new TileRefresher(options);
  live.push(made);
  return made;
}

/** Every tile asked for gets this answer, unless it is named. */
const answers = (named: Record<string, Partial<TileResult>> = {}) => async (asked: Asked) =>
  answer(asked.tiles.map((id) => result(id, named[id])));

const settle = () => vi.advanceTimersByTimeAsync(0);
const asked = () => send.mock.calls.map(([request]) => request);
const show = (state: DocumentVisibilityState) => {
  visibility = state;
  document.dispatchEvent(new Event('visibilitychange'));
};

beforeEach(() => {
  vi.useFakeTimers({ now: 1_781_501_400_000 });
  visibility = 'visible';
  send = vi.fn(answers());
});

afterEach(() => {
  live.splice(0).forEach((r) => r.stop());
  vi.useRealTimers();
});

const KEYED = [
  tile({ id: 't1' }),
  tile({ id: 't2', query: 'keyed' }),
  tile({ id: 't3', query: 'keyed_b' }),
  tile({ id: 't4', query: 'keyed_c' }),
];
const GROUPS = [['t1'], ['t2'], ['t3'], ['t4']];

describe('how the tiles are asked for', () => {
  it('sends one request for the queries without keys and one per query with a key, at most two of those at once', async () => {
    const open = new Map<string, ReturnType<typeof deferred<ResultsAnswer>>>();
    send.mockImplementation((request) => {
      const d = deferred<ResultsAnswer>();
      open.set(request.tiles[0], d);
      return d.promise;
    });
    refresher(KEYED, { requests: GROUPS }).start();
    await settle();
    expect(asked().map((a) => a.tiles)).toEqual([['t1'], ['t2'], ['t3']]);

    open.get('t2')!.resolve(answer([result('t2')]));
    await settle();
    expect(asked().map((a) => a.tiles)).toEqual([['t1'], ['t2'], ['t3'], ['t4']]);
  });

  it('counts the first group as one with a key when every query has one', async () => {
    send.mockImplementation(() => new Promise(() => {}));
    refresher(KEYED.slice(1), { requests: GROUPS.slice(1) }).start();
    await settle();
    expect(asked()).toHaveLength(2);
  });

  it('takes from the server which group has a key, whatever the query looks like', async () => {
    send.mockImplementation(answers({ t1: { status: 'failed', reason: 'too_slow', value: null } }));
    const shown = dashboard([tile({ id: 't1' })]);
    shown.description!.requests = [{ tiles: ['t1'], keyed: true }];
    const made = new TileRefresher({ definition: shown.definition!, description: shown.description!, send });
    live.push(made);
    made.start();
    await settle();
    expect(asked()).toHaveLength(1);
  });

  it('asks nothing for a text tile or one that cannot be counted, but does for one that names something hidden', async () => {
    const tiles = [tile({ id: 't1' }), tile({ id: 't2', type: 'text', query: undefined, text: 'Hello' }), tile({ id: 't3' }), tile({ id: 't4' })];
    const shown = dashboard(tiles);
    shown.description!.tiles[2] = { tile: 't3', status: 'unsupported', reason: 'newer_version' };
    shown.description!.tiles[3].namesNothingYouCanOpen = true;
    const made = new TileRefresher({ definition: shown.definition!, description: shown.description!, send });
    live.push(made);
    made.start();
    await settle();
    expect(asked().map((a) => a.tiles)).toEqual([['t1', 't4']]);
  });

  it('asks once more, with more time, only for the tiles that were too slow, and only once', async () => {
    const slow = answers({ t2: { status: 'failed', reason: 'too_slow', value: null } });
    // Ends a page that would go on asking.
    send.mockImplementation((request) => (send.mock.calls.length > 5 ? new Promise(() => {}) : slow(request)));
    const made = refresher([tile({ id: 't1' }), tile({ id: 't2' })]);
    made.start();
    await settle();
    expect(asked()).toEqual([{ tiles: ['t1', 't2'] }, { tiles: ['t2'], followUp: true }]);
    expect(made.state.tiles.get('t2')).toMatchObject({ result: null, failure: 'too_slow', loading: false });
  });

  it('never asks a query with a key a second time', async () => {
    send.mockImplementation(answers({ t2: { status: 'failed', reason: 'too_slow', value: null } }));
    refresher([tile({ id: 't2', query: 'keyed' })]).start();
    await settle();
    expect(asked()).toHaveLength(1);
  });

  it('says that it waits while the server takes no more questions, and that it gave up because of that', async () => {
    const wait = { originalError: { response: { headers: { 'retry-after': '40' } } } };
    send.mockRejectedValueOnce(failure(429, wait));
    const made = refresher([tile({ id: 't1' })]);
    expect(made.state.busy).toBe(false);
    made.start();
    await settle();
    expect(made.state.busy).toBe(true);
    await vi.advanceTimersByTimeAsync(50_000);
    expect(made.state).toMatchObject({ busy: false, refreshing: false });

    send.mockRejectedValue(failure(429, wait));
    made.refresh(true);
    await vi.advanceTimersByTimeAsync(50_000);
    expect(made.state).toMatchObject({ busy: true, refreshing: false });

    send.mockImplementation(answers());
    made.refresh(true);
    await settle();
    expect(made.state.busy).toBe(false);
  });

  it('says nothing of a wait of a few seconds, which passes for counting', async () => {
    send.mockRejectedValueOnce(failure(429, { originalError: { response: { headers: { 'retry-after': '2' } } } }));
    const made = refresher([tile({ id: 't1' })]);
    made.start();
    await settle();
    expect(made.state).toMatchObject({ busy: false, refreshing: true });
  });

  it('asks again, once, when the server was busy', async () => {
    send.mockRejectedValueOnce(failure(429));
    const made = refresher([tile({ id: 't1' })]);
    made.start();
    await settle();
    expect(made.state.tiles.get('t1')!.loading).toBe(true);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(made.state.tiles.get('t1')!.result?.value).toBe(7);

    send.mockClear();
    send.mockRejectedValue(failure(429));
    made.refresh(true);
    await vi.advanceTimersByTimeAsync(30_000);
    expect(send).toHaveBeenCalledTimes(2);
    expect(made.state.tiles.get('t1')!.failure).toBe('unavailable');
  });
});

describe('when the tiles are asked for', () => {
  it('waits as long as the server asks when it was busy, and not to the same moment for everybody', async () => {
    const waited = async (random: number, more: Record<string, unknown>) => {
      send = vi.fn(answers());
      send.mockRejectedValueOnce(failure(429, more));
      refresher([tile({ id: 't1' })], { random: () => random }).start();
      const from = Date.now();
      while (send.mock.calls.length < 2 && Date.now() - from < 10 * MINUTE) await vi.advanceTimersByTimeAsync(500);
      return (Date.now() - from) / 1000;
    };
    const asks = (seconds: string) => ({ originalError: { response: { headers: { 'retry-after': seconds } } } });
    expect(await waited(0, asks('20'))).toBe(20);
    expect(await waited(1, asks('20'))).toBeGreaterThan(20);
    expect(await waited(0, asks('3600'))).toBeLessThanOrEqual(60);
    expect(await waited(1, {})).toBeGreaterThan(await waited(0, {}));
  });

  it('asks nothing for a page opened behind another window until it is looked at', async () => {
    visibility = 'hidden';
    refresher([tile({ id: 't1' })], { refreshSeconds: null }).start();
    await vi.advanceTimersByTimeAsync(60 * MINUTE);
    expect(send).not.toHaveBeenCalled();
    show('visible');
    await settle();
    expect(send).toHaveBeenCalledTimes(1);
  });

  it('begins once when a page with an interval is first looked at', async () => {
    visibility = 'hidden';
    refresher([tile({ id: 't1' })]).start();
    show('visible');
    window.dispatchEvent(new Event('focus'));
    await settle();
    expect(send).toHaveBeenCalledTimes(1);
  });

  it('a tile the server put in no request says that it was not read', () => {
    const shown = dashboard([tile({ id: 't1' }), tile({ id: 't2' })], { requests: [['t1']] });
    const made = new TileRefresher({ definition: shown.definition!, description: shown.description!, send });
    live.push(made);
    expect(made.state.tiles.get('t2')).toMatchObject({ loading: false, failure: 'unavailable' });
  });

  it('has one refresh in flight: a press meanwhile is answered right after it', async () => {
    const first = deferred<ResultsAnswer>();
    send.mockImplementationOnce(() => first.promise);
    const made = refresher([tile({ id: 't1' })]);
    made.start();
    made.refresh(true);
    made.refresh(true);
    await settle();
    expect(send).toHaveBeenCalledTimes(1);
    first.resolve(answer([result('t1')]));
    await settle();
    expect(asked()).toEqual([{ tiles: ['t1'] }, { tiles: ['t1'], askedByPerson: true }]);
  });

  it.each([
    [0, 270_000],
    [0.5, 300_000],
    [1, 330_000],
  ])('refreshes on the interval, moved by up to a tenth (%s)', async (random, after) => {
    refresher([tile({ id: 't1' })], { random: () => random }).start();
    await settle();
    await vi.advanceTimersByTimeAsync(after - 1);
    expect(send).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(send).toHaveBeenCalledTimes(2);
    expect(asked()[1]).toEqual({ tiles: ['t1'] });
  });

  it('only when asked, for a dashboard without an interval and after it was turned off', async () => {
    const made = refresher([tile({ id: 't1' })], { refreshSeconds: null });
    made.start();
    await vi.advanceTimersByTimeAsync(3 * 60 * MINUTE);
    show('hidden');
    show('visible');
    await settle();
    expect(send).toHaveBeenCalledTimes(1);

    made.setInterval(600);
    await vi.advanceTimersByTimeAsync(10 * MINUTE);
    const before = send.mock.calls.length;
    expect(before).toBeGreaterThan(1);
    made.setInterval(null);
    await vi.advanceTimersByTimeAsync(3 * 60 * MINUTE);
    expect(send).toHaveBeenCalledTimes(before);
  });

  it('is quiet while the page is hidden, and catches up on return only when older than the interval', async () => {
    refresher([tile({ id: 't1' })]).start();
    await settle();
    show('hidden');
    await vi.advanceTimersByTimeAsync(60 * MINUTE);
    expect(send).toHaveBeenCalledTimes(1);
    show('visible');
    await settle();
    expect(send).toHaveBeenCalledTimes(2);
    show('hidden');
    await vi.advanceTimersByTimeAsync(MINUTE);
    show('visible');
    window.dispatchEvent(new Event('focus'));
    await settle();
    expect(send).toHaveBeenCalledTimes(2);
  });

  it('leaves a tile that showed nothing alone for 15 minutes, unless the person asks', async () => {
    send.mockImplementation(answers({ t2: { status: 'partial', reason: 'nothing_visible', value: null, checkAgainAfterSeconds: 900 } }));
    const made = refresher([tile({ id: 't1' }), tile({ id: 't2', query: 'keyed' })], { requests: [['t1'], ['t2']] });
    made.start();
    await settle();
    send.mockClear();
    await vi.advanceTimersByTimeAsync(14 * MINUTE);
    expect(asked().map((a) => a.tiles)).toEqual([['t1'], ['t1']]);

    made.refresh(true);
    await settle();
    expect(asked().slice(2)).toEqual([
      { tiles: ['t1'], askedByPerson: true },
      { tiles: ['t2'], askedByPerson: true },
    ]);
    send.mockClear();
    await vi.advanceTimersByTimeAsync(16 * MINUTE);
    expect(asked().map((a) => a.tiles)).toContainEqual(['t2']);
  });

  it('asks nothing more once it was stopped, and gives its requests up', async () => {
    const first = deferred<ResultsAnswer>();
    send.mockImplementationOnce(() => first.promise);
    const made = refresher([tile({ id: 't1' })]);
    made.start();
    await settle();
    made.stop();
    expect(send.mock.calls[0][1].aborted).toBe(true);
    first.resolve(answer([result('t1')]));
    await vi.advanceTimersByTimeAsync(60 * MINUTE);
    expect(send).toHaveBeenCalledTimes(1);
    expect(made.state.tiles.get('t1')!.result).toBeNull();
  });
});

describe('the pages of a table', () => {
  const TABLE = tile({ id: 't1', type: 'table', columns: ['title'], rows: 1 });
  const row = (id: string) => ({ id, title: id, url: `/record/${id}`, app: 'Jira', cells: {} });
  const pages = async (request: Asked) => {
    const at = Number(request.pageMarks?.[0].mark ?? 0);
    return answer([result('t1', { type: 'table', value: 3, rows: [row(`r${at}`)], ...(at < 2 ? { nextPageMark: String(at + 1) } : {}) })]);
  };
  const rows = (made: TileRefresher) => made.state.tiles.get('t1')!.result?.rows?.map((r) => r.id);

  it('adds the next rows, and reads as many pages again on a refresh', async () => {
    send.mockImplementation(pages);
    const made = refresher([TABLE]);
    made.start();
    await settle();
    expect(rows(made)).toEqual(['r0']);
    made.showMore('t1');
    await settle();
    expect(asked().at(-1)).toEqual({ tiles: ['t1'], pageMarks: [{ tile: 't1', mark: '1' }] });
    expect(rows(made)).toEqual(['r0', 'r1']);

    send.mockClear();
    made.refresh(true);
    await settle();
    expect(rows(made)).toEqual(['r0', 'r1']);
    expect(send).toHaveBeenCalledTimes(2);
  });

  it('drops the next rows of an older answer: the newest wins', async () => {
    send.mockImplementation(pages);
    const made = refresher([TABLE]);
    made.start();
    await settle();
    const late = deferred<ResultsAnswer>();
    send.mockImplementationOnce(() => late.promise);
    made.showMore('t1');
    made.refresh(true);
    await settle();
    expect(rows(made)).toEqual(['r0', 'r1']);
    late.resolve(answer([result('t1', { type: 'table', rows: [row('old')] })]));
    await settle();
    expect(rows(made)).toEqual(['r0', 'r1']);
  });

  it('more rows of an old answer do not make it young: its mark, its time and its five minutes stay', async () => {
    send.mockImplementation(pages);
    const made = refresher([TABLE], { refreshSeconds: null });
    made.start();
    await settle();
    const first = made.state.tiles.get('t1')!.checkedAt;
    send.mockRejectedValueOnce(failure(503));
    made.refresh(true);
    await settle();
    await vi.advanceTimersByTimeAsync(4 * MINUTE);
    made.showMore('t1');
    await settle();
    expect(rows(made)).toEqual(['r0', 'r1']);
    expect(made.state.tiles.get('t1')).toMatchObject({ failure: 'unavailable', checkedAt: first, loadingMore: false });
    await vi.advanceTimersByTimeAsync(MINUTE);
    expect(made.state.tiles.get('t1')!.result).toBeNull();
  });

  it('next rows that come after the five minutes bring nothing back', async () => {
    send.mockImplementation(pages);
    const made = refresher([TABLE], { refreshSeconds: null });
    made.start();
    await settle();
    send.mockRejectedValueOnce(failure(503));
    made.refresh(true);
    await settle();
    const late = deferred<ResultsAnswer>();
    send.mockImplementationOnce(() => late.promise);
    made.showMore('t1');
    await vi.advanceTimersByTimeAsync(5 * MINUTE);
    expect(rows(made)).toBeUndefined();
    late.resolve(await pages({ tiles: ['t1'], pageMarks: [{ tile: 't1', mark: '1' }] }));
    await settle();
    expect(rows(made)).toBeUndefined();
    expect(made.state.tiles.get('t1')).toMatchObject({ result: null, checkedAt: null, failure: 'unavailable', loadingMore: false });
  });

  it('keeps the rows and says so when the next ones cannot be read', async () => {
    send.mockImplementation(pages);
    const made = refresher([TABLE]);
    made.start();
    await settle();
    send.mockRejectedValueOnce(failure(500));
    made.showMore('t1');
    await settle();
    expect(rows(made)).toEqual(['r0']);
    expect(made.state.tiles.get('t1')).toMatchObject({ moreFailed: true, loadingMore: false });
  });
});

describe('the rest of the tables, for paper', () => {
  const table = (id: string, over: Partial<TileDefinition> = {}) => tile({ id, type: 'table', columns: ['title'], rows: 1, ...over });
  /** Tables of one row a page, each of so many rows. */
  const tables = (lengths: Record<string, number>) => async (request: Asked) => answer(request.tiles.map((id) => {
    const length = lengths[id];
    if (length === undefined) return result(id);
    const at = Number(request.pageMarks?.find((one) => one.tile === id)?.mark ?? 0);
    return result(id, {
      type: 'table', value: length, total: length, rows: [{ id: `${id}-${at}`, title: id, url: '', app: 'Jira', cells: {} }], ...(at + 1 < length ? { nextPageMark: String(at + 1) } : {}),
    });
  }));
  const rows = (made: TileRefresher, id = 't1') => made.state.tiles.get(id)!.result?.rows?.map((r) => r.id);
  const further = () => asked().flatMap((one) => one.pageMarks ?? []);
  const never = new AbortController().signal;
  /** Opened, and read for paper; `over` says when that has ended. */
  async function reading(made: TileRefresher, stop = never) {
    made.start();
    await settle();
    send.mockClear();
    const over = vi.fn();
    void made.readForPaper(stop)!.then(over);
    return over;
  }

  it('is read to its end for every table, asked for in the groups of the page', async () => {
    send.mockImplementation(tables({ t1: 3, t2: 2, t3: 2 }));
    const made = refresher([table('t1'), table('t2'), table('t3', { query: 'keyed' }), tile({ id: 't4' })], { requests: [['t1', 't2', 't4'], ['t3']] });
    const over = await reading(made);
    expect(made.state.refreshing).toBe(true);
    await settle();
    expect(asked()).toEqual([
      { tiles: ['t1', 't2'], pageMarks: [{ tile: 't1', mark: '1' }, { tile: 't2', mark: '1' }] },
      { tiles: ['t3'], pageMarks: [{ tile: 't3', mark: '1' }] },
      { tiles: ['t1'], pageMarks: [{ tile: 't1', mark: '2' }] },
    ]);
    expect([rows(made, 't1'), rows(made, 't2'), rows(made, 't3')]).toEqual([['t1-0', 't1-1', 't1-2'], ['t2-0', 't2-1'], ['t3-0', 't3-1']]);
    expect(over).toHaveBeenCalledTimes(1);
    expect(made.state.refreshing).toBe(false);
  });

  it('needs no waiting where nothing is left, nor for rows of which there are too many to count', async () => {
    send.mockImplementation(async () => answer([result('t1', { type: 'table', status: 'partial', reason: 'at_least', value: 20_000, rows: [], nextPageMark: '1' }), result('t2')]));
    const made = refresher([table('t1'), tile({ id: 't2' })]);
    made.start();
    await settle();
    expect(made.readForPaper(never)).toBeNull();
  });

  it('asks for no more than leaves the page room in the counts of a minute, and the long table does not starve the short one', async () => {
    send.mockImplementation(tables({ t1: 500, t2: 4 }));
    const over = await reading(refresher([table('t1'), table('t2')]));
    await settle();
    expect(over).toHaveBeenCalledTimes(1);
    // 60 runs a minute for one person (limits.py), of which a page of twelve tiles takes twelve at each refresh.
    expect(further()).toHaveLength(40);
    expect(rows(live[0], 't2')).toHaveLength(4);
    expect(rows(live[0], 't1')).toHaveLength(38);
  });

  it('ends after half a minute with what has come, gives the rest up, and takes nothing that comes later', async () => {
    send.mockImplementation(tables({ t1: 3 }));
    const made = refresher([table('t1')], { refreshSeconds: null });
    made.start();
    await settle();
    const late = deferred<ResultsAnswer>();
    send.mockImplementationOnce(tables({ t1: 3 })).mockImplementationOnce(() => late.promise);
    const over = vi.fn();
    void made.readForPaper(never)!.then(over);
    await vi.advanceTimersByTimeAsync(29_999);
    expect(over).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(over).toHaveBeenCalledTimes(1);
    expect(send.mock.calls.at(-1)![1].aborted).toBe(true);
    late.resolve(await tables({ t1: 3 })({ tiles: ['t1'], pageMarks: [{ tile: 't1', mark: '2' }] }));
    await settle();
    expect(rows(made)).toEqual(['t1-0', 't1-1']);
    // The page itself goes on.
    made.refresh(true);
    await settle();
    expect(made.state.tiles.get('t1')).toMatchObject({ failure: null, loading: false });
  });

  it('ends at once when the person has waited enough', async () => {
    send.mockImplementation(tables({ t1: 3 }));
    const made = refresher([table('t1')]);
    made.start();
    await settle();
    send.mockImplementation((_, signal) => new Promise((_resolve, reject) => signal.addEventListener('abort', () => reject(new Error('canceled')))));
    const stop = new AbortController();
    const over = vi.fn();
    void made.readForPaper(stop.signal)!.then(over);
    await settle();
    stop.abort();
    await settle();
    expect(over.mock.calls).toEqual([[true]]);
    expect(made.state).toMatchObject({ phase: 'live', refreshing: false });
    // Nothing failed: it was given up.
    expect(made.state.tiles.get('t1')).toMatchObject({ moreFailed: false, failure: null });
  });

  it('a table that cannot be read on keeps its rows and says so, and the others go on', async () => {
    send.mockImplementation(async (request) => {
      const whole = await tables({ t1: 3, t2: 3 })(request);
      return { ...whole, tiles: whole.tiles!.map((one) => (one.tile === 't1' && request.pageMarks ? result('t1', { type: 'table', status: 'failed', reason: 'too_slow', value: null }) : one)) };
    });
    const over = await reading(refresher([table('t1'), table('t2')]));
    await settle();
    expect(over).toHaveBeenCalledTimes(1);
    expect(rows(live[0], 't1')).toEqual(['t1-0']);
    expect(live[0].state.tiles.get('t1')!.moreFailed).toBe(true);
    expect(rows(live[0], 't2')).toHaveLength(3);
    expect(further().filter((one) => one.tile === 't1')).toHaveLength(1);
  });

  it('waits for a busy server when that is short, and not for a minute', async () => {
    const busy = (seconds: string) => failure(429, { originalError: { response: { headers: { 'retry-after': seconds } } } });
    send.mockImplementation(tables({ t1: 3 }));
    const made = refresher([table('t1')]);
    made.start();
    await settle();
    send.mockRejectedValueOnce(busy('60'));
    let over = vi.fn();
    void made.readForPaper(never)!.then(over);
    await settle();
    expect(over).toHaveBeenCalledTimes(1);
    expect(rows(made)).toHaveLength(1);

    send.mockRejectedValueOnce(busy('3'));
    over = vi.fn();
    void made.readForPaper(never)!.then(over);
    await vi.advanceTimersByTimeAsync(8_000);
    expect(over).toHaveBeenCalledTimes(1);
    expect(rows(made)).toHaveLength(3);
  });

  it('a refresh on its way comes first, and none begins while the paper is made', async () => {
    send.mockImplementation(tables({ t1: 2 }));
    const made = refresher([table('t1')]);
    const first = deferred<ResultsAnswer>();
    send.mockImplementationOnce(() => first.promise);
    made.start();
    const over = vi.fn();
    void made.readForPaper(never)!.then(over);
    await settle();
    expect(asked()).toEqual([{ tiles: ['t1'] }]);
    const slow = deferred<ResultsAnswer>();
    send.mockImplementationOnce(() => slow.promise);
    await vi.advanceTimersByTimeAsync(1_000);
    first.resolve(await tables({ t1: 2 })({ tiles: ['t1'] }));
    await settle();
    expect(further()).toEqual([{ tile: 't1', mark: '1' }]);
    window.dispatchEvent(new Event('focus'));
    await vi.advanceTimersByTimeAsync(20_000);
    slow.resolve(await tables({ t1: 2 })({ tiles: ['t1'], pageMarks: [{ tile: 't1', mark: '1' }] }));
    await settle();
    expect(over).toHaveBeenCalledTimes(1);
    expect(rows(made)).toEqual(['t1-0', 't1-1']);
    expect(send).toHaveBeenCalledTimes(2);
  });

  it('the next refresh is a whole interval later, and reads as many pages as the person had asked to see', async () => {
    send.mockImplementation(tables({ t1: 3 }));
    const made = refresher([table('t1')], { random: () => 0.5 });
    made.start();
    await settle();
    await vi.advanceTimersByTimeAsync(5 * MINUTE - 1_000);
    send.mockClear();
    void made.readForPaper(never);
    await settle();
    expect(rows(made)).toHaveLength(3);
    // The window that asks about the printer is closed: the page has the focus again.
    await vi.advanceTimersByTimeAsync(5 * MINUTE - 1_000);
    window.dispatchEvent(new Event('focus'));
    await settle();
    expect(rows(made)).toHaveLength(3);
    send.mockClear();
    await vi.advanceTimersByTimeAsync(1_000);
    expect(asked()).toEqual([{ tiles: ['t1'] }]);
    expect(rows(made)).toHaveLength(1);
  });

  it('"Show more" goes on after the rows that came for paper', async () => {
    send.mockImplementation(tables({ t1: 60 }));
    const made = refresher([table('t1')]);
    await reading(made);
    await settle();
    expect(rows(made)).toHaveLength(41);
    made.showMore('t1');
    await settle();
    expect(rows(made)).toHaveLength(42);
  });

  it('takes the place of rows that were being added, and adds none of them twice', async () => {
    send.mockImplementation(tables({ t1: 3 }));
    const made = refresher([table('t1')]);
    made.start();
    await settle();
    const late = deferred<ResultsAnswer>();
    send.mockImplementationOnce(() => late.promise);
    made.showMore('t1');
    void made.readForPaper(never);
    await settle();
    late.resolve(await tables({ t1: 3 })({ tiles: ['t1'], pageMarks: [{ tile: 't1', mark: '1' }] }));
    await settle();
    expect(rows(made)).toEqual(['t1-0', 't1-1', 't1-2']);
    expect(made.state.tiles.get('t1')!.loadingMore).toBe(false);
  });

  it('a refusal ends the page, and leaving it ends the waiting', async () => {
    send.mockImplementation(tables({ t1: 3 }));
    const refused = refresher([table('t1')]);
    refused.start();
    await settle();
    send.mockRejectedValueOnce(failure(403));
    const over = vi.fn();
    void refused.readForPaper(never)!.then(over);
    await settle();
    expect(over).toHaveBeenLastCalledWith(false);
    expect(refused.state).toMatchObject({ phase: 'denied', refreshing: false });

    const left = refresher([table('t1')]);
    left.start();
    await settle();
    send.mockImplementation(() => new Promise(() => {}));
    void left.readForPaper(never)!.then(over);
    await settle();
    left.stop();
    await settle();
    expect(over.mock.calls).toEqual([[false], [false]]);
  });
});

describe('what the page says of an answer', () => {
  const TWO = [tile({ id: 't1' }), tile({ id: 't2', query: 'keyed' })];
  const start = async (made: TileRefresher) => {
    made.start();
    await settle();
  };

  it('"checked" is the time of the last answer that showed something', async () => {
    const made = refresher([tile({ id: 't1' })]);
    await start(made);
    const checked = made.state.checkedAt;
    send.mockImplementation(answers({ t1: { status: 'failed', reason: 'unavailable', value: null } }));
    await vi.advanceTimersByTimeAsync(MINUTE);
    made.refresh(true);
    await settle();
    expect(checked).not.toBeNull();
    expect(made.state.checkedAt).toBe(checked);
  });

  it('counts the age of a source by the server\u2019s clock', async () => {
    const now = Date.now();
    send.mockResolvedValue(answer([result('t1')], { now: now - 3 * 3_600_000, sources: [{ name: 'Jira', lastSyncedAt: now - 3 * 3_600_000 - 40 * MINUTE }] }));
    const made = refresher([tile({ id: 't1' })]);
    await start(made);
    expect(made.state.sources).toEqual([{ name: 'Jira', lastSyncedAt: now - 40 * MINUTE }]);
  });

  it('joins what the answers of one refresh say, and keeps nothing of the refresh before', async () => {
    const jira = { name: 'Jira', lastSyncedAt: null };
    const drive = { name: 'Drive', lastSyncedAt: null };
    send.mockImplementation(async (request) =>
      answer(request.tiles.map((id) => result(id)), request.tiles[0] === 't1'
        ? { sources: [jira], moreSources: 2, narrowed: true, timezoneOf: 'dashboard', timezone: 'Asia/Tokyo' } : { sources: [drive], timezoneOf: 'dashboard', timezone: 'Asia/Tokyo' }));
    const made = refresher(TWO, { requests: [['t1'], ['t2']] });
    await start(made);
    expect(made.state).toMatchObject({ sources: [jira, drive], moreSources: 2, narrowed: true, fixedTimezone: 'Asia/Tokyo' });
    send.mockImplementation(async (request) => answer(request.tiles.map((id) => result(id)), { sources: [drive] }));
    made.refresh(true);
    await settle();
    expect(made.state).toMatchObject({ sources: [drive], moreSources: 0, narrowed: false, fixedTimezone: null });
  });

  it('a refusal leaves nothing of the tiles', async () => {
    const made = refresher([tile({ id: 't1' })]);
    await start(made);
    send.mockRejectedValue(failure(403));
    made.refresh(true);
    await settle();
    expect(made.state).toMatchObject({ phase: 'denied', checkedAt: null, sources: [] });
    expect([...made.state.tiles.values()].map((t) => t.result)).toEqual([null]);
  });

  it('a hole in an answer is left out', async () => {
    send.mockResolvedValue(answer([
      result('t1', { type: 'bar', groups: [null, { key: 'a', label: 'A', count: 1 }] as never }), result('t2', { type: 'table', rows: [null] as never })]));
    const made = refresher([tile({ id: 't1', type: 'bar' }), tile({ id: 't2', type: 'table' })]);
    await start(made);
    expect(made.state.tiles.get('t1')!.result!.groups).toHaveLength(1);
    expect(made.state.tiles.get('t2')!.result!.rows).toEqual([]);
  });
});
