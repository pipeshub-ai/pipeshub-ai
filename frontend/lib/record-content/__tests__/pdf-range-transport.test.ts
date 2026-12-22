import { beforeEach, describe, expect, it, vi } from 'vitest';
import { installMemoryStorage, jwtExpiringIn } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: vi.fn() };
});

// A stand-in for pdf.js's base class: it records what the viewer is given.
vi.mock('pdfjs-dist', () => ({
  PDFDataRangeTransport: class {
    length: number;
    initialData: Uint8Array | null;
    given: Array<{ begin: number; size: number }> = [];
    constructor(length: number, initialData: Uint8Array | null) {
      this.length = length;
      this.initialData = initialData;
    }
    onDataRange(begin: number, chunk: Uint8Array | null) {
      this.given.push({ begin, size: chunk?.length ?? 0 });
    }
  },
}));

const { useAuthStore } = await import('@/lib/store/auth-store');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const {
  fetchRecordRange,
  openRecordRange,
  shouldOpenByRange,
  RECORD_RANGE_CHUNK_BYTES,
  RECORD_RANGE_MAX_SPAN_BYTES,
  RECORD_RANGE_LOADER_OPTIONS,
  RECORD_RANGE_MAX_OUTSTANDING_BYTES,
  RECORD_RANGE_RETRY_DELAY_MS,
  RECORD_RANGE_THRESHOLD_BYTES,
} = await import('../pdf-range-transport');
const { apiClient } = await import('@/lib/api/axios-instance');
type RangeRequest = import('../pdf-range-transport').RangeRequest;
type RangeAnswer = import('../pdf-range-transport').RangeAnswer;

const MIB = 1024 * 1024;
const TOTAL = 200 * MIB;
const ETAG = '"v2-abc"';

/** A server that holds a 200 MB document and answers ranges as the stream route does. */
function server(over: { etag?: string; first?: RangeAnswer; later?: (r: RangeRequest) => RangeAnswer | null } = {}) {
  const requests: RangeRequest[] = [];
  const fetcher = async (r: RangeRequest): Promise<RangeAnswer> => {
    requests.push(r);
    if (requests.length === 1 && over.first) return over.first;
    const custom = requests.length > 1 ? over.later?.(r) : null;
    if (custom) return custom;
    return { status: 206, bytes: new Uint8Array(r.last - r.first + 1), total: TOTAL, etag: over.etag ?? ETAG };
  };
  return { requests, fetcher };
}

/** A viewer's handle, as the stand-in base class above records it. */
type View = {
  given: Array<{ begin: number; size: number }>;
  initialData: Uint8Array;
  requestDataRange(begin: number, end: number): void;
  onDataRange(begin: number, chunk: Uint8Array): void;
  release(): void;
  openedPageShown(): void;
};
const views = new WeakMap<object, View>();
/** A new viewer's handle on the transport. */
const newView = (out: { transport: { forViewer(): unknown } }) => out.transport.forViewer() as View;
/** The handle of the one viewer a test drives (made on first use). */
function view(out: { transport: { forViewer(): unknown } }): View {
  let v = views.get(out.transport);
  if (!v) {
    v = newView(out);
    views.set(out.transport, v);
  }
  return v;
}

const settle = () => new Promise((r) => setTimeout(r, 0));
/** Long enough for a retry scheduled before this call to be made and answered (fake fetchers answer at once). */
const afterRetryPause = () => new Promise((r) => setTimeout(r, RECORD_RANGE_RETRY_DELAY_MS + 20));

