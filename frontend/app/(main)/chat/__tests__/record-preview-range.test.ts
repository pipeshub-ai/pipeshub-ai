/**
 * A large PDF opened from a chat citation is read by byte ranges, as on the record page: no whole-body request,
 * the preview holds the range transport, and replacing or closing the preview destroys it. Anything but a partial
 * first answer opens the whole record through the content cache.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { installMemoryStorage, jwtExpiringIn } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { ...auth, logoutAndRedirect: vi.fn() };
});

type Viewer = { requestDataRange(b: number, e: number): void };
type Source = { destroy(): void; forViewer(): Viewer };

/** Every record opened by ranges, in order. */
const created = vi.hoisted(() => [] as Source[]);

// A stand-in for pdf.js's base class (jsdom cannot load pdf.js).
vi.mock('pdfjs-dist', () => ({
  PDFDataRangeTransport: class {
    length: number;
    initialData: Uint8Array | null;
    constructor(length: number, initialData: Uint8Array | null) {
      this.length = length;
      this.initialData = initialData;
    }
    onDataRange() {}
  },
}));

vi.mock('@/lib/record-content/pdf-range-transport', async (importOriginal) => {
  const real = await importOriginal<typeof import('@/lib/record-content/pdf-range-transport')>();
  return {
    ...real,
    openRecordRange: async (...args: Parameters<typeof real.openRecordRange>) => {
      const out = await real.openRecordRange(...args);
      if (out.mode === 'range') created.push(out.transport);
      return out;
    },
  };
});

const MIB = 1024 * 1024;
const details = vi.hoisted(() => ({ size: 0 }));
vi.mock('@/knowledge-base/api', () => ({
  KnowledgeBaseApi: {
    getRecordDetailsForOpen: vi.fn(async (recordId: string) => ({
      details: {
        record: { id: recordId, recordName: `${recordId}.pdf`, recordType: 'FILE', mimeType: 'application/pdf', origin: 'UPLOAD', sizeInBytes: details.size },
      },
      grant: null,
    })),
  },
}));

const { useAuthStore } = await import('@/lib/store/auth-store');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { useChatStore } = await import('@/chat/store');
const { clearRecordContent } = await import('@/lib/record-content');
const { useFeatureFlagsStore } = await import('@/lib/store/feature-flags-store');
const { openRecordPreview } = await import('../record-preview');
const { KnowledgeBaseApi } = await import('@/knowledge-base/api');
const { mintGrant } = await import('@/lib/record-content/grant');

type Reply = { status: number; data?: unknown; headers?: Record<string, string> };

/**
 * The stream route of a document of `size` bytes: a partial answer to a range, the whole body otherwise.
 * `gate` holds the first range's answer until it resolves (`control.firstRangeHeld` turns true once the request has
 * reached it); `laterRanges = 'whole'` answers later ranges whole.
 */
function streamRoute(size: number, firstRange: 'partial' | 'whole' = 'partial', gate?: Promise<void>) {
  const ranges: string[] = [];
  let whole = 0;
  const control = { laterRanges: 'partial' as 'partial' | 'whole', firstRangeHeld: false };
  const route = async (config: { headers?: Record<string, unknown> }): Promise<Reply> => {
    const range = config.headers?.Range as string | undefined;
    if (range && ranges.length === 0 && gate) {
      control.firstRangeHeld = true;
      await gate;
    }
    const partial = ranges.length === 0 ? firstRange === 'partial' : control.laterRanges === 'partial';
    if (range && partial) {
      ranges.push(range);
      const [, a, b] = /bytes=(\d+)-(\d+)/.exec(range) ?? [];
      const first = Number(a);
      const last = Math.min(Number(b), size - 1);
      return {
        status: 206,
        data: new ArrayBuffer(last - first + 1),
        headers: { 'content-range': `bytes ${first}-${last}/${size}`, etag: '"v1"' },
      };
    }
    if (range) ranges.push(range);
    whole += 1;
    return { status: 200, data: new Blob(['%PDF-1.7'], { type: 'application/pdf' }), headers: { etag: '"v1"' } };
  };
  return { route, ranges, whole: () => whole, control };
}

