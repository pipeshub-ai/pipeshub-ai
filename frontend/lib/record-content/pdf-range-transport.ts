/**
 * Loading a large PDF by byte ranges, for pdf.js (`getDocument({ range })`).
 *
 * pdf.js asks for the byte ranges a page needs; each is one `Range` request to the stream route, bound to the
 * version the first answer named (`If-Range`). Nothing else is fetched: the viewer is told to turn off its
 * background fetch and its streaming, so a 200 MB document costs the pages the user looks at.
 *
 * pdf.js 4.x waits for exactly one `onDataRange(begin, chunk)` per `requestDataRange(begin, end)` and asserts on any
 * further call for a `begin` it no longer waits on. A request larger than the span the server answers is therefore
 * fetched in spans and handed over once, whole.
 *
 * A record opened by ranges is one source (`RecordRangeSource`); every viewer of it (the docked panel, then the
 * fullscreen one) reads through its own handle (`forViewer()`), which its loader releases when the viewer goes. A
 * released handle's answers and failures are dropped, so only a viewer still shown can end range mode. pdf.js cannot
 * tell the transport which viewer went away: it never finishes a teardown while a page waits on a range.
 *
 * Whole-body mode is the way out: a server that does not answer 206 (an old server, a connector record, a flag
 * that is off), a range it refuses (416), a document that changed (the answer to `If-Range` is a 200) or a request
 * that fails twice in a row (a 5xx, the network, a timeout) ends range mode, and the owner opens the whole record
 * through the content cache instead. So does a viewer that asks for more than 64 MiB, or more than half the file, at
 * once before the page it opened at is drawn: that is pdf.js reading most of the file to open it (a flat page tree
 * whose page dictionaries are spread through it, one shared `/Resources`, or an encrypted file whose cross-reference
 * table is at its end), which is slower by 1 MiB ranges than as one download. After that page is drawn, a fast scroll
 * asks for as much, and is left to ranges. Only a failure of that whole-file load is shown as an error.
 */
import type { PDFDataRangeTransport } from 'pdfjs-dist';
import { apiClient } from '@/lib/api/axios-instance';
import {
  RECORD_RANGE_CHUNK_BYTES,
  RECORD_RANGE_MAX_OUTSTANDING_BYTES,
  RECORD_RANGE_MAX_SPAN_BYTES,
  RECORD_RANGE_THRESHOLD_BYTES,
} from './range-options';

export {
  RECORD_RANGE_CHUNK_BYTES,
  RECORD_RANGE_LOADER_OPTIONS,
  RECORD_RANGE_MAX_OUTSTANDING_BYTES,
  RECORD_RANGE_MAX_SPAN_BYTES,
  RECORD_RANGE_THRESHOLD_BYTES,
} from './range-options';

const STREAM_PATH = '/api/v1/knowledgeBase/stream/record';

export type RangeAnswer =
  | { status: 206; bytes: Uint8Array; total: number | null; etag: string | null }
  /** The server did not answer with a partial response: the whole body, a refusal of the range, or a changed document. */
  | { status: 200 | 416 };

export interface RangeRequest {
  recordId: string;
  /** Inclusive first and last byte. */
  first: number;
  last: number;
  /** The strong tag of the version this document is read at; null on the first request. */
  ifRange: string | null;
  signal: AbortSignal;
}

export type RangeFetcher = (request: RangeRequest) => Promise<RangeAnswer>;