describe('RecordRangeSource', () => {
  it('opens with one request for the first 1 MiB and nothing else', async () => {
    const s = server();
    const out = await openRecordRange({ recordId: 'r1', fetcher: s.fetcher });
    expect(out.mode).toBe('range');
    if (out.mode !== 'range') return;
    expect(s.requests).toHaveLength(1);
    expect(out.transport.stats.requests).toBe(1);
    expect([s.requests[0].first, s.requests[0].last, s.requests[0].ifRange]).toEqual([0, RECORD_RANGE_CHUNK_BYTES - 1, null]);
    expect(out.length).toBe(TOTAL);
    expect(view(out).initialData.length).toBe(RECORD_RANGE_CHUNK_BYTES);
    // Each viewer gets its own copy of the first chunk: pdf.js hands it over to its worker.
    // Compared by identity: `not.toBe` would walk both 1 MiB arrays for its deep-equality hint.
    expect(newView(out).initialData.buffer === view(out).initialData.buffer).toBe(false);
    await settle();
    expect(s.requests).toHaveLength(1); // no background fetch
    expect(out.transport.stats.viewedBytes).toBe(RECORD_RANGE_CHUNK_BYTES);
  });

  it('answers a viewer request with one range bound to the version', async () => {
    const s = server();
    const out = await openRecordRange({ recordId: 'r1', fetcher: s.fetcher });
    if (out.mode !== 'range') throw new Error('range mode expected');
    view(out).requestDataRange(50 * MIB, 51 * MIB);
    await settle();
    expect(s.requests).toHaveLength(2);
    expect(s.requests[1]).toMatchObject({ first: 50 * MIB, last: 51 * MIB - 1, ifRange: ETAG });
    expect(view(out).given).toEqual([{ begin: 50 * MIB, size: MIB }]);
    // a range asked for again is answered again: pdf.js waits for one answer per request
    view(out).requestDataRange(50 * MIB, 51 * MIB);
    await settle();
    expect(s.requests).toHaveLength(3);
    expect(view(out).given).toHaveLength(2);
  });

  it('splits a viewer request larger than the server serves into pieces of at most 8 MiB', async () => {
    const s = server();
    const out = await openRecordRange({ recordId: 'r1', fetcher: s.fetcher });
    if (out.mode !== 'range') throw new Error('range mode expected');
    view(out).requestDataRange(10 * MIB, 30 * MIB);
    await settle();
    const spans = s.requests.slice(1).map((r) => r.last - r.first + 1);
    expect(spans).toEqual([RECORD_RANGE_MAX_SPAN_BYTES, RECORD_RANGE_MAX_SPAN_BYTES, 4 * MIB]);
    expect(spans.every((n) => n <= RECORD_RANGE_MAX_SPAN_BYTES)).toBe(true);
    // the viewer is given the whole range once, as pdf.js requires
    expect(view(out).given).toEqual([{ begin: 10 * MIB, size: 20 * MIB }]);
  });

  it('a short answer ends range mode instead of leaving the viewer waiting', async () => {
    const fallback = vi.fn();
    const out = await openRecordRange({
      recordId: 'r1',
      onFallback: fallback,
      fetcher: async (r) => ({
        status: 206,
        bytes: new Uint8Array(r.first === 0 ? r.last + 1 : 10),
        total: TOTAL,
        etag: ETAG,
      }),
    });
    if (out.mode !== 'range') throw new Error('range mode expected');
    view(out).requestDataRange(20 * MIB, 21 * MIB);
    await settle();
    expect(fallback).toHaveBeenCalledWith('whole-body');
    expect(view(out).given).toEqual([]);
  });

  it.each([
    ['a 200 (the server sent the whole body)', { status: 200 } as RangeAnswer, 'whole-body'],
    ['a weak tag', { status: 206, bytes: new Uint8Array(4), total: TOTAL, etag: 'W/"x"' } as RangeAnswer, 'whole-body'],
    ['a 416', { status: 416 } as RangeAnswer, 'whole-body'],
    ['no tag', { status: 206, bytes: new Uint8Array(4), total: TOTAL, etag: null } as RangeAnswer, 'whole-body'],
  ])('the first answer is %s: whole-body mode, no transport', async (_name, first, _reason) => {
    const s = server({ first });
    const out = await openRecordRange({ recordId: 'r1', fetcher: s.fetcher });
    expect(out.mode).toBe('whole');
    expect(s.requests).toHaveLength(1);
  });

  it.each([
    ['an If-Range mismatch (a 200)', { status: 200 } as RangeAnswer, 'changed'],
    ['a refused range (416)', { status: 416 } as RangeAnswer, 'unsatisfiable'],
  ])('%s later ends range mode once and asks for no more (no retry)', async (_name, answer, reason) => {
    const s = server({ later: () => answer });
    const fallback = vi.fn();
    const out = await openRecordRange({ recordId: 'r1', fetcher: s.fetcher, onFallback: fallback });
    if (out.mode !== 'range') throw new Error('range mode expected');
    view(out).requestDataRange(20 * MIB, 21 * MIB);
    await afterRetryPause();
    view(out).requestDataRange(30 * MIB, 31 * MIB);
    await afterRetryPause();
    expect(fallback).toHaveBeenCalledTimes(1);
    expect(fallback).toHaveBeenCalledWith(reason);
    expect(s.requests).toHaveLength(2);
  });

  /** A transport whose range requests after the first fail `failures` times, then are answered. */
  async function failingServer(failures: number) {
    const requests: RangeRequest[] = [];
    const fallback = vi.fn();
    const out = await openRecordRange({
      recordId: 'r1',
      onFallback: fallback,
      fetcher: async (r) => {
        requests.push(r);
        if (requests.length > 1 && requests.length <= 1 + failures) throw new Error('Network Error');
        return { status: 206, bytes: new Uint8Array(r.last - r.first + 1), total: TOTAL, etag: ETAG };
      },
    });
    if (out.mode !== 'range') throw new Error('range mode expected');
    return { out, requests, fallback, given: view(out).given };
  }

  it('a range that fails once is asked for once more after a short pause and handed over; range mode stays on', async () => {
    const { out, requests, fallback, given } = await failingServer(1);
    view(out).requestDataRange(20 * MIB, 21 * MIB);
    await settle();
    expect(requests).toHaveLength(2);
    await afterRetryPause();
    expect(fallback).not.toHaveBeenCalled();
    // The open, the failed try and the retry: exactly 2 requests for the range.
    expect(requests.map((r) => r.first)).toEqual([0, 20 * MIB, 20 * MIB]);
    expect(given).toEqual([{ begin: 20 * MIB, size: MIB }]);
    expect(out.transport.stats.inFlight).toBe(0);
  });

  it('a range that fails twice ends range mode once, and is not asked for a third time', async () => {
    const { out, requests, fallback, given } = await failingServer(2);
    view(out).requestDataRange(20 * MIB, 21 * MIB);
    await afterRetryPause();
    await afterRetryPause();
    expect(fallback).toHaveBeenCalledTimes(1);
    expect(fallback).toHaveBeenCalledWith('whole-body');
    expect(requests).toHaveLength(3);
    expect(given).toEqual([]);
  });

  it('an aborted range is not retried', async () => {
    const requests: RangeRequest[] = [];
    const fallback = vi.fn();
    const out = await openRecordRange({
      recordId: 'r1',
      onFallback: fallback,
      fetcher: async (r) => {
        requests.push(r);
        if (requests.length > 1) {
          await new Promise<void>((_res, rej) => r.signal.addEventListener('abort', () => rej(new Error('canceled')), { once: true }));
        }
        return { status: 206, bytes: new Uint8Array(r.last - r.first + 1), total: TOTAL, etag: ETAG };
      },
    });
    if (out.mode !== 'range') throw new Error('range mode expected');
    view(out).requestDataRange(20 * MIB, 21 * MIB);
    await settle();
    // The viewer goes: its loader releases its handle, which aborts the request.
    view(out).release();
    await afterRetryPause();
    expect(requests).toHaveLength(2);
    expect(fallback).not.toHaveBeenCalled();
  });

  it('a range that fails, then is cut short during the retry pause, is not retried', async () => {
    const { out, requests, fallback } = await failingServer(1);
    view(out).requestDataRange(20 * MIB, 21 * MIB);
    await settle();
    out.transport.destroy();
    await afterRetryPause();
    expect(requests).toHaveLength(2);
    expect(fallback).not.toHaveBeenCalled();
  });

  it('each viewer is answered only for what it asked for', async () => {
    const s = server();
    const out = await openRecordRange({ recordId: 'r1', fetcher: s.fetcher });
    if (out.mode !== 'range') throw new Error('range mode expected');
    const a = newView(out);
    const b = newView(out);
    a.requestDataRange(20 * MIB, 21 * MIB);
    b.requestDataRange(30 * MIB, 31 * MIB);
    await settle();
    expect(a.given).toEqual([{ begin: 20 * MIB, size: MIB }]);
    expect(b.given).toEqual([{ begin: 30 * MIB, size: MIB }]);
  });

  it.each([
    ['a 5xx', Object.assign(new Error('Request failed with status code 500'), { statusCode: 500 })],
    ['a network error', new Error('Network Error')],
    ['a timeout', Object.assign(new Error('timeout of 30000ms exceeded'), { code: 'ECONNABORTED' })],
  ])('%s on the first request, twice in a row, opens the whole file instead of failing', async (_name, failure) => {
    let calls = 0;
    const out = await openRecordRange({
      recordId: 'r1',
      fetcher: async () => {
        calls += 1;
        throw failure;
      },
    });
    expect(out).toEqual({ mode: 'whole' });
    expect(calls).toBe(2);
  });

  it('a first request that fails once is asked for once more and opens range mode', async () => {
    const s = server();
    let failed = false;
    const fallback = vi.fn();
    const out = await openRecordRange({
      recordId: 'r1',
      onFallback: fallback,
      fetcher: async (r) => {
        if (!failed) {
          failed = true;
          s.requests.push(r);
          throw new Error('Network Error');
        }
        return s.fetcher(r);
      },
    });
    expect(out.mode).toBe('range');
    expect(s.requests.map((r) => [r.first, r.last, r.ifRange])).toEqual([
      [0, RECORD_RANGE_CHUNK_BYTES - 1, null],
      [0, RECORD_RANGE_CHUNK_BYTES - 1, null],
    ]);
    // Both tries are counted.
    if (out.mode === 'range') expect(out.transport.stats.requests).toBe(2);
    expect(fallback).not.toHaveBeenCalled();
  });

  it.each([
    ['before the failure', true],
    ['during the retry pause', false],
  ])('a first request that fails after the caller gave up (%s) is not retried', async (_name, before) => {
    let gone = before;
    let calls = 0;
    const out = await openRecordRange({
      recordId: 'r1',
      cancelled: () => gone,
      fetcher: async () => {
        calls += 1;
        setTimeout(() => (gone = true), 0);
        throw new Error('Network Error');
      },
    });
    expect(out).toEqual({ mode: 'whole' });
    expect(calls).toBe(1);
  });

  it.each([
    ['a 200 (the server sent the whole body)', { status: 200 } as RangeAnswer],
    ['a 416', { status: 416 } as RangeAnswer],
  ])('a first answer that is %s is not retried', async (_name, first) => {
    const s = server({ first });
    expect(await openRecordRange({ recordId: 'r1', fetcher: s.fetcher })).toEqual({ mode: 'whole' });
    await afterRetryPause();
    expect(s.requests).toHaveLength(1);
  });

  it('a viewer that throws when given bytes ends range mode instead of leaving the page waiting', async () => {
    const s = server();
    const fallback = vi.fn();
    const out = await openRecordRange({ recordId: 'r1', fetcher: s.fetcher, onFallback: fallback });
    if (out.mode !== 'range') throw new Error('range mode expected');
    view(out).onDataRange = () => {
      throw new Error('pdf.js: unexpected range');
    };
    view(out).requestDataRange(20 * MIB, 21 * MIB);
    await settle();
    expect(fallback).toHaveBeenCalledWith('whole-body');
  });

  it('a viewer released with a range in flight: the range is aborted, its answer dropped, range mode stays on', async () => {
    let release: (() => void) | undefined;
    const fallback = vi.fn();
    let n = 0;
    const signals: AbortSignal[] = [];
    const out = await openRecordRange({
      recordId: 'r1',
      onFallback: fallback,
      fetcher: async (r) => {
        signals.push(r.signal);
        if (++n === 2) await new Promise<void>((res) => (release = res));
        if (r.signal.aborted) throw new Error('aborted');
        return { status: 206, bytes: new Uint8Array(r.last - r.first + 1), total: TOTAL, etag: ETAG };
      },
    });
    if (out.mode !== 'range') throw new Error('range mode expected');
    const a = newView(out);
    a.requestDataRange(20 * MIB, 21 * MIB);
    await settle();
    const b = newView(out); // the fullscreen viewer
    a.release();
    expect(signals[1].aborted).toBe(true);
    release?.();
    await settle();
    expect(a.given).toEqual([]);
    expect(b.given).toEqual([]);
    expect(fallback).not.toHaveBeenCalled();
    // The new viewer's own request is answered.
    b.requestDataRange(30 * MIB, 31 * MIB);
    await settle();
    expect(b.given).toEqual([{ begin: 30 * MIB, size: MIB }]);
    // A released handle asks for nothing more.
    a.requestDataRange(40 * MIB, 41 * MIB);
    await settle();
    expect(signals).toHaveLength(3);
  });

  it('destroy aborts a range request that is waiting for an answer', async () => {
    let seen: AbortSignal | undefined;
    let n = 0;
    const out = await openRecordRange({
      recordId: 'r1',
      fetcher: async (r) => {
        if (++n === 2) {
          seen = r.signal;
          return await new Promise<RangeAnswer>(() => undefined);
        }
        return { status: 206, bytes: new Uint8Array(r.last - r.first + 1), total: TOTAL, etag: ETAG };
      },
    });
    if (out.mode !== 'range') throw new Error('range mode expected');
    view(out).requestDataRange(20 * MIB, 21 * MIB);
    await settle();
    expect(seen?.aborted).toBe(false);
    out.transport.destroy();
    expect(seen?.aborted).toBe(true);
  });

  it('destroy stops later requests', async () => {
    const s = server();
    const out = await openRecordRange({ recordId: 'r1', fetcher: s.fetcher });
    if (out.mode !== 'range') throw new Error('range mode expected');
    out.transport.destroy();
    view(out).requestDataRange(20 * MIB, 21 * MIB);
    await settle();
    expect(s.requests).toHaveLength(1);
    expect(s.requests[0].signal.aborted).toBe(true);
  });
});

