// @vitest-environment node
/**
 * The spread page-tree shape against the real pdf.js 4.10.38 (legacy build): a flat page tree whose page
 * dictionaries sit next to each page's 1 MiB content. Opening it makes pdf.js ask for every page dictionary at once (`checkLastPage`, then
 * `Catalog.getPageDict`'s prefetch of the root /Kids), nearly the whole file. The viewer's cap ends range mode inside
 * that burst, so the owner opens the whole file instead.
 *
 * The count is exact: pdf.js's in-process worker delivers each message as a microtask, and the burst is posted from
 * one synchronous loop, so every burst request reaches the handle before any in-memory answer lands.
 */
import { describe, expect, it, vi } from 'vitest';

vi.mock('@/lib/api/axios-instance', () => ({ apiClient: {} }));
vi.mock('pdfjs-dist', async () => await vi.importActual('pdfjs-dist/legacy/build/pdf.mjs'));

const pdfjs = (await import('pdfjs-dist/legacy/build/pdf.mjs')) as typeof import('pdfjs-dist');
const { openRecordRange, RECORD_RANGE_LOADER_OPTIONS } = await import('../pdf-range-transport');
const { buildPagedPdf } = await import('./paged-pdf');
type RangeRequest = import('../pdf-range-transport').RangeRequest;
type RangeAnswer = import('../pdf-range-transport').RangeAnswer;

const MIB = 1024 * 1024;
const PDF = buildPagedPdf(72, MIB);

describe('a flat page tree whose page dictionaries are spread through the file (real pdf.js)', () => {
  it('ends range mode once inside the open burst, after 1 xref read and half the file asked for, and fetches nothing after', async () => {
    const requests: Array<[number, number]> = [];
    let atFallback = -1;
    const onFallback = vi.fn(() => {
      atFallback = requests.length;
    });
    const fetcher = async (r: RangeRequest): Promise<RangeAnswer> => {
      requests.push([r.first, r.last]);
      if (r.signal.aborted) throw new Error('aborted');
      return { status: 206, bytes: PDF.slice(r.first, Math.min(r.last, PDF.length - 1) + 1), total: PDF.length, etag: '"v1"' };
    };
    const out = await openRecordRange({ recordId: 'r1', fetcher, onFallback });
    if (out.mode !== 'range') throw new Error('range mode expected');

    const task = pdfjs.getDocument({
      range: out.transport.forViewer(),
      length: out.transport.length,
      ...RECORD_RANGE_LOADER_OPTIONS,
      isEvalSupported: false,
      disableFontFace: true,
    } as Parameters<typeof pdfjs.getDocument>[0]);
    task.promise.catch(() => undefined);

    await vi.waitFor(() => expect(onFallback).toHaveBeenCalled(), { timeout: 10_000, interval: 20 });
    await new Promise((r) => setTimeout(r, 200));

    expect(onFallback).toHaveBeenCalledTimes(1);
    expect(onFallback).toHaveBeenCalledWith('whole-body');
    // The first chunk, then 1 xref read and the one-MiB page-dictionary chunks under the cap: half of this 72 MiB file.
    expect(requests.length - 1).toBe(1 + Math.floor(PDF.length / 2 / MIB));
    expect(requests.length).toBe(atFallback);
    // pdf.js never settles a teardown while it waits on a range: let go without waiting for it.
    void task.destroy().catch(() => undefined);
  }, 30_000);
});
