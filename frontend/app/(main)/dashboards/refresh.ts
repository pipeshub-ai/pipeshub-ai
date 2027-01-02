import { parseRetryAfter } from '@/lib/api/api-error';
import type {
  DashboardDefinition,
  DashboardDescription,
  ResultsAnswer,
  ResultsRequest,
  TileResult,
  TileSource,
} from './types';

/** Values are kept this long after a refresh first failed, marked as old, and cleared then. */
export const KEEP_AFTER_FAILURE_MS = 5 * 60_000;
/** The server takes at most two requests with keys from one person at a time. */
const KEYED_AT_ONCE = 2;
const BUSY_WAIT_MS = 5_000;
/** The longest a tile waits because the server asked for it; after that it says that it could not be read. */
const BUSY_WAIT_MOST_MS = 60_000;
/** A wait this long is said on the page. */
const BUSY_SAID_FROM_MS = 10_000;
const JITTER = 0.1;
/**
 * What one print asks for at most. The server counts 60 runs a minute for one person, one for each page of a table, and a page of
 * twelve tiles takes up to twelve when it opens or refreshes.
 */
const PAPER_PAGES = 40;
/** The dialog says it in words (`dashboards.page.printHint`). */
const PAPER_WAIT_MS = 30_000;

export interface TileState {
  /** The answer shown; null before the first one and once it was cleared. */
  result: TileResult | null;
  /** When that answer came. */
  checkedAt: number | null;
  loading: boolean;
  /** Why the last attempt gave nothing; what is shown beside it is older. */
  failure: 'too_slow' | 'unavailable' | null;
  loadingMore: boolean;
  moreFailed: boolean;
}

export interface RefresherState {
  /** `denied`: may not be opened any more. `outdated`: somebody saved another version. Both ask for nothing more. */
  phase: 'live' | 'denied' | 'outdated';
  tiles: ReadonlyMap<string, TileState>;
  refreshing: boolean;
  /** The server takes no more questions of this person just now: tiles wait for it, or were given up because of it. */
  busy: boolean;
  /** When the last refresh that brought an answer ended. */
  checkedAt: number | null;
  sources: TileSource[];
  moreSources: number;
  narrowed: boolean;
  /** The dashboard's own zone, when it does not follow the viewer's. */
  fixedTimezone: string | null;
}

export interface RefresherOptions {
  definition: DashboardDefinition;
  description: DashboardDescription;
  /** Rejects with a ProcessedError. */
  send: (request: Omit<ResultsRequest, 'version' | 'timezone'>, signal: AbortSignal) => Promise<ResultsAnswer>;
  random?: () => number;
}

interface Group {
  tiles: string[];
  keyed: boolean;
}

/** How long an answer is waited for. */
interface Patience {
  signal: AbortSignal;
  until: number;
}

interface Bookkeeping {
  keyed: boolean;
  /** Goes up with every refresh of the tile: an answer to an earlier request is dropped. */
  turn: number;
  /** Pages of a table the person asked to see. */
  pages: number;
  quietUntil: number;
  failedAt: number | null;
}

const EMPTY: TileState = { result: null, checkedAt: null, loading: false, failure: null, loadingMore: false, moreFailed: false };

/** What the page needs of whoever holds the tiles. */
export type Tiles = Pick<TileRefresher, 'state' | 'interval' | 'subscribe' | 'refresh' | 'setInterval' | 'showMore' | 'readForPaper' | 'stop'>;

/** The tiles of a dashboard that opened while the server cannot say what they count: none is asked for, all can be tried again. */
export class UnreadTiles implements Tiles {
  state: RefresherState;
  private readonly listeners = new Set<() => void>();