describe('when a record is opened by range', () => {
  it('only a PDF over 32 MiB is', () => {
    const big = 40 * MIB;
    expect(shouldOpenByRange({ mimeType: 'application/pdf', sizeInBytes: big })).toBe(true);
    expect(shouldOpenByRange({ recordName: 'a.PDF', sizeInBytes: big })).toBe(true);
    expect(shouldOpenByRange({ mimeType: 'application/pdf', sizeInBytes: RECORD_RANGE_THRESHOLD_BYTES })).toBe(false);
    expect(shouldOpenByRange({ mimeType: 'application/pdf' })).toBe(false);
    expect(shouldOpenByRange({ mimeType: 'image/png', sizeInBytes: big })).toBe(false);
  });

  it('asks pdf.js for no background fetch, no streaming and 1 MiB chunks', () => {
    expect(RECORD_RANGE_LOADER_OPTIONS).toEqual({ disableAutoFetch: true, disableStream: true, rangeChunkSize: MIB });
  });
});

describe('fetchRecordRange (through apiClient)', () => {
  beforeEach(() => {
    useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { orgId: 'o1', userId: 'u1' }), refreshToken: 'r' });
  });
  const path = '/api/v1/knowledgeBase/stream/record/r1';
  const request = (over: Partial<RangeRequest> = {}): RangeRequest => ({
    recordId: 'r1',
    first: 0,
    last: 1023,
    ifRange: null,
    signal: new AbortController().signal,
    ...over,
  });

  it('sends Range, If-Range and the content-open header, and reads the length and tag of a 206', async () => {
    const api = fakeApi({
      [`GET ${path}`]: {
        status: 206,
        data: new ArrayBuffer(1024),
        headers: { 'content-range': `bytes 0-1023/${TOTAL}`, etag: ETAG },
      },
    });
    const out = await fetchRecordRange(request({ ifRange: ETAG }));
    expect(out).toMatchObject({ status: 206, total: TOTAL, etag: ETAG });
    const headers = api.sent[0].config.headers;
    expect([headers['Range'], headers['If-Range'], headers['X-Record-Content-Open']]).toEqual(['bytes=0-1023', ETAG, '1']);
    // A kept OCR text layer is answered whole, which ends range mode for the whole-body load.
    expect(api.sent[0].config.params).toEqual({ textLayer: 'true' });
    // A range is at most 8 MiB: it keeps apiClient's total time cap, whose failure feeds retry-then-fallback.
    expect(api.sent[0].config.timeout).toBe(apiClient.defaults.timeout);
  });

  it('a 416 is an answer, not a failure', async () => {
    fakeApi({ [`GET ${path}`]: { status: 416, headers: { 'content-range': `bytes */${TOTAL}` } } });
    expect(await fetchRecordRange(request())).toEqual({ status: 416 });
  });

  it('a 200 is reported as the whole body', async () => {
    fakeApi({ [`GET ${path}`]: { status: 200, data: new ArrayBuffer(8) } });
    expect(await fetchRecordRange(request())).toEqual({ status: 200 });
  });

  it('a failure is an error, not an answer', async () => {
    fakeApi({ [`GET ${path}`]: { status: 500 } });
    await expect(fetchRecordRange(request())).rejects.toBeTruthy();
  });
});