/** One `Range` request through `apiClient` (base URL, token refresh, request ids and timeouts apply). */
export const fetchRecordRange: RangeFetcher = async ({ recordId, first, last, ifRange, signal }) => {
  const controller = new AbortController();
  signal.addEventListener('abort', () => controller.abort(), { once: true });
  let wholeBody = false;
  const response = await apiClient.get<ArrayBuffer>(`${STREAM_PATH}/${encodeURIComponent(recordId)}`, {
    responseType: 'arraybuffer',
    // A PDF with a kept OCR text layer is answered whole (200), which hands it to the whole-body load.
    params: { textLayer: 'true' },
    headers: {
      Range: `bytes=${first}-${last}`,
      'X-Record-Content-Open': '1',
      ...(ifRange ? { 'If-Range': ifRange } : {}),
    },
    signal: controller.signal,
    suppressErrorToast: true,
    validateStatus: (s) => (s >= 200 && s < 300) || s === 416,
    // A 200 is the whole body: stop reading it as soon as its status is known.
    onDownloadProgress: (event) => {
      const status = (event.event as { target?: XMLHttpRequest } | undefined)?.target?.status;
      if (status === 200 && !wholeBody) {
        wholeBody = true;
        controller.abort();
      }
    },
  }).catch((error: unknown) => {
    if (wholeBody) return null;
    throw error;
  });
  if (response === null) return { status: 200 };
  if (response.status === 416) return { status: 416 };
  if (response.status !== 206) return { status: 200 };
  const contentRange = String(response.headers?.['content-range'] ?? '');
  const total = /\/(\d+)$/.exec(contentRange)?.[1];
  const etag = (response.headers?.etag as string | undefined) ?? null;
  return { status: 206, bytes: new Uint8Array(response.data), total: total ? Number(total) : null, etag };
};

export interface RecordRangeStats {
  /** Range requests made, the first included. */
  requests: number;
  /** Bytes of the document the viewer has been given. */
  viewedBytes: number;
  /** Bytes answered with a partial response, counted again when a remounted viewer asks for them again. */
  fetchedBytes: number;
  /** Range requests running now. */
  inFlight: number;
}

export interface RecordRangeOptions {
  recordId: string;
  fetcher?: RangeFetcher;
  /**
   * Called once when range mode ends, and the owner opens the whole record: a changed document (`'changed'`), a
   * refused range (`'unsatisfiable'`), or `'whole-body'` for a whole body, a short answer, a request that failed twice
   * in a row, a viewer that could not take an answer, or a viewer that waits on more than 64 MiB (or half the file)
   * at once before its opened page is drawn (`openedPageShown`).
   */
  onFallback?: (reason: 'whole-body' | 'unsatisfiable' | 'changed') => void;
  /** The viewer was given more bytes: the pinned size of a range document is what has been viewed. */
  onProgress?: (viewedBytes: number) => void;
  /** True once the caller no longer wants the record (a preview closed, a page left): a failed first request is not retried. */
  cancelled?: () => boolean;
}

/** One viewer's way into a record read by ranges: the transport its pdf.js document reads through. */
export interface RecordRangeHandle extends PDFDataRangeTransport {
  /** The viewer is gone: its requests are aborted, and whatever comes back for it is dropped. */
  release(): void;
  /**
   * The page the viewer opened at has been drawn. Until then, waiting on more than 64 MiB (or half the file) at once
   * ends range mode (pdf.js reading most of the file to open it); from now on it does not (a fast scroll to the end
   * asks for as much).
   */
  openedPageShown(): void;
}

/** A record opened by ranges, shared by the viewers that show it in turn. */
export interface RecordRangeSource {
  readonly length: number;
  readonly stats: RecordRangeStats;
  /** A handle for one viewer's document; its loader releases it when the viewer goes. */
  forViewer(): RecordRangeHandle;
  /** Stops every request of every viewer. Each viewer's own document is destroyed by its loader. */
  destroy(): void;
}

export type RangeOpen = { mode: 'range'; transport: RecordRangeSource; etag: string; length: number } | { mode: 'whole' };

type TransportClass = new (length: number, initialData: Uint8Array | null) => PDFDataRangeTransport;