  constructor(private readonly tiles: DashboardDefinition['tiles'], private readonly tryAgain: () => void) {
    this.state = this.with({ failure: 'unavailable' }, false);
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  /** Whoever answers takes the place of this. */
  refresh(): void {
    if (this.state.refreshing) return;
    this.state = this.with({ loading: true }, true);
    this.listeners.forEach((listener) => listener());
    this.tryAgain();
  }

  readonly interval = null;
  setInterval(): void {}
  showMore(): void {}
  readForPaper(): null {
    return null;
  }
  stop(): void {
    this.listeners.clear();
  }

  private with(tile: Partial<TileState>, refreshing: boolean): RefresherState {
    return {
      phase: 'live', refreshing, busy: false, checkedAt: null, sources: [], moreSources: 0, narrowed: false, fixedTimezone: null,
      tiles: new Map(this.tiles.filter((t) => t.type !== 'text').map((t) => [t.id, { ...EMPTY, ...tile }])),
    };
  }
}

/** Whether the next page of a table can be read. Of a count that stopped early the rows are only some, in no order. */
function goesOn(result: TileResult | null | undefined): boolean {
  return result?.nextPageMark !== undefined && result.reason !== 'at_least';
}

/** `shown` with the next page after it; null when that was not read. */
function withPage(shown: TileResult, next: TileResult | undefined): TileResult | null {
  if (next?.rows?.length) return { ...next, rows: [...(shown.rows ?? []), ...next.rows] };
  return !next || next.status === 'failed' ? null : { ...shown, nextPageMark: undefined };
}

function showsValues(result: TileResult | null): boolean {
  return result !== null && result.value !== null;
}

/**
 * Asks for the tiles of one open version of a dashboard and holds what they show, in memory only. Everything it got is
 * gone with it: nothing here is cached, stored or logged.
 */
export class TileRefresher {
  state: RefresherState;
  private readonly groups: Group[];
  private readonly books = new Map<string, Bookkeeping>();
  private readonly aborter = new AbortController();
  private readonly listeners = new Set<() => void>();
  private readonly random: () => number;
  private readonly keyedWaiting: (() => void)[] = [];
  private keyedOpen = 0;
  private intervalMs: number | null;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private expiry: ReturnType<typeof setTimeout> | null = null;
  private lastEndedAt = 0;
  private askAgain = false;
  private begun = false;
  private busyWaits = 0;
  private refusedAsBusy = false;
  /** `refreshing` stands for the reading of the rest of the tables, so that nothing else begins. */
  private forPaper = false;
  /** The next answer is the first of a refresh: what the last one said about apps and limits goes. */
  private anew = true;

