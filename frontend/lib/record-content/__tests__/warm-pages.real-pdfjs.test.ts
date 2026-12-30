// @vitest-environment node
/**
 * warmPages against the real pdf.js 4.10.38 (legacy build) over a RecordRangeSource: it fetches the pages asked
 * for and nothing else, one page at a time, within a page and byte budget that belongs to the transport.
 */
import { describe, expect, it, vi } from 'vitest';

vi.mock('@/lib/api/axios-instance', () => ({ apiClient: {} }));
vi.mock('pdfjs-dist', async () => await vi.importActual('pdfjs-dist/legacy/build/pdf.mjs'));

const pdfjs = (await import('pdfjs-dist/legacy/build/pdf.mjs')) as typeof import('pdfjs-dist');
const { openRecordRange, RECORD_RANGE_LOADER_OPTIONS } = await import('../pdf-range-transport');
const { warmPages } = await import('../warm-pages');
const { buildPagedPdf } = await import('./paged-pdf');
type RangeRequest = import('../pdf-range-transport').RangeRequest;
type RangeAnswer = import('../pdf-range-transport').RangeAnswer;
type Transport = import('../pdf-range-transport').RecordRangeSource;

const MIB = 1024 * 1024;
// 3 MiB a page: the 1 MiB chunk holding the middle of a page never holds a byte of its neighbours.
const PDF = buildPagedPdf(8, 3 * MIB);
const now = () => Promise.resolve();

async function openDoc() {
  const requests: Array<[number, number]> = [];
  const fetcher = async (r: RangeRequest): Promise<RangeAnswer> => {
    requests.push([r.first, r.last]);
    if (r.signal.aborted) throw new Error('aborted');
    return { status: 206, bytes: PDF.slice(r.first, Math.min(r.last, PDF.length - 1) + 1), total: PDF.length, etag: '"v1"' };
  };
  const out = await openRecordRange({ recordId: 'r1', fetcher });
  if (out.mode !== 'range') throw new Error('range mode expected');
  const task = load(out.transport);
  const doc = await task.promise;
  return { transport: out.transport, task, doc, requests };
}

/** A viewer of the record: its own document, read through its own handle. */
function load(transport: Transport) {
  return pdfjs.getDocument({
    range: transport.forViewer(),
    length: transport.length,
    ...RECORD_RANGE_LOADER_OPTIONS,
    isEvalSupported: false,
    disableFontFace: true,
  } as Parameters<typeof pdfjs.getDocument>[0]);
}

/** The pages whose middle byte some request covered. */
function pagesFetched(requests: Array<[number, number]>): number[] {
  const out: number[] = [];
  for (let n = 1; n <= 8; n++) {
    const mid = Math.floor((PDF.pageStart(n) + PDF.pageEnd(n)) / 2);
    if (requests.some(([a, b]) => a <= mid && mid <= b)) out.push(n);
  }
  return out;
}