/** Merges `[begin, end)` into a sorted list of disjoint intervals. */
function addInterval(intervals: Array<[number, number]>, begin: number, end: number): void {
  intervals.push([begin, end]);
  intervals.sort((a, b) => a[0] - b[0]);
  const merged: Array<[number, number]> = [];
  for (const [b, e] of intervals) {
    const last = merged[merged.length - 1];
    if (last && b <= last[1]) last[1] = Math.max(last[1], e);
    else merged.push([b, e]);
  }
  intervals.splice(0, intervals.length, ...merged);
}

function concat(pieces: Uint8Array[], size: number): Uint8Array {
  const out = new Uint8Array(size);
  let at = 0;
  for (const piece of pieces) {
    out.set(piece, at);
    at += piece.length;
  }
  return out;
}

/** The pause before the one retry of a failed range request. */
export const RECORD_RANGE_RETRY_DELAY_MS = 250;

/**
 * Runs `attempt`, and once more after a short pause when it fails (a network blip, one 5xx), so one bad answer does
 * not cost a whole-file download. A request cut short (aborted, or range mode already over) is not retried.
 */
async function withOneRetry<T>(attempt: () => Promise<T>, cutShort: () => boolean): Promise<T> {
  try {
    return await attempt();
  } catch (error) {
    if (cutShort()) throw error;
    await new Promise((resolve) => setTimeout(resolve, RECORD_RANGE_RETRY_DELAY_MS));
    if (cutShort()) throw error;
    return attempt();
  }
}

/**
 * Opens a record by ranges: asks for the first chunk and learns the document's length and version from the answer.
 * Returns whole-body mode when the server does not answer with a partial response; the caller then opens the
 * record through the content cache.
 */