function deferred() {
  let resolve!: () => void;
  const promise = new Promise<void>((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

type Shown = { id: string; url: string; rangeSource?: Source; initialPage?: number; initialCitationId?: string; jumpSeq?: number; isLoading?: boolean } | null;
const shown = () => useChatStore.getState().previewFile as Shown;

beforeEach(() => {
  useChatStore.setState({ previewFile: null, previewMode: 'sidebar' });
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { orgId: 'o1', userId: 'u1' }), refreshToken: 'r' });
  URL.createObjectURL = vi.fn(() => 'blob:p/1');
  URL.revokeObjectURL = vi.fn();
  created.length = 0;
  useFeatureFlagsStore.setState({ flags: {} } as Partial<ReturnType<typeof useFeatureFlagsStore.getState>>);
  clearRecordContent();
});

const open = (recordId: string) =>
  openRecordPreview({ recordId, recordName: `${recordId}.pdf`, mimeType: 'application/pdf', initialPage: 7 });

describe('a large PDF opened from a chat citation', () => {
  it('is read by ranges: the preview holds a transport and no whole-body request is made', async () => {
    details.size = 200 * MIB;
    const s = streamRoute(details.size);
    fakeApi({ 'GET /api/v1/knowledgeBase/stream/record/big': s.route });

    await open('big');

    const file = useChatStore.getState().previewFile as { rangeSource?: { length: number }; url: string; blob?: Blob } | null;
    expect(s.whole()).toBe(0);
    expect(s.ranges.length).toBeGreaterThan(0);
    expect(file?.rangeSource?.length).toBe(200 * MIB);
    expect(file?.url).toBe('');
    expect(file?.blob).toBeUndefined();
    expect(file?.initialPage).toBe(7);
  });

  it('destroys the transport when the preview is replaced, and when it is closed', async () => {
    details.size = 200 * MIB;
    const a = streamRoute(details.size);
    const b = streamRoute(details.size);
    fakeApi({ 'GET /api/v1/knowledgeBase/stream/record/a': a.route, 'GET /api/v1/knowledgeBase/stream/record/b': b.route });

    await open('a');
    const first = (useChatStore.getState().previewFile as { rangeSource?: { destroy(): void } }).rangeSource!;
    const destroyFirst = vi.spyOn(first, 'destroy');
    await open('b');
    expect(destroyFirst).toHaveBeenCalledTimes(1);

    const second = (useChatStore.getState().previewFile as { rangeSource?: { destroy(): void } }).rangeSource!;
    const destroySecond = vi.spyOn(second, 'destroy');
    useChatStore.getState().clearPreview();
    expect(destroySecond).toHaveBeenCalledTimes(1);
  });

  it('opens the whole record when the first range is answered whole', async () => {
    details.size = 200 * MIB;
    const s = streamRoute(details.size, 'whole');
    fakeApi({ 'GET /api/v1/knowledgeBase/stream/record/old': s.route });

    await open('old');

    const file = useChatStore.getState().previewFile as { rangeSource?: unknown; url: string } | null;
    expect(s.ranges.length).toBe(1);
    expect(s.whole()).toBe(2);
    expect(file?.rangeSource).toBeUndefined();
    expect(file?.url).toBe('blob:p/1');
  });

  /** The stream route of a document whose first `failures` range requests fail with a 503. */
  function flakyStreamRoute(failures: number) {
    const s = streamRoute(details.size);
    let failed = 0;
    const route = async (config: { headers?: Record<string, unknown> }): Promise<Reply> => {
      if (config.headers?.Range && failed < failures) {
        failed += 1;
        return { status: 503, data: { error: 'busy' } };
      }
      return s.route(config);
    };
    return { ...s, route, failed: () => failed };
  }

  it('a first range that fails once is asked for again and the preview reads by ranges, with no whole-file fetch', async () => {
    details.size = 200 * MIB;
    const s = flakyStreamRoute(1);
    fakeApi({ 'GET /api/v1/knowledgeBase/stream/record/flaky': s.route });

    await open('flaky');

    const file = shown();
    expect(s.failed()).toBe(1);
    expect(s.whole()).toBe(0);
    expect(file?.rangeSource).toBeDefined();
    expect(file?.url).toBe('');
  });

  it('closing while a first range that will fail is in flight: no retry and no whole-file fetch', async () => {
    details.size = 200 * MIB;
    const gate = deferred();
    let rangeCalls = 0;
    let whole = 0;
    fakeApi({
      'GET /api/v1/knowledgeBase/stream/record/gone': async (config: { headers?: Record<string, unknown> }): Promise<Reply> => {
        if (config.headers?.Range) {
          rangeCalls += 1;
          await gate.promise;
          return { status: 503, data: { error: 'busy' } };
        }
        whole += 1;
        return { status: 200, data: new Blob(['%PDF-1.7'], { type: 'application/pdf' }) };
      },
    });

    const opening = open('gone');
    await vi.waitFor(() => expect(rangeCalls).toBe(1));
    useChatStore.getState().clearPreview();
    gate.resolve();
    await opening;

    expect(rangeCalls).toBe(1);
    expect(whole).toBe(0);
    expect(useChatStore.getState().previewFile).toBeNull();
  });

  it('a first range that fails twice opens the whole record as before', async () => {
    details.size = 200 * MIB;
    const s = flakyStreamRoute(2);
    fakeApi({ 'GET /api/v1/knowledgeBase/stream/record/down': s.route });

    await open('down');

    const file = shown();
    expect(s.failed()).toBe(2);
    expect(s.whole()).toBeGreaterThan(0);
    expect(file?.rangeSource).toBeUndefined();
    expect(file?.url).toBe('blob:p/1');
  });
});