describe('RecordRangeSource counters and viewer hand-over', () => {
  it('fetchedBytes counts bytes a remounted viewer asks for again; viewedBytes does not', async () => {
    const s = server();
    const out = await openRecordRange({ recordId: 'r1', fetcher: s.fetcher });
    if (out.mode !== 'range') throw new Error('range mode expected');
    newView(out).requestDataRange(20 * MIB, 21 * MIB);
    await settle();
    newView(out).requestDataRange(20 * MIB, 21 * MIB);
    await settle();
    expect(out.transport.stats.viewedBytes).toBe(2 * MIB);
    expect(out.transport.stats.fetchedBytes).toBe(3 * MIB);
  });

  it.each([
    ['answered', 'ok'],
    ['failed', 'throw'],
    ['aborted by destroy', 'hang'],
  ])('inFlight is 1 while a range runs and 0 once it is %s', async (_name, mode) => {
    let release: (() => void) | undefined;
    let n = 0;
    const out = await openRecordRange({
      recordId: 'r1',
      fetcher: async (r) => {
        if (++n === 2) {
          await new Promise<void>((res, rej) => {
            release = res;
            r.signal.addEventListener('abort', () => rej(new Error('aborted')), { once: true });
          });
          if (mode === 'throw') throw new Error('network');
        }
        return { status: 206, bytes: new Uint8Array(r.last - r.first + 1), total: TOTAL, etag: ETAG };
      },
    });
    if (out.mode !== 'range') throw new Error('range mode expected');
    expect(out.transport.stats.inFlight).toBe(0);
    view(out).requestDataRange(20 * MIB, 21 * MIB);
    await settle();
    expect(out.transport.stats.inFlight).toBe(1);
    if (mode === 'hang') out.transport.destroy();
    else release?.();
    await settle();
    expect(out.transport.stats.inFlight).toBe(0);
  });

  /** A transport whose range requests after the first wait for `release()`. */
  async function heldServer() {
    const releases: Array<() => void> = [];
    const fallback = vi.fn();
    let n = 0;
    const out = await openRecordRange({
      recordId: 'r1',
      onFallback: fallback,
      fetcher: async (r) => {
        if (++n > 1) await new Promise<void>((res) => releases.push(res));
        if (r.signal.aborted) throw new Error('aborted');
        return { status: 206, bytes: new Uint8Array(r.last - r.first + 1), total: TOTAL, etag: ETAG };
      },
    });
    if (out.mode !== 'range') throw new Error('range mode expected');
    /** What pdf.js does with an answer for a stream whose readers a teardown cancelled. */
    const gone = (v: View) => {
      v.onDataRange = () => {
        throw new Error('_onReceiveData - no `PDFDataTransportStreamRangeReader` instance found.');
      };
    };
    const release = async () => {
      for (const r of releases.splice(0)) r();
      await settle();
    };
    return { out, fallback, gone, release };
  }

  it("a released viewer's range answered later is dropped, even where pdf.js would throw, and range mode stays on", async () => {
    const { out, fallback, gone, release } = await heldServer();
    const a = newView(out);
    a.requestDataRange(20 * MIB, 21 * MIB);
    await settle();
    a.release();
    gone(a);
    await release();
    expect(fallback).not.toHaveBeenCalled();
    // The next viewer is served.
    const b = newView(out);
    b.requestDataRange(30 * MIB, 31 * MIB);
    await release();
    expect(b.given).toEqual([{ begin: 30 * MIB, size: MIB }]);
    expect(fallback).not.toHaveBeenCalled();
  });

  it('a viewer still shown that cannot take its answer ends range mode', async () => {
    const { out, fallback, gone, release } = await heldServer();
    const a = newView(out);
    a.release();
    const b = newView(out);
    b.requestDataRange(20 * MIB, 21 * MIB);
    await settle();
    gone(b);
    await release();
    expect(fallback).toHaveBeenCalledWith('whole-body');
  });

  it("releasing an older viewer leaves the requests of the viewer that took over alone", async () => {
    const s = server();
    const out = await openRecordRange({ recordId: 'r1', fetcher: s.fetcher });
    if (out.mode !== 'range') throw new Error('range mode expected');
    const a = newView(out);
    const b = newView(out);
    b.requestDataRange(30 * MIB, 31 * MIB);
    a.release(); // the docked viewer goes after the fullscreen one asked
    await settle();
    expect(s.requests[1].signal.aborted).toBe(false);
    expect(b.given).toEqual([{ begin: 30 * MIB, size: MIB }]);
  });

  /** A transport whose range requests after the first fail after `ms`, unless aborted first. */
  async function slowFailingServer(ms: number) {
    const requests: RangeRequest[] = [];
    const fallback = vi.fn();
    const out = await openRecordRange({
      recordId: 'r1',
      onFallback: fallback,
      fetcher: async (r) => {
        requests.push(r);
        if (requests.length === 1) return { status: 206, bytes: new Uint8Array(MIB), total: TOTAL, etag: ETAG };
        await new Promise((res) => setTimeout(res, ms));
        throw new Error(r.signal.aborted ? 'canceled' : 'Network Error');
      },
    });
    if (out.mode !== 'range') throw new Error('range mode expected');
    return { out, requests, fallback };
  }

  it('a viewer released with a range in flight and none after it: the range is aborted, its failure is not retried and does not end range mode', async () => {
    const { out, requests, fallback } = await slowFailingServer(10);
    const a = newView(out); // the docked viewer
    // A request of three spans (20 MiB): only the first is started before the viewer goes.
    a.requestDataRange(20 * MIB, 40 * MIB);
    a.release(); // a tab switch: the loader releases the handle, and no viewer follows yet
    expect(requests[1].signal.aborted).toBe(true);
    await afterRetryPause();
    expect(requests).toHaveLength(2);
    expect(fallback).not.toHaveBeenCalled();
    expect(out.transport.stats.inFlight).toBe(0);
  });

  it("a viewer still shown whose range fails twice ends range mode, while an older viewer is released", async () => {
    // Its page would otherwise wait for good; the whole record opens instead.
    const { out, requests, fallback } = await slowFailingServer(10);
    const a = newView(out);
    const b = newView(out); // the fullscreen viewer
    b.requestDataRange(20 * MIB, 21 * MIB);
    a.release();
    expect(requests[1].signal.aborted).toBe(false);
    await afterRetryPause();
    await afterRetryPause();
    expect(requests).toHaveLength(3);
    expect(fallback).toHaveBeenCalledTimes(1);
    expect(fallback).toHaveBeenCalledWith('whole-body');
  });
});