export async function openRecordRange(options: RecordRangeOptions): Promise<RangeOpen> {
  const { recordId, fetcher = fetchRecordRange, onFallback, onProgress, cancelled = () => false } = options;
  const controller = new AbortController();
  let first: RangeAnswer;
  let openingRequests = 0;
  try {
    first = await withOneRetry(() => {
      openingRequests += 1;
      return fetcher({ recordId, first: 0, last: RECORD_RANGE_CHUNK_BYTES - 1, ifRange: null, signal: controller.signal });
    }, cancelled);
  } catch {
    // Ranges are an optimisation: whatever went wrong, the whole-file load decides whether the record opens.
    return { mode: 'whole' };
  }
  if (first.status !== 206 || first.total === null || first.etag === null || first.etag.startsWith('W/')) {
    // No usable partial answer: a weak or missing tag cannot pin later ranges to this version.
    return { mode: 'whole' };
  }
  const etag = first.etag;
  const total = first.total;
  const initialData = first.bytes;
  const { PDFDataRangeTransport: Base } = (await import('pdfjs-dist')) as { PDFDataRangeTransport: TransportClass };
  const stats: RecordRangeStats = { requests: openingRequests, viewedBytes: first.bytes.length, fetchedBytes: first.bytes.length, inFlight: 0 };
  const have: Array<[number, number]> = [[0, first.bytes.length]];
  // Asks waiting at once are mostly not fetched yet, so falling back costs little; past half the file, 1 MiB ranges
  // (measured ~1.7x slower per byte than one download) lose to the whole file. Under 128 MiB, half comes before 64 MiB.
  const maxOutstanding = Math.min(RECORD_RANGE_MAX_OUTSTANDING_BYTES, total / 2);
  let ended = false;

  const end = (reason: 'whole-body' | 'unsatisfiable' | 'changed'): void => {
    if (ended) return;
    ended = true;
    controller.abort();
    onFallback?.(reason);
  };

  /**
   * Fetches `[begin, endExclusive)` for one viewer and hands it over once, whole. Only a viewer still shown (its
   * signal not aborted) can end range mode; for a released one everything is dropped.
   */
  const fetchRange = async (handle: Handle, begin: number, endExclusive: number, signal: AbortSignal): Promise<void> => {
    const cutShort = () => ended || signal.aborted;
    const pieces: Uint8Array[] = [];
    for (let from = begin; from < endExclusive && !cutShort(); ) {
      const to = Math.min(from + RECORD_RANGE_MAX_SPAN_BYTES, endExclusive);
      let answer: RangeAnswer;
      try {
        answer = await withOneRetry(async () => {
          stats.requests += 1;
          stats.inFlight += 1;
          try {
            return await fetcher({ recordId, first: from, last: to - 1, ifRange: etag, signal });
          } finally {
            stats.inFlight -= 1;
          }
        }, cutShort);
      } catch {
        if (!cutShort()) end('whole-body');
        return;
      }
      if (answer.status === 206) stats.fetchedBytes += answer.bytes.length;
      if (cutShort()) return;
      if (answer.status === 416) return end('unsatisfiable');
      if (answer.status !== 206) return end(answer.status === 200 ? 'changed' : 'whole-body');
      // A short answer would leave pdf.js waiting for the rest: treat it as a failure of range mode.
      if (answer.bytes.length !== to - from) return end('whole-body');
      pieces.push(answer.bytes);
      from = to;
    }
    if (cutShort() || pieces.length === 0) return;
    const whole = pieces.length === 1 ? pieces[0] : concat(pieces, endExclusive - begin);
    addInterval(have, begin, endExclusive);
    stats.viewedBytes = have.reduce((n, [b, e]) => n + (e - b), 0);
    try {
      handle.onDataRange(begin, whole);
    } catch {
      // The viewer that asked cannot take the answer it waits for: reading by ranges cannot go on for it.
      if (!cutShort()) end('whole-body');
      return;
    }
    onProgress?.(stats.viewedBytes);
  };

  class Handle extends Base implements RecordRangeHandle {
    private readonly viewer = new AbortController();
    private readonly onEnd = () => this.release();
    /** Bytes this viewer asked for that are not answered yet. */
    private outstanding = 0;
    private limitOutstanding = true;

    constructor() {
      // A copy each: pdf.js hands the first chunk's buffer over to its worker, which leaves it empty here.
      super(total, initialData.slice());
      if (controller.signal.aborted) this.viewer.abort();
      else controller.signal.addEventListener('abort', this.onEnd, { once: true });
    }

    requestDataRange(begin: number, endExclusive: number): void {
      if (this.viewer.signal.aborted) return;
      const to = Math.min(endExclusive, total);
      this.outstanding += to - begin;
      // While opening, pdf.js asks at once for every page dictionary of a flat page tree, or every image one shared
      // /Resources names: reading most of the file by 1 MiB ranges is slower than one whole download. Once the opened
      // page is drawn, as much outstanding is a fast scroll: falling back then would blank the view and lose its place.
      if (this.limitOutstanding && this.outstanding > maxOutstanding) return end('whole-body');
      void fetchRange(this, begin, to, this.viewer.signal).finally(() => {
        // Once, after the hand-over: a range asked for inside onDataRange still counts this one (one request over, harmless).
        this.outstanding -= to - begin;
      });
    }

    openedPageShown(): void {
      this.limitOutstanding = false;
    }

    release(): void {
      // Unhooked so a released handle (and its copy of the first chunk) is not kept until the record closes.
      controller.signal.removeEventListener('abort', this.onEnd);
      this.viewer.abort();
    }
  }

  const transport: RecordRangeSource = {
    length: total,
    stats,
    forViewer: () => new Handle(),
    destroy: () => {
      ended = true;
      controller.abort();
    },
  };
  onProgress?.(stats.viewedBytes);
  return { mode: 'range', transport, etag, length: total };
}

/** Whether a record of this type and size is opened by ranges. */
export function shouldOpenByRange(record: { mimeType?: string | null; recordName?: string | null; sizeInBytes?: number | null }): boolean {
  const size = record.sizeInBytes ?? 0;
  if (size <= RECORD_RANGE_THRESHOLD_BYTES) return false;
  const mime = (record.mimeType ?? '').toLowerCase();
  return mime === 'application/pdf' || (!mime && /\.pdf$/i.test(record.recordName ?? ''));
}