describe('a small PDF opened from a chat citation', () => {
  it('closed while its whole-file load runs, stays closed when the load lands', async () => {
    details.size = 1 * MIB;
    const gate = deferred();
    let started = false;
    fakeApi({
      'GET /api/v1/knowledgeBase/stream/record/small': async (): Promise<Reply> => {
        started = true;
        await gate.promise;
        return { status: 200, data: new Blob(['%PDF-1.7'], { type: 'application/pdf' }), headers: { etag: '"v1"' } };
      },
    });
    const opening = open('small');
    await vi.waitFor(() => expect(started).toBe(true));
    useChatStore.getState().clearPreview();
    gate.resolve();
    await opening;
    expect(useChatStore.getState().previewFile).toBeNull();
  });

  it('closed during the details call, fetches nothing', async () => {
    details.size = 1 * MIB;
    const s = streamRoute(details.size);
    fakeApi({ 'GET /api/v1/knowledgeBase/stream/record/small': s.route });
    const gate = deferred();
    const getDetails = vi.mocked(KnowledgeBaseApi.getRecordDetailsForOpen);
    const real = getDetails.getMockImplementation()!;
    getDetails.mockImplementationOnce(async (...args) => {
      await gate.promise;
      return real(...args);
    });

    const opening = open('small');
    await vi.waitFor(() => expect(useChatStore.getState().previewFile?.isLoading).toBe(true));
    useChatStore.getState().clearPreview();
    gate.resolve();
    await opening;

    expect(useChatStore.getState().previewFile).toBeNull();
    expect(s.whole()).toBe(0);
  });

  it('is fetched whole, with no range request', async () => {
    details.size = 1 * MIB;
    const s = streamRoute(details.size);
    fakeApi({ 'GET /api/v1/knowledgeBase/stream/record/small': s.route });

    await open('small');

    const file = useChatStore.getState().previewFile as { rangeSource?: unknown; url: string } | null;
    expect(s.ranges).toEqual([]);
    expect(s.whole()).toBe(1);
    expect(file?.rangeSource).toBeUndefined();
    expect(file?.url).toBe('blob:p/1');
  });
});