describe('the cap on bytes one viewer waits on at once', () => {
  /** A source whose range requests after the first are held until aborted; `held` are their signals. */
  async function holdingServer(total = TOTAL) {
    const held: AbortSignal[] = [];
    const fallback = vi.fn();
    const out = await openRecordRange({
      recordId: 'r1',
      onFallback: fallback,
      fetcher: async (r) => {
        if (r.first === 0) return { status: 206, bytes: new Uint8Array(r.last + 1), total, etag: ETAG };
        held.push(r.signal);
        return await new Promise<RangeAnswer>((_res, rej) => r.signal.addEventListener('abort', () => rej(new Error('canceled')), { once: true }));
      },
    });
    if (out.mode !== 'range') throw new Error('range mode expected');
    return { out, held, fallback };
  }

  it('a viewer that asks for more than 64 MiB at once ends range mode once, before fetching past the cap', async () => {
    const { out, held, fallback } = await holdingServer();
    const v = newView(out);
    for (let k = 1; k <= 80; k++) v.requestDataRange(k * MIB, (k + 1) * MIB);
    expect(fallback).toHaveBeenCalledTimes(1);
    expect(fallback).toHaveBeenCalledWith('whole-body');
    expect(held).toHaveLength(64);
    expect(held.every((s) => s.aborted)).toBe(true);
    await settle();
    expect(fallback).toHaveBeenCalledTimes(1);
    expect(RECORD_RANGE_MAX_OUTSTANDING_BYTES).toBe(64 * MIB);
  });

  it('one request larger than the cap ends range mode without fetching it', async () => {
    const { out, held, fallback } = await holdingServer();
    newView(out).requestDataRange(MIB, 100 * MIB);
    expect(fallback).toHaveBeenCalledTimes(1);
    expect(fallback).toHaveBeenCalledWith('whole-body');
    expect(held).toHaveLength(0);
  });

  it('answers lower the count: 100 one-MiB requests one after another stay in range mode', async () => {
    const s = server();
    const fallback = vi.fn();
    const out = await openRecordRange({ recordId: 'r1', fetcher: s.fetcher, onFallback: fallback });
    if (out.mode !== 'range') throw new Error('range mode expected');
    const v = newView(out);
    for (let k = 1; k <= 100; k++) {
      v.requestDataRange(k * MIB, (k + 1) * MIB);
      await settle();
    }
    // Exactly the cap is allowed only when nothing else is counted.
    v.requestDataRange(120 * MIB, 184 * MIB);
    await settle();
    expect(fallback).not.toHaveBeenCalled();
    expect(s.requests).toHaveLength(1 + 100 + 8);
  });

  it('a request that fails, then is answered by its retry, is counted once and let go when the retry answers', async () => {
    const requests: RangeRequest[] = [];
    const tries = new Map<number, number>();
    const fallback = vi.fn();
    const out = await openRecordRange({
      recordId: 'r1',
      onFallback: fallback,
      fetcher: async (r) => {
        requests.push(r);
        const n = (tries.get(r.first) ?? 0) + 1;
        tries.set(r.first, n);
        if (r.first !== 0 && n === 1) throw new Error('Network Error');
        return { status: 206, bytes: new Uint8Array(r.last - r.first + 1), total: TOTAL, etag: ETAG };
      },
    });
    if (out.mode !== 'range') throw new Error('range mode expected');
    const v = newView(out);
    vi.useFakeTimers();
    try {
      for (let k = 1; k <= 100; k++) {
        v.requestDataRange(k * MIB, (k + 1) * MIB);
        await vi.advanceTimersByTimeAsync(RECORD_RANGE_RETRY_DELAY_MS + 1);
      }
    } finally {
      vi.useRealTimers();
    }
    expect(v.given).toHaveLength(100);
    expect(fallback).not.toHaveBeenCalled();
    expect(requests).toHaveLength(1 + 200);
  });

  it("a released viewer's requests never end range mode and fetch nothing", async () => {
    const { out, held, fallback } = await holdingServer();
    const a = newView(out);
    a.release();
    for (let k = 1; k <= 80; k++) a.requestDataRange(k * MIB, (k + 1) * MIB);
    await settle();
    expect(fallback).not.toHaveBeenCalled();
    expect(held).toHaveLength(0);
  });

  it('after the opened page is drawn, a viewer waiting on far more than 64 MiB (a fast scroll) stays in range mode and every range is fetched', async () => {
    const { out, held, fallback } = await holdingServer();
    const v = newView(out);
    v.openedPageShown();
    for (let k = 1; k <= 150; k++) v.requestDataRange(k * MIB, (k + 1) * MIB);
    await settle();
    expect(fallback).not.toHaveBeenCalled();
    expect(held).toHaveLength(150);
    expect(held.some((s) => s.aborted)).toBe(false);
  });

  it('a new viewer of the same record starts with the cap on, though an earlier one drew its opened page', async () => {
    const { out, held, fallback } = await holdingServer();
    const a = newView(out);
    a.openedPageShown();
    for (let k = 1; k <= 80; k++) a.requestDataRange(k * MIB, (k + 1) * MIB);
    await settle();
    expect(fallback).not.toHaveBeenCalled();
    const b = newView(out);
    for (let k = 1; k <= 80; k++) b.requestDataRange((k + 100) * MIB, (k + 101) * MIB);
    expect(fallback).toHaveBeenCalledTimes(1);
    expect(fallback).toHaveBeenCalledWith('whole-body');
    expect(held).toHaveLength(80 + 64);
  });

  describe('a file under 128 MiB: the cap is half the file', () => {
    // An encrypted PDF whose cross-reference table is at its end: pdf.js asks for every chunk at once to open it.
    const SMALL = 57 * MIB;

    it('every chunk asked at once before the first draw ends range mode once, before fetching half the file', async () => {
      const { out, held, fallback } = await holdingServer(SMALL);
      const v = newView(out);
      for (let k = 1; k < 57; k++) v.requestDataRange(k * MIB, (k + 1) * MIB);
      expect(fallback).toHaveBeenCalledTimes(1);
      expect(fallback).toHaveBeenCalledWith('whole-body');
      expect(held).toHaveLength(28); // 28.5 MiB is half: the 29th ask passes it and is not fetched
      expect(held.every((s) => s.aborted)).toBe(true);
      await settle();
      expect(fallback).toHaveBeenCalledTimes(1);
    });

    it('a normal first draw (the last chunk, then a few MiB at once) stays in range mode', async () => {
      const { out, held, fallback } = await holdingServer(SMALL);
      const v = newView(out);
      v.requestDataRange(56 * MIB, SMALL);
      for (let k = 1; k <= 6; k++) v.requestDataRange(k * MIB, (k + 1) * MIB);
      v.requestDataRange(20 * MIB, 28 * MIB);
      await settle();
      expect(fallback).not.toHaveBeenCalled();
      expect(held.some((s) => s.aborted)).toBe(false);
    });

    it('warming the other cited pages after the first draw asks for most of the file and stays in range mode', async () => {
      const { out, held, fallback } = await holdingServer(SMALL);
      const v = newView(out);
      v.openedPageShown();
      for (let k = 1; k < 57; k++) v.requestDataRange(k * MIB, (k + 1) * MIB);
      await settle();
      expect(fallback).not.toHaveBeenCalled();
      expect(held).toHaveLength(56);
      expect(held.some((s) => s.aborted)).toBe(false);
    });
  });

  it('a 200 MiB file keeps the 64 MiB cap: 60 MiB at once before the first draw stays in range mode', async () => {
    const { out, held, fallback } = await holdingServer();
    const v = newView(out);
    for (let k = 1; k <= 60; k++) v.requestDataRange(k * MIB, (k + 1) * MIB);
    await settle();
    expect(fallback).not.toHaveBeenCalled();
    expect(held).toHaveLength(60);
  });

  it('the cap is per viewer: two viewers each waiting on 40 MiB stay in range mode', async () => {
    const { out, held, fallback } = await holdingServer();
    const a = newView(out);
    const b = newView(out);
    for (let k = 1; k <= 40; k++) {
      a.requestDataRange(k * MIB, (k + 1) * MIB);
      b.requestDataRange((k + 100) * MIB, (k + 101) * MIB);
    }
    await settle();
    expect(fallback).not.toHaveBeenCalled();
    expect(held).toHaveLength(80);
  });
});