  constructor(private readonly options: RefresherOptions) {
    const { definition, description } = options;
    this.random = options.random ?? Math.random;
    this.intervalMs = definition.refreshSeconds === null ? null : definition.refreshSeconds * 1000;
    const said = new Map(description.tiles.map((t) => [t.tile, t]));
    const asks = new Set(definition.tiles.filter((t) => t.type !== 'text' && said.get(t.id)?.status === 'ok').map((t) => t.id));
    this.groups = description.requests
      .map((group) => ({ ...group, tiles: group.tiles.filter((id) => asks.has(id)) }))
      .filter((group) => group.tiles.length > 0);
    for (const group of this.groups) {
      for (const id of group.tiles) this.books.set(id, { keyed: group.keyed, turn: 0, pages: 1, quietUntil: 0, failedAt: null });
    }
    this.state = {
      phase: 'live',
      // A tile that the server put in no request cannot be asked for.
      tiles: new Map([...asks].map((id) => [id, this.books.has(id) ? { ...EMPTY, loading: true } : { ...EMPTY, failure: 'unavailable' as const }])),
      refreshing: false,
      busy: false,
      checkedAt: null,
      sources: [],
      moreSources: 0,
      narrowed: false,
      fixedTimezone: null,
    };
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  start(): void {
    document.addEventListener('visibilitychange', this.onReturn);
    window.addEventListener('focus', this.onReturn);
    // Opened behind another window: `onReturn` begins.
    if (document.visibilityState !== 'hidden') void this.cycle(false);
  }

  /** Gives up what is on its way and drops what was shown. */
  stop(): void {
    this.halt('live');
    this.listeners.clear();
  }

  refresh(byPerson: boolean): void {
    if (this.state.refreshing) this.askAgain ||= byPerson;
    else void this.cycle(byPerson);
  }

  /** Seconds between two refreshes, as chosen last. */
  get interval(): number | null {
    return this.intervalMs === null ? null : this.intervalMs / 1000;
  }

  setInterval(seconds: number | null): void {
    this.intervalMs = seconds === null ? null : seconds * 1000;
    if (!this.state.refreshing) this.schedule();
  }

  showMore(id: string): void {
    const tile = this.state.tiles.get(id);
    const book = this.books.get(id);
    if (!book || !tile?.result?.nextPageMark || tile.loading || tile.loadingMore || this.stopped) return;
    // From the rows that are there: paper may have brought more than were asked for here.
    book.pages = this.pagesOf(id, tile.result) + 1;
    this.patch([id], { loadingMore: true, moreFailed: false });
    void this.readPages(id, tile.result, book.turn, true);
  }

  /**
   * The rows of the tables that are not here yet, since none can be asked for from a sheet of paper. Ends when all are here or cannot
   * be read, when `stop` says so, and at the limits above; what came stays until the next refresh. Gives whether the page
   * is still there. Null: nothing to wait for.
   */
  readForPaper(stop: AbortSignal): Promise<boolean> | null {
    if (this.stopped || stop.aborted) return null;
    if (!this.state.refreshing && ![...this.state.tiles.values()].some((tile) => goesOn(tile.result))) return null;
    return this.untilGivenUp(stop);
  }

  private async untilGivenUp(stop: AbortSignal): Promise<boolean> {
    const giveUp = new AbortController();
    const end = () => giveUp.abort();
    const timer = setTimeout(end, PAPER_WAIT_MS);
    const given = new Promise<void>((resolve) => giveUp.signal.addEventListener('abort', () => resolve()));
    const ending = [stop, this.aborter.signal];
    for (const signal of ending) signal.addEventListener('abort', end);
    await Promise.race([this.readTheRest({ signal: giveUp.signal, until: Date.now() + PAPER_WAIT_MS }), given]);
    clearTimeout(timer);
    for (const signal of ending) signal.removeEventListener('abort', end);
    end();
    if (this.forPaper && !this.stopped) {
      this.forPaper = false;
      // A whole interval from now: a refresh would take the rows away before they are on paper.
      this.lastEndedAt = Date.now();
      this.ended();
    }
    return !this.stopped;
  }

  private async readTheRest(wait: Patience): Promise<void> {
    while (this.state.refreshing) await this.nextChange();
    if (wait.signal.aborted) return;
    this.forPaper = true;
    // Rows on their way for "Show more" are asked for again here.
    const adding = [...this.state.tiles].filter(([, tile]) => tile.loadingMore).map(([id]) => id);
    for (const id of adding) this.books.get(id)!.turn += 1;
    this.patch(adding, { loadingMore: false }, { refreshing: true });
    const over = new Set<string>();
    for (let left = PAPER_PAGES; left > 0 && !wait.signal.aborted;) {
      // One page of each table in turn, so that a long one does not take the place of the others.
      const due = new Set([...this.state.tiles].filter(([id, tile]) => !over.has(id) && goesOn(tile.result)).map(([id]) => id).slice(0, left));
      if (due.size === 0) return;
      left -= due.size;
      const asked = this.groups.map((group) => ({ ...group, tiles: group.tiles.filter((id) => due.has(id)) })).filter((group) => group.tiles.length > 0);
      const unread = await Promise.all(asked.map((group) => this.nextPages(group, wait)));
      for (const id of unread.flat()) over.add(id);
    }
  }

  private nextChange(): Promise<void> {
    return new Promise((resolve) => {
      const unsubscribe = this.subscribe(() => {
        unsubscribe();
        resolve();
      });
    });
  }

  /** One more page of each of these tables. Gives those of which it could not be read. */
  private async nextPages({ tiles, keyed }: Group, wait: Patience): Promise<string[]> {
    const pageMarks = tiles.map((tile) => ({ tile, mark: this.state.tiles.get(tile)!.result!.nextPageMark! }));
    let answer: ResultsAnswer | null = null;
    try {
      answer = await this.request({ tiles, pageMarks }, keyed, wait);
    } catch (error) {
      if (this.ends(error)) return tiles;
    }
    if (wait.signal.aborted) return tiles;
    const unread: string[] = [];
    for (const id of tiles) {
      const shown = this.state.tiles.get(id)!.result;
      // The rows on screen went meanwhile, as in `readPages`.
      const more = shown && withPage(shown, answer?.tiles?.find((one) => one.tile === id));
      if (more) this.patch([id], { result: whole(more), moreFailed: false });
      else unread.push(id);
    }
    this.patch(unread.filter((id) => this.state.tiles.get(id)!.result), { moreFailed: true });
    return unread;
  }

  /** Of the rows that are here. */
  private pagesOf(id: string, { rows }: TileResult): number {
    const size = this.options.definition.tiles.find((t) => t.id === id)?.rows ?? 1;
    return Math.ceil((rows?.length ?? 0) / size);
  }

  private get stopped(): boolean {
    return this.aborter.signal.aborted;
  }

  private halt(phase: RefresherState['phase']): void {
    this.aborter.abort();
    document.removeEventListener('visibilitychange', this.onReturn);
    window.removeEventListener('focus', this.onReturn);
    if (this.timer) clearTimeout(this.timer);
    if (this.expiry) clearTimeout(this.expiry);
    this.timer = this.expiry = null;
    this.set({
      phase, refreshing: false, busy: false, checkedAt: null, sources: [], moreSources: 0, narrowed: false, fixedTimezone: null,
      tiles: new Map([...this.books.keys()].map((id) => [id, phase === 'outdated' ? { ...EMPTY, loading: true } : EMPTY])),
    });
  }

  private readonly onReturn = () => {
    if (document.visibilityState === 'hidden' || this.state.refreshing) return;
    if (!this.begun) {
      void this.cycle(false);
      return;
    }
    if (this.intervalMs === null) return;
    if (Date.now() - this.lastEndedAt >= this.intervalMs) void this.cycle(false);
    else if (!this.timer) this.schedule();
  };

  private schedule(): void {
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
    if (this.intervalMs === null || this.stopped) return;
    const wait = this.intervalMs * (1 - JITTER + 2 * JITTER * this.random());
    this.timer = setTimeout(() => {
      this.timer = null;
      // Hidden: `onReturn` catches up.
      if (document.visibilityState !== 'hidden') this.refresh(false);
    }, Math.max(0, this.lastEndedAt + wait - Date.now()));
  }

  private async cycle(byPerson: boolean): Promise<void> {
    if (this.stopped) return;
    this.begun = true;
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
    const now = Date.now();
    const due = this.groups
      .map((g) => ({ ...g, tiles: g.tiles.filter((id) => byPerson || this.books.get(id)!.quietUntil <= now) }))
      .filter((g) => g.tiles.length > 0);
    const asked = due.flatMap((g) => g.tiles);
    for (const id of asked) this.books.get(id)!.turn += 1;
    this.anew = true;
    this.refusedAsBusy = false;
    this.patch(asked, { loading: true, loadingMore: false }, { refreshing: true, busy: this.busyWaits > 0 });
    const answered = await Promise.all(due.map((g) => this.ask(g.tiles, g.keyed, byPerson ? { askedByPerson: true } : {})));
    if (this.stopped) return;
    this.lastEndedAt = Date.now();
    this.ended(answered.includes(true) ? { checkedAt: this.lastEndedAt } : {});
  }

  private ended(change: Partial<RefresherState> = {}): void {
    this.set({ ...change, refreshing: false });
    if (this.askAgain) {
      this.askAgain = false;
      void this.cycle(true);
      return;
    }
    this.schedule();
  }

  /** One group, and once more for what was too slow. True when a tile has something new to show. */
  private async ask(ids: string[], keyed: boolean, how: Pick<ResultsRequest, 'askedByPerson' | 'followUp'>): Promise<boolean> {
    const turns = new Map(ids.map((id) => [id, this.books.get(id)!.turn]));
    let answer: ResultsAnswer;
    try {
      answer = await this.request({ tiles: ids, ...how }, keyed);
    } catch (error) {
      this.failed(ids, error);
      return false;
    }
    if (this.stopped) return false;
    this.about(answer);
    const got = new Map((answer.tiles ?? []).map((r) => [r.tile, r]));
    const slow = keyed || how.followUp ? [] : ids.filter((id) => got.get(id)?.status === 'failed' && got.get(id)?.reason === 'too_slow');
    const reading: Promise<void>[] = [];
    let shown = false;
    for (const id of ids) {
      if (slow.includes(id)) continue;
      const result = got.get(id);
      if (!result || (result.status === 'failed' && result.reason !== 'too_broad')) {
        this.missed([id], result?.reason === 'too_slow' ? 'too_slow' : 'unavailable');
      } else if (result.nextPageMark && this.books.get(id)!.pages > 1) {
        shown = true;
        reading.push(this.readPages(id, result, turns.get(id)!));
      } else {
        shown = true;
        this.show(id, result);
      }
    }
    await Promise.all(reading);
    return (slow.length > 0 && (await this.ask(slow, false, { followUp: true }))) || shown;
  }

  /** The pages after `first`, as many as the person asked to see, shown together. `more`: `first` is on screen already. */
  private async readPages(id: string, first: TileResult, turn: number, more = false): Promise<void> {
    const book = this.books.get(id)!;
    let shown = first;
    let failed = false;
    while (shown.nextPageMark && this.pagesOf(id, shown) < book.pages) {
      let next: TileResult | undefined;
      try {
        const answer = await this.request({ tiles: [id], pageMarks: [{ tile: id, mark: shown.nextPageMark }] }, book.keyed);
        next = answer.tiles?.find((r) => r.tile === id);
      } catch (error) {
        if (this.ends(error)) return;
      }
      if (this.stopped || book.turn !== turn) return;
      // The rows on screen went meanwhile, five minutes after a refresh that failed: more of them would bring them back.
      if (more && !this.state.tiles.get(id)?.result) return;
      const longer = withPage(shown, next);
      failed = longer === null;
      if (!longer) break;
      shown = longer;
    }
    if (failed) book.pages = Math.max(1, this.pagesOf(id, shown));
    // Rows added to an older answer do not make it younger.
    if (more) this.patch([id], { result: whole(shown), loadingMore: false, moreFailed: failed });
    else this.show(id, shown, failed);
  }

  private async request(request: Omit<ResultsRequest, 'version' | 'timezone'>, keyed: boolean, wait?: Patience): Promise<ResultsAnswer> {
    if (keyed) await this.keyedPlace();
    try {
      try {
        return await this.sendNow(request, wait?.signal);
      } catch (error) {
        const status = statusOf(error);
        // 401: the session was renewed meanwhile, and the client never sends a POST a second time by itself.
        if (status !== 429 && status !== 401) throw error;
        if (status === 401) return await this.sendNow(request, wait?.signal);
        const busy = this.busyWait(error);
        if (wait && Date.now() + busy >= wait.until) throw error;
        return await this.sendAfter(request, busy, wait?.signal);
      }
    } finally {
      if (keyed) {
        this.keyedOpen -= 1;
        this.keyedWaiting.shift()?.();
      }
    }
  }

  private async sendAfter(request: Omit<ResultsRequest, 'version' | 'timezone'>, wait: number, signal?: AbortSignal): Promise<ResultsAnswer> {
    const said = wait >= BUSY_SAID_FROM_MS;
    if (said) this.busyWaits += 1;
    this.sayBusy();
    try {
      await new Promise((resolve) => setTimeout(resolve, wait));
      return await this.sendNow(request, signal);
    } catch (error) {
      if (statusOf(error) === 429) this.refusedAsBusy = true;
      throw error;
    } finally {
      if (said) this.busyWaits -= 1;
      this.sayBusy();
    }
  }

  private sayBusy(): void {
    const busy = this.busyWaits > 0 || this.refusedAsBusy;
    if (!this.stopped && busy !== this.state.busy) this.set({ busy });
  }

  /** As long as the server asked, and a little longer, each page by another amount. */
  private busyWait(error: unknown): number {
    const { response } = ((error as { originalError?: unknown }).originalError ?? {}) as { response?: { headers?: Record<string, unknown> } };
    const asked = parseRetryAfter(response?.headers?.['retry-after'], Date.now(), Infinity);
    const wait = asked === undefined ? BUSY_WAIT_MS * (1 + this.random()) : asked * 1000 + BUSY_WAIT_MS * this.random();
    return Math.min(wait, BUSY_WAIT_MOST_MS);
  }

  private sendNow(request: Omit<ResultsRequest, 'version' | 'timezone'>, signal = this.aborter.signal): Promise<ResultsAnswer> {
    if (signal.aborted) return Promise.reject(new Error());
    return this.options.send(request, signal);
  }

  private async keyedPlace(): Promise<void> {
    while (this.keyedOpen >= KEYED_AT_ONCE) await new Promise<void>((resolve) => this.keyedWaiting.push(resolve));
    this.keyedOpen += 1;
  }

  /** Whether this failure ends the page: it may not be opened, or it is not the version that is open. */
  private ends(error: unknown): boolean {
    if (this.stopped) return true;
    const status = statusOf(error);
    if (status === 401 || status === 403 || status === 404) this.halt('denied');
    else if (status === 409) this.halt('outdated');
    else return false;
    return true;
  }

  private failed(ids: string[], error: unknown): void {
    if (!this.ends(error)) this.missed(ids, 'unavailable');
  }

  private show(id: string, result: TileResult, moreFailed = false): void {
    const book = this.books.get(id)!;
    const now = Date.now();
    book.failedAt = null;
    book.quietUntil = result.reason === 'nothing_visible' ? now + (result.checkAgainAfterSeconds ?? 900) * 1000 : 0;
    this.patch([id], { result: whole(result), checkedAt: now, loading: false, failure: null, loadingMore: false, moreFailed });
  }

  /** No answer for these: values stay for a while, anything else gives way to saying so. */
  private missed(ids: string[], failure: NonNullable<TileState['failure']>): void {
    const now = Date.now();
    for (const id of ids) {
      const kept = showsValues(this.state.tiles.get(id)!.result);
      if (kept) this.books.get(id)!.failedAt ??= now;
      this.patch([id], { loading: false, loadingMore: false, failure, ...(kept ? {} : { result: null, checkedAt: null }) });
    }
    this.watchExpiry();
  }

  private watchExpiry(): void {
    if (this.expiry) clearTimeout(this.expiry);
    this.expiry = null;
    const failing = [...this.books].filter(([, b]) => b.failedAt !== null);
    if (failing.length === 0 || this.stopped) return;
    const first = Math.min(...failing.map(([, b]) => b.failedAt!));
    this.expiry = setTimeout(() => {
      const now = Date.now();
      const over = failing.filter(([, b]) => b.failedAt !== null && now - b.failedAt >= KEEP_AFTER_FAILURE_MS);
      for (const [, book] of over) book.failedAt = null;
      this.patch(over.map(([id]) => id), { result: null, checkedAt: null, loadingMore: false });
      this.watchExpiry();
    }, first + KEEP_AFTER_FAILURE_MS - Date.now());
  }

  private about(answer: ResultsAnswer): void {
    if (answer.timezone === undefined) return;
    // One answer speaks for its own tiles; the page names every app any of them read.
    const before: Pick<RefresherState, 'sources' | 'moreSources' | 'narrowed'> = this.anew ? { sources: [], moreSources: 0, narrowed: false } : this.state;
    this.anew = false;
    const sources = new Map(before.sources.map((s) => [s.name, s]));
    // By this browser's clock, which may not be the server's.
    const behind = answer.now === undefined ? 0 : Date.now() - answer.now;
    for (const source of answer.sources ?? []) {
      sources.set(source.name, { ...source, lastSyncedAt: source.lastSyncedAt === null ? null : source.lastSyncedAt + behind });
    }
    this.set({
      sources: [...sources.values()],
      moreSources: Math.max(before.moreSources, answer.moreSources ?? 0),
      narrowed: before.narrowed || answer.narrowed === true,
      fixedTimezone: answer.timezoneOf === 'dashboard' ? answer.timezone : null,
    });
  }

  private patch(ids: string[], change: Partial<TileState>, page: Partial<RefresherState> = {}): void {
    const tiles = new Map(this.state.tiles);
    for (const id of ids) tiles.set(id, { ...tiles.get(id)!, ...change });
    this.set({ tiles, ...page });
  }

  private set(change: Partial<RefresherState>): void {
    this.state = { ...this.state, ...change };
    this.listeners.forEach((listener) => listener());
  }
}

/** Without holes: one of them would take the whole page. */
function whole(result: TileResult): TileResult {
  return { ...result, ...(result.groups ? { groups: result.groups.filter(Boolean) } : {}), ...(result.rows ? { rows: result.rows.filter(Boolean) } : {}) };
}

function statusOf(error: unknown): number | undefined {
  return (error as { statusCode?: number } | null | undefined)?.statusCode;
}