describe('the life of a range-read citation preview', () => {
  const openAt = (recordId: string, initialPage: number, initialCitationId: string) =>
    openRecordPreview({ recordId, recordName: `${recordId}.pdf`, mimeType: 'application/pdf', initialPage, initialCitationId });

  it('moving to another citation of the same record makes no request and keeps the transport', async () => {
    details.size = 200 * MIB;
    const s = streamRoute(details.size);
    fakeApi({ 'GET /api/v1/knowledgeBase/stream/record/big': s.route });
    await openAt('big', 7, 'c7');
    const before = shown();
    const requests = s.ranges.length;

    await openAt('big', 120, 'c120');

    expect(s.ranges.length).toBe(requests);
    expect(shown()?.rangeSource).toBe(before?.rangeSource);
    expect(shown()?.initialPage).toBe(120);
    expect(shown()?.jumpSeq).toBe((before?.jumpSeq ?? 0) + 1);
  });

  it('a citation clicked while the first range is in flight is where the preview lands', async () => {
    details.size = 200 * MIB;
    const gate = deferred();
    const s = streamRoute(details.size, 'partial', gate.promise);
    fakeApi({ 'GET /api/v1/knowledgeBase/stream/record/big': s.route });
    const opening = openAt('big', 7, 'c7');
    await vi.waitFor(() => expect(s.control.firstRangeHeld).toBe(true));
    await openAt('big', 42, 'c42');
    expect(s.ranges).toHaveLength(0);
    gate.resolve();
    await opening;

    expect(shown()?.rangeSource).toBeDefined();
    expect(shown()?.initialPage).toBe(42);
    expect(shown()?.initialCitationId).toBe('c42');
  });

  it('another record opened while the first range is in flight: the late transport is destroyed', async () => {
    details.size = 200 * MIB;
    const gate = deferred();
    const a = streamRoute(details.size, 'partial', gate.promise);
    const b = streamRoute(details.size);
    fakeApi({ 'GET /api/v1/knowledgeBase/stream/record/a': a.route, 'GET /api/v1/knowledgeBase/stream/record/b': b.route });

    const openingA = open('a');
    await vi.waitFor(() => expect(useChatStore.getState().previewFile?.isLoading).toBe(true));
    await new Promise((r) => setTimeout(r, 0));
    await open('b');
    const shownB = shown();
    gate.resolve();
    await openingA;

    expect(shown()).toBe(shownB);
    expect(created).toHaveLength(2);
    const lateA = created[1];
    expect(lateA).not.toBe(shownB?.rangeSource);
    // Destroyed: it asks for nothing more.
    lateA.forViewer().requestDataRange(5 * MIB, 6 * MIB);
    await new Promise((r) => setTimeout(r, 20));
    expect(a.ranges).toHaveLength(1);
    expect(a.whole()).toBe(0);
  });

  it('closing while the first range is in flight destroys the transport and keeps the preview closed', async () => {
    details.size = 200 * MIB;
    const gate = deferred();
    const s = streamRoute(details.size, 'partial', gate.promise);
    fakeApi({ 'GET /api/v1/knowledgeBase/stream/record/big': s.route });

    const opening = open('big');
    await vi.waitFor(() => expect(useChatStore.getState().previewFile?.isLoading).toBe(true));
    await new Promise((r) => setTimeout(r, 0));
    useChatStore.getState().clearPreview();
    gate.resolve();
    await opening;

    expect(useChatStore.getState().previewFile).toBeNull();
    expect(s.whole()).toBe(0);
    expect(created).toHaveLength(1);
    created[0].forViewer().requestDataRange(5 * MIB, 6 * MIB);
    await new Promise((r) => setTimeout(r, 20));
    expect(s.ranges).toHaveLength(1);
  });

  it('range mode ending mid-document opens the record whole at the citation shown now, and lets the transport go', async () => {
    details.size = 200 * MIB;
    const s = streamRoute(details.size);
    fakeApi({ 'GET /api/v1/knowledgeBase/stream/record/big': s.route });
    await openAt('big', 7, 'c7');
    await openAt('big', 120, 'c120');
    const transport = shown()!.rangeSource!;
    const destroy = vi.spyOn(transport, 'destroy');

    s.control.laterRanges = 'whole';
    transport.forViewer().requestDataRange(50 * MIB, 51 * MIB);

    await vi.waitFor(() => expect(shown()?.url).toBe('blob:p/1'));
    expect(shown()?.rangeSource).toBeUndefined();
    expect(shown()?.initialPage).toBe(120);
    expect(shown()?.initialCitationId).toBe('c120');
    expect(destroy).toHaveBeenCalled();
    expect(s.whole()).toBe(2);
  });

  it('range mode ending while the preview is fullscreen opens the record whole and stays fullscreen', async () => {
    details.size = 200 * MIB;
    const s = streamRoute(details.size);
    fakeApi({ 'GET /api/v1/knowledgeBase/stream/record/big': s.route });
    await openAt('big', 7, 'c7');
    useChatStore.getState().setPreviewMode('fullscreen');
    const transport = shown()!.rangeSource!;

    s.control.laterRanges = 'whole';
    transport.forViewer().requestDataRange(50 * MIB, 51 * MIB);

    await vi.waitFor(() => expect(shown()?.url).toBe('blob:p/1'));
    expect(useChatStore.getState().previewMode).toBe('fullscreen');
  });

  it('a citation with no file type clicked while the whole-file fallback loads only moves where it lands', async () => {
    details.size = 200 * MIB;
    const s = streamRoute(details.size);
    const hold = deferred();
    let wholeHeld = false;
    fakeApi({
      'GET /api/v1/knowledgeBase/stream/record/big': async (config: { headers?: Record<string, unknown> }) => {
        if (!config.headers?.Range && s.ranges.length > 0) {
          wholeHeld = true;
          await hold.promise;
        }
        return s.route(config);
      },
    });
    // Citation data can carry neither a MIME type nor an extension.
    const untyped = (initialPage: number, initialCitationId: string) =>
      openRecordPreview({ recordId: 'big', recordName: 'big', initialPage, initialCitationId });
    await untyped(7, 'c7');
    useChatStore.getState().setPreviewMode('fullscreen');
    const transport = shown()!.rangeSource!;
    s.control.laterRanges = 'whole';
    transport.forViewer().requestDataRange(50 * MIB, 51 * MIB);
    await vi.waitFor(() => expect(wholeHeld).toBe(true));
    const ranges = s.ranges.length;

    await untyped(120, 'c120');
    hold.resolve();

    await vi.waitFor(() => expect(shown()?.url).toBe('blob:p/1'));
    expect(shown()?.initialPage).toBe(120);
    expect(shown()?.initialCitationId).toBe('c120');
    expect(useChatStore.getState().previewMode).toBe('fullscreen');
    expect(s.ranges.length).toBe(ranges);
    expect(created).toHaveLength(1);
  });

  it('closing during the details call fetches nothing', async () => {
    details.size = 200 * MIB;
    const s = streamRoute(details.size);
    fakeApi({ 'GET /api/v1/knowledgeBase/stream/record/big': s.route });
    const gate = deferred();
    const getDetails = vi.mocked(KnowledgeBaseApi.getRecordDetailsForOpen);
    const real = getDetails.getMockImplementation()!;
    getDetails.mockImplementationOnce(async (...args) => {
      await gate.promise;
      return real(...args);
    });

    const opening = open('big');
    await vi.waitFor(() => expect(useChatStore.getState().previewFile?.isLoading).toBe(true));
    useChatStore.getState().clearPreview();
    gate.resolve();
    await opening;

    expect(useChatStore.getState().previewFile).toBeNull();
    expect(s.ranges).toEqual([]);
    expect(s.whole()).toBe(0);
    expect(created).toHaveLength(0);
  });

  it('range mode ending for a transport the preview no longer shows changes nothing', async () => {
    details.size = 200 * MIB;
    const s = streamRoute(details.size);
    fakeApi({ 'GET /api/v1/knowledgeBase/stream/record/big': s.route });
    await open('big');
    const transport = shown()!.rangeSource!;
    // Another loader put its own file in the preview without letting the transport go.
    const other = { id: 'other', name: 'other.txt', url: 'blob:other', type: 'text/plain' };
    useChatStore.setState({ previewFile: other } as Partial<ReturnType<typeof useChatStore.getState>>);

    s.control.laterRanges = 'whole';
    transport.forViewer().requestDataRange(50 * MIB, 51 * MIB);
    await new Promise((r) => setTimeout(r, 20));

    expect(useChatStore.getState().previewFile).toBe(other);
    expect(s.whole()).toBe(1);
  });

  it('closing during the whole-file load that follows range mode leaves the load, so the cache aborts it', async () => {
    details.size = 200 * MIB;
    const s = streamRoute(details.size);
    const gate = deferred();
    let wholeSignal: AbortSignal | undefined;
    fakeApi({
      'GET /api/v1/knowledgeBase/stream/record/big': async (config): Promise<Reply> => {
        if (config.headers?.Range) return s.route(config);
        wholeSignal = config.signal as AbortSignal;
        // 70 MiB have come: more than the cache keeps for a load nobody waits for.
        config.onDownloadProgress?.({ loaded: 70 * MIB, event: { target: { status: 200, getResponseHeader: () => '"v1"' } } } as never);
        await gate.promise;
        return { status: 200, data: new Blob(['%PDF-1.7'], { type: 'application/pdf' }), headers: { etag: '"v1"' } };
      },
    });
    await openAt('big', 7, 'c7');
    s.control.laterRanges = 'whole';
    shown()!.rangeSource!.forViewer().requestDataRange(50 * MIB, 51 * MIB);
    await vi.waitFor(() => expect(wholeSignal).toBeDefined());
    expect(wholeSignal!.aborted).toBe(false);

    useChatStore.getState().clearPreview();

    expect(wholeSignal!.aborted).toBe(true);
    gate.resolve();
    await new Promise((r) => setTimeout(r, 20));
    expect(useChatStore.getState().previewFile).toBeNull();
  });

  it.each([
    [
      'refuses the record',
      async () => {
        throw new Error('forbidden');
      },
    ],
    [
      'says it cannot be drawn',
      async () => ({
        details: { record: { id: 'big', recordName: 'big.pdf', mimeType: 'application/pdf', sizeInBytes: details.size, previewRenderable: false } },
        grant: null,
      }),
    ],
  ])('closed while the whole-file fallback asks for details again, stays closed when the details call %s', async (_, answer) => {
    details.size = 200 * MIB;
    const s = streamRoute(details.size);
    fakeApi({ 'GET /api/v1/knowledgeBase/stream/record/big': s.route });
    await openAt('big', 7, 'c7');
    const gate = deferred();
    let asked = false;
    vi.mocked(KnowledgeBaseApi.getRecordDetailsForOpen).mockImplementationOnce(async () => {
      asked = true;
      await gate.promise;
      return (await answer()) as never;
    });
    s.control.laterRanges = 'whole';
    shown()!.rangeSource!.forViewer().requestDataRange(50 * MIB, 51 * MIB);
    await vi.waitFor(() => expect(asked).toBe(true));

    useChatStore.getState().clearPreview();
    gate.resolve();
    await new Promise((r) => setTimeout(r, 20));

    expect(useChatStore.getState().previewFile).toBeNull();
    // Only the range answered whole: no whole-file fetch either.
    expect(s.whole()).toBe(1);
  });

  it('with the record preview cache turned off, a large PDF is fetched whole', async () => {
    useFeatureFlagsStore.setState({ flags: { ENABLE_RECORD_PREVIEW_CACHE: false } } as Partial<ReturnType<typeof useFeatureFlagsStore.getState>>);
    details.size = 200 * MIB;
    const s = streamRoute(details.size);
    fakeApi({ 'GET /api/v1/knowledgeBase/stream/record/big': s.route });

    await open('big');

    expect(s.ranges).toEqual([]);
    expect(s.whole()).toBe(1);
    expect(shown()?.rangeSource).toBeUndefined();
  });
});

