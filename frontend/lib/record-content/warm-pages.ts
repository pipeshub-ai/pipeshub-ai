/**
 * Fetching the bytes of chosen pages of a PDF opened by ranges before the user asks for them (the other pages a
 * chat answer cites), so a jump to one draws without waiting on the network.
 *
 * pdf.js keeps every chunk it has fetched for as long as the document lives, so building a page's operator list once
 * (`getOperatorList`: content streams, fonts, images) is enough; the later render needs only CPU. Pages are warmed
 * one at a time, each after an idle moment with no range request running, so a page the viewer asks for (the clicked
 * one, a scroll) waits behind at most one warm page.
 *
 * The fetched bytes live in each viewer's document (its own worker), so the pages warmed are kept per document: a
 * viewer remounted on the same record (the preview moving to fullscreen and back) warms the cited pages again. The
 * page and byte budget belongs to the record's transport (not a viewer's handle), so all its viewers together never
 * spend more than one budget.
 */
import type { PDFDocumentProxy, PDFPageProxy } from 'pdfjs-dist';
import type { RecordRangeStats } from './pdf-range-transport';

const WARM_MAX_PAGES = 10;
const WARM_BUDGET_BYTES = 16 * 1024 * 1024;
const IDLE_DELAY_MS = 200;
const IDLE_TIMEOUT_MS = 2000;

interface Spent {
  bytes: number;
  /** The distinct pages warmed by any viewer: the page cap counts a page once, however often it is warmed. */
  pages: Set<number>;
}

const spentByTransport = new WeakMap<object, Spent>();
const warmedByDoc = new WeakMap<object, Set<number>>();

export interface WarmOptions {
  signal: AbortSignal;
  /** False keeps a page's decoded data, for a page the viewer is drawing or showing. */
  canCleanUp?: (pageNumber: number) => boolean;
  maxPages?: number;
  budgetBytes?: number;
  /** Resolves at an idle moment, or at once when the signal aborts. */
  idle?: (signal: AbortSignal) => Promise<void>;
}

/** A short pause, then the browser's next idle period (a timer where there is no `requestIdleCallback`). */
export function whenIdle(signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal.aborted) return resolve();
    let idleId: number | null = null;
    const finish = () => {
      clearTimeout(timer);
      if (idleId !== null) cancelIdleCallback(idleId);
      signal.removeEventListener('abort', finish);
      resolve();
    };
    const timer = setTimeout(() => {
      if (typeof requestIdleCallback === 'function') idleId = requestIdleCallback(finish, { timeout: IDLE_TIMEOUT_MS });
      else finish();
    }, IDLE_DELAY_MS);
    signal.addEventListener('abort', finish, { once: true });
  });
}

function untilAborted<T>(promise: Promise<T>, signal: AbortSignal): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => reject(new Error('aborted'));
    if (signal.aborted) return onAbort();
    signal.addEventListener('abort', onAbort, { once: true });
    promise.then(resolve, reject).finally(() => signal.removeEventListener('abort', onAbort));
  });
}

/**
 * Warms `pages` of `doc` that this document has not warmed yet, in the order given, within the transport's page and
 * byte budget. Settles quietly when the signal aborts or the document goes away; returns how many pages were warmed
 * by this call.
 */
export async function warmPages(
  doc: Pick<PDFDocumentProxy, 'numPages' | 'getPage'>,
  transport: { readonly stats: Pick<RecordRangeStats, 'fetchedBytes' | 'inFlight'> },
  pages: number[],
  options: WarmOptions,
): Promise<number> {
  const {
    signal,
    canCleanUp = () => true,
    maxPages = WARM_MAX_PAGES,
    budgetBytes = WARM_BUDGET_BYTES,
    idle = whenIdle,
  } = options;
  let spent = spentByTransport.get(transport);
  if (!spent) {
    spent = { bytes: 0, pages: new Set() };
    spentByTransport.set(transport, spent);
  }
  let done = warmedByDoc.get(doc);
  if (!done) {
    done = new Set();
    warmedByDoc.set(doc, done);
  }
  const { stats } = transport;
  const targets = [...new Set(pages)].filter((n) => Number.isInteger(n) && n >= 1 && n <= doc.numPages);
  let warmed = 0;
  for (const n of targets) {
    if (done.has(n) || (!spent.pages.has(n) && spent.pages.size >= maxPages)) continue;
    do {
      await idle(signal);
    } while (!signal.aborted && stats.inFlight > 0);
    if (signal.aborted || spent.bytes >= budgetBytes) break;
    done.add(n);
    // shortcut: bytes are counted while this page is awaited, so a scroll at the same moment is counted too; the
    // budget is checked between pages, so one large page can pass it; a page cut short is charged when it is cut, so
    // its ranges still in flight are not (at most one page per cut). A per-request tag would be exact if it matters.
    const before = stats.fetchedBytes;
    let page: PDFPageProxy | undefined;
    try {
      page = await untilAborted(doc.getPage(n), signal);
      await untilAborted(page.getOperatorList(), signal);
      // The operator list and decoded images stay on the main thread until cleanup; the fetched bytes stay in the worker.
      if (canCleanUp(n)) page.cleanup();
      spent.pages.add(n);
      warmed += 1;
    } catch {
      // Cut short (a closed preview, new cited pages): a later warm-up of this document may warm it. The abort does
      // not stop the operator list, so ask for cleanup now; pdf.js runs it once the list completes.
      if (page && canCleanUp(n)) page.cleanup();
      done.delete(n);
      break;
    } finally {
      spent.bytes += stats.fetchedBytes - before;
    }
  }
  return warmed;
}
