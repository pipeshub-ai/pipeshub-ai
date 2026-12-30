// @vitest-environment node
/**
 * One record handed from one viewer to the next, as the chat preview does when the user switches the docked panel's
 * tab or moves between the docked panel and fullscreen. Each viewer reads through its own handle and lets it go the
 * moment it closes, as OwnedPdfLoader does. pdf.js never finishes the teardown of a document whose page waits on a
 * range, so nothing may wait for pdf.js: an answer or a failure for a viewer that is gone must not end range mode.
 */
import { describe, expect, it, vi } from 'vitest';

vi.mock('@/lib/api/axios-instance', () => ({ apiClient: {} }));
vi.mock('pdfjs-dist', async () => await vi.importActual('pdfjs-dist/legacy/build/pdf.mjs'));

const pdfjs = (await import('pdfjs-dist/legacy/build/pdf.mjs')) as typeof import('pdfjs-dist');
const { openRecordRange, RECORD_RANGE_LOADER_OPTIONS, RECORD_RANGE_RETRY_DELAY_MS } = await import('../pdf-range-transport');
const { buildPagedPdf } = await import('./paged-pdf');
type RangeRequest = import('../pdf-range-transport').RangeRequest;
type RangeAnswer = import('../pdf-range-transport').RangeAnswer;
type Transport = import('../pdf-range-transport').RecordRangeSource;

const MIB = 1024 * 1024;
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

function withTimeout<T>(p: Promise<T>, ms: number): Promise<T | 'timeout'> {
  return Promise.race([p, new Promise<'timeout'>((r) => setTimeout(() => r('timeout'), ms))]);
}

/**
 * One viewer, as OwnedPdfLoader runs it: a document read through its own handle. Closing releases the handle at once,
 * then starts the document's teardown without waiting for it.
 */
function openViewer(transport: Transport) {
  const handle = transport.forViewer();
  const task = pdfjs.getDocument({
    range: handle,
    length: transport.length,
    ...RECORD_RANGE_LOADER_OPTIONS,
    isEvalSupported: false,
    disableFontFace: true,
  } as Parameters<typeof pdfjs.getDocument>[0]);
  task.promise.catch(() => undefined);
  return {
    task,
    close: () => {
      handle.release();
      return task.destroy();
    },
  };
}

/**
 * A 3-page record (2 MiB a page) whose ranges, while held, wait for the test. `settlesOnAbort: false` models an answer
 * or a failure that was already on its way when the request was aborted.
 */
async function heldRecord({ settlesOnAbort = true } = {}) {
  const pdf = buildPagedPdf(3, 2 * MIB);
  let holding = false;
  const held: Array<{ signal: AbortSignal; answer: () => void; fail: () => void }> = [];
  const requests: RangeRequest[] = [];
  const fetcher = async (r: RangeRequest): Promise<RangeAnswer> => {
    requests.push(r);
    const answer = (): RangeAnswer => ({
      status: 206,
      bytes: pdf.slice(r.first, Math.min(r.last, pdf.length - 1) + 1),
      total: pdf.length,
      etag: '"v1"',
    });
    if (!holding) return answer();
    return await new Promise<RangeAnswer>((resolve, reject) => {
      held.push({ signal: r.signal, answer: () => resolve(answer()), fail: () => reject(new Error('Network Error')) });
      if (settlesOnAbort) r.signal.addEventListener('abort', () => reject(new Error('canceled')), { once: true });
    });
  };
  const fallback = vi.fn();
  const out = await openRecordRange({ recordId: 'r1', fetcher, onFallback: fallback });
  if (out.mode !== 'range') throw new Error('range mode expected');
  const waitForHeld = async () => {
    for (let i = 0; i < 100 && held.length === 0; i++) await sleep(20);
    expect(held.length, 'a range in flight').toBeGreaterThan(0);
  };
  return { transport: out.transport, fallback, held, requests, hold: (on: boolean) => (holding = on), waitForHeld };
}

/** Viewer A has the document open and asks for page 2, whose range is held. */
async function viewerAWaitingOnPage2(record: Awaited<ReturnType<typeof heldRecord>>) {
  const a = openViewer(record.transport);
  const docA = await withTimeout(a.task.promise, 10_000);
  if (docA === 'timeout') throw new Error('A did not open');
  record.hold(true);
  docA
    .getPage(2)
    .then((p) => p.getOperatorList())
    .catch(() => undefined);
  await record.waitForHeld();
  return a;
}