describe('a large connector PDF the cache already holds', () => {
  /** The next details answer: a connector record at revision `rev`, with a grant for that revision. */
  function connectorDetailsOnce(rev: string) {
    vi.mocked(KnowledgeBaseApi.getRecordDetailsForOpen).mockImplementationOnce(async (recordId: string) => ({
      details: {
        record: {
          id: recordId,
          recordName: `${recordId}.pdf`,
          recordType: 'FILE',
          mimeType: 'application/pdf',
          origin: 'CONNECTOR',
          externalRevisionId: rev,
          sizeInBytes: details.size,
        },
      },
      grant: mintGrant(recordId, `${rev}|`, 'o1|u1'),
    }) as never);
  }

  /** Opens `conn` once, whole (its first range is answered whole), so the cache keeps it, then closes the preview. */
  async function openWholeAndClose() {
    details.size = 40 * MIB;
    const s = streamRoute(details.size, 'whole');
    fakeApi({ 'GET /api/v1/knowledgeBase/stream/record/conn': s.route });
    connectorDetailsOnce('rev1');
    await open('conn');
    expect(shown()?.url).toBe('blob:p/1');
    useChatStore.getState().clearPreview();
    return s;
  }

  it('reopened with a fresh grant for the same revision is shown from the cache, with no request', async () => {
    const s = await openWholeAndClose();
    const before = { ranges: s.ranges.length, whole: s.whole() };

    connectorDetailsOnce('rev1');
    await open('conn');

    expect(s.ranges.length).toBe(before.ranges);
    expect(s.whole()).toBe(before.whole);
    expect(shown()?.rangeSource).toBeUndefined();
    expect(shown()?.url).toBe('blob:p/1');
  });

  it('reopened at another revision is read by ranges', async () => {
    const s = await openWholeAndClose();
    const before = { ranges: s.ranges.length, whole: s.whole() };

    connectorDetailsOnce('rev2');
    await open('conn');

    expect(s.ranges.length).toBeGreaterThan(before.ranges);
    expect(s.whole()).toBe(before.whole);
    expect(shown()?.rangeSource).toBeDefined();
  });
});