describe('warmPages (real pdf.js)', () => {
  it('fetches the pages asked for and no other; a later draw of a warmed page asks for nothing', async () => {
    const { transport, task, doc, requests } = await openDoc();
    expect(pagesFetched(requests)).toEqual([]);

    const warmed = await warmPages(doc, transport, [3, 5], { signal: new AbortController().signal, idle: now });

    expect(warmed).toBe(2);
    expect(pagesFetched(requests)).toEqual([3, 5]);
    const n = requests.length;
    await (await doc.getPage(5)).getOperatorList();
    expect(requests.length).toBe(n);
    await task.destroy();
  }, 60_000);

  it('ignores pages outside the document and repeats', async () => {
    const { transport, task, doc, requests } = await openDoc();
    const warmed = await warmPages(doc, transport, [0, 4, 4, 99, -2, 2.5], { signal: new AbortController().signal, idle: now });
    expect(warmed).toBe(1);
    expect(pagesFetched(requests)).toEqual([4]);
    await task.destroy();
  }, 60_000);

  it('stops at the page cap', async () => {
    const { transport, task, doc, requests } = await openDoc();
    await warmPages(doc, transport, [2, 6], { signal: new AbortController().signal, idle: now, maxPages: 1 });
    expect(pagesFetched(requests)).toEqual([2]);
    await task.destroy();
  }, 60_000);

  it('stops once the byte budget is spent (checked between pages)', async () => {
    const { transport, task, doc, requests } = await openDoc();
    await warmPages(doc, transport, [2, 6, 7], { signal: new AbortController().signal, idle: now, budgetBytes: MIB });
    expect(pagesFetched(requests)).toEqual([2]);
    await task.destroy();
  }, 60_000);

  it('the same viewer never warms a page twice', async () => {
    const { transport, task, doc, requests } = await openDoc();
    expect(await warmPages(doc, transport, [2, 3], { signal: new AbortController().signal, idle: now })).toBe(2);
    const n = requests.length;
    const bytes = transport.stats.fetchedBytes;
    expect(await warmPages(doc, transport, [3, 2], { signal: new AbortController().signal, idle: now })).toBe(0);
    expect(requests.length).toBe(n);
    expect(transport.stats.fetchedBytes).toBe(bytes);
    await task.destroy();
  }, 60_000);

  /** Warms `pages` in a first viewer, then tears it down and opens the next viewer on the same transport. */
  async function remountAfterWarming(pages: number[]) {
    const { transport, task, doc, requests } = await openDoc();
    const before = transport.stats.fetchedBytes;
    await warmPages(doc, transport, pages, { signal: new AbortController().signal, idle: now });
    const cost = transport.stats.fetchedBytes - before;
    expect(cost).toBeGreaterThan(0);
    await task.destroy();
    // The next viewer on the same transport: the preview moved to fullscreen (a new worker, an empty chunk store).
    const second = load(transport);
    const docB = await second.promise;
    return { transport, second, docB, requests, cost, from: requests.length };
  }

  it('a remounted viewer on the same transport warms the cited pages again, which costs the network again', async () => {
    const { transport, second, docB, requests, cost, from } = await remountAfterWarming([2]);
    const before = transport.stats.fetchedBytes;
    expect(await warmPages(docB, transport, [2], { signal: new AbortController().signal, idle: now })).toBe(1);
    // The transport keeps no bytes (and the stream answers are no-store): page 2 is fetched again, at the same cost.
    expect(transport.stats.fetchedBytes - before).toBe(cost);
    expect(await warmPages(docB, transport, [6], { signal: new AbortController().signal, idle: now })).toBe(1);
    expect(pagesFetched(requests.slice(from))).toEqual([2, 6]);
    const n = requests.length;
    await (await docB.getPage(2)).getOperatorList();
    expect(requests.length).toBe(n);
    await second.destroy();
  }, 60_000);

  it('the byte budget is shared by every viewer on the transport, re-warmed pages included', async () => {
    const { transport, second, docB, requests, cost, from } = await remountAfterWarming([2]);
    // A budget of one page and one byte: page 2 again fits, then the budget is spent and page 6 is not warmed.
    await warmPages(docB, transport, [2, 6], { signal: new AbortController().signal, idle: now, budgetBytes: cost + 1 });
    expect(pagesFetched(requests.slice(from))).toEqual([2]);
    await second.destroy();
  }, 60_000);

  it('the page cap counts distinct pages across viewers: a re-warmed page does not use it up again', async () => {
    const { transport, second, docB, requests, from } = await remountAfterWarming([2]);
    await warmPages(docB, transport, [2, 6], { signal: new AbortController().signal, idle: now, maxPages: 1 });
    expect(pagesFetched(requests.slice(from))).toEqual([2]);
    await second.destroy();
  }, 60_000);

  it('an abort before the start asks for nothing; an abort after a page stops there and settles', async () => {
    const first = await openDoc();
    const aborted = new AbortController();
    aborted.abort();
    const n = first.requests.length;
    expect(await warmPages(first.doc, first.transport, [2, 3], { signal: aborted.signal, idle: now })).toBe(0);
    expect(first.requests.length).toBe(n);
    await first.task.destroy();

    const second = await openDoc();
    const controller = new AbortController();
    let idles = 0;
    const idle = async () => {
      idles += 1;
      if (idles === 2) controller.abort();
    };
    expect(await warmPages(second.doc, second.transport, [2, 3, 4], { signal: controller.signal, idle })).toBe(1);
    expect(pagesFetched(second.requests)).toEqual([2]);
    await second.task.destroy();
  }, 60_000);

  it('waits while a range request of the viewer is running', async () => {
    const { transport, task, doc, requests } = await openDoc();
    transport.stats.inFlight += 1;
    let idles = 0;
    const idle = async () => {
      idles += 1;
      await new Promise((r) => setTimeout(r, 1));
    };
    const n = requests.length;
    const warming = warmPages(doc, transport, [3], { signal: new AbortController().signal, idle });
    await new Promise((r) => setTimeout(r, 50));
    expect(requests.length).toBe(n);
    expect(idles).toBeGreaterThan(1);
    transport.stats.inFlight -= 1;
    expect(await warming).toBe(1);
    expect(pagesFetched(requests)).toEqual([3]);
    await task.destroy();
  }, 60_000);

  it('cleans up a page the viewer does not show, and leaves one it shows', async () => {
    const { transport, task, doc } = await openDoc();
    const p3 = await doc.getPage(3);
    const p4 = await doc.getPage(4);
    const c3 = vi.spyOn(p3, 'cleanup');
    const c4 = vi.spyOn(p4, 'cleanup');
    await warmPages(doc, transport, [3, 4], { signal: new AbortController().signal, idle: now, canCleanUp: (n) => n !== 4 });
    expect(c3).toHaveBeenCalledTimes(1);
    expect(c4).not.toHaveBeenCalled();
    await task.destroy();
  }, 60_000);

  it('a page cut short while its operator list loads is cleaned up the same way, unless the viewer shows it', async () => {
    const { transport, task, doc } = await openDoc();
    const lists: Promise<unknown>[] = [];
    const cutDuringOperatorList = async (n: number, canCleanUp: (n: number) => boolean) => {
      const page = await doc.getPage(n);
      const controller = new AbortController();
      const original = page.getOperatorList.bind(page);
      vi.spyOn(page, 'getOperatorList').mockImplementation((...args) => {
        const list = original(...args);
        lists.push(list);
        controller.abort();
        return list;
      });
      const cleanup = vi.spyOn(page, 'cleanup');
      expect(await warmPages(doc, transport, [n], { signal: controller.signal, idle: now, canCleanUp })).toBe(0);
      return cleanup;
    };
    expect(await cutDuringOperatorList(3, () => true)).toHaveBeenCalledTimes(1);
    expect(await cutDuringOperatorList(4, (n) => n !== 4)).not.toHaveBeenCalled();
    // The abort does not stop the operator lists; let them finish before the document goes.
    await Promise.all(lists);
    await task.destroy();
  }, 60_000);

  it('settles quietly when the document is destroyed mid-warm', async () => {
    const { transport, task, doc } = await openDoc();
    let idles = 0;
    const idle = async () => {
      idles += 1;
      if (idles === 2) await task.destroy();
    };
    await expect(warmPages(doc, transport, [2, 3, 4], { signal: new AbortController().signal, idle })).resolves.toBe(1);
  }, 60_000);
});