/** The next viewer opens the record and draws page 2 by ranges. */
async function nextViewerDrawsPage2(transport: Transport) {
  const b = openViewer(transport);
  const docB = await withTimeout(b.task.promise, 10_000);
  if (docB === 'timeout') throw new Error('the next viewer did not open');
  expect(await withTimeout(docB.getPage(2).then((p) => p.getOperatorList()), 10_000)).not.toBe('timeout');
  await b.close();
}

describe('handing a record from a viewer that goes to the next (real pdf.js)', () => {
  it('an answer that lands after the first document is gone and before the next viewer opens does not end range mode', async () => {
    const record = await heldRecord();
    // The first viewer is still opening the document (its cross-reference table is being read) when it goes away.
    record.hold(true);
    const first = openViewer(record.transport);
    await record.waitForHeld();
    expect(await withTimeout(first.close().then(() => 'destroyed'), 5_000)).toBe('destroyed');
    record.hold(false);
    for (const h of record.held.splice(0)) h.answer();
    await sleep(100);
    expect(record.fallback).not.toHaveBeenCalled();

    await nextViewerDrawsPage2(record.transport);
    expect(record.fallback).not.toHaveBeenCalled();
  }, 40_000);

  it('a docked tab switch with a page range in flight: the range is cancelled at once, its failure ends nothing, and the next viewer draws', async () => {
    const record = await heldRecord();
    const a = await viewerAWaitingOnPage2(record);
    expect(record.held.every((h) => !h.signal.aborted)).toBe(true);

    // pdf.js 4.10 never finishes this teardown (the page waits on the range), so the release must not wait for it.
    void a.close();
    expect(record.held.every((h) => h.signal.aborted), 'the dead viewer range is cancelled').toBe(true);
    const before = record.requests.length;
    for (const h of record.held.splice(0)) h.fail();
    await sleep(2 * RECORD_RANGE_RETRY_DELAY_MS + 100);
    expect(record.requests.length, 'no retry for a viewer that is gone').toBe(before);
    expect(record.fallback).not.toHaveBeenCalled();

    record.hold(false);
    await nextViewerDrawsPage2(record.transport);
    expect(record.fallback).not.toHaveBeenCalled();
  }, 40_000);

  it('the page range of a viewer that is gone fails (twice) while pdf.js still tears it down: range mode stays on', async () => {
    const record = await heldRecord({ settlesOnAbort: false });
    const a = await viewerAWaitingOnPage2(record);
    void a.close();
    await sleep(300);
    // The request fails (a network drop), and so would a retry.
    for (let i = 0; i < 20; i++) {
      for (const h of record.held.splice(0)) h.fail();
      await sleep(20);
    }
    await sleep(2 * RECORD_RANGE_RETRY_DELAY_MS);
    for (const h of record.held.splice(0)) h.fail();
    await sleep(50);
    expect(record.fallback, 'a failing range of a viewer that is gone must not end range mode').not.toHaveBeenCalled();
  }, 40_000);

  it('the page range of a viewer that is gone is answered after it closed: the answer is dropped and range mode stays on', async () => {
    const record = await heldRecord({ settlesOnAbort: false });
    const a = await viewerAWaitingOnPage2(record);
    void a.close();
    await sleep(100);
    record.hold(false);
    for (const h of record.held.splice(0)) h.answer();
    await sleep(200);
    expect(record.fallback, 'an answer for a viewer that is gone must not end range mode').not.toHaveBeenCalled();

    await nextViewerDrawsPage2(record.transport);
    expect(record.fallback).not.toHaveBeenCalled();
  }, 40_000);

  it('a fullscreen toggle (the new viewer opens before the old one goes): the new viewer keeps its range, which is retried once and draws', async () => {
    const record = await heldRecord();
    const a = openViewer(record.transport);
    if ((await withTimeout(a.task.promise, 10_000)) === 'timeout') throw new Error('A did not open');
    const b = openViewer(record.transport);
    const docB = await withTimeout(b.task.promise, 10_000);
    if (docB === 'timeout') throw new Error('B did not open');
    record.hold(true);
    const opsB = docB.getPage(2).then((p) => p.getOperatorList());
    await record.waitForHeld();
    expect(await withTimeout(a.close().then(() => 'destroyed'), 5_000)).toBe('destroyed');
    expect(record.held.every((h) => !h.signal.aborted), 'the live viewer range is not cancelled').toBe(true);
    // B's request fails once; the retry is answered.
    record.hold(false);
    for (const h of record.held.splice(0)) h.fail();
    expect(await withTimeout(opsB, 10_000)).not.toBe('timeout');
    expect(record.fallback).not.toHaveBeenCalled();
    await b.close();
  }, 40_000);
});
