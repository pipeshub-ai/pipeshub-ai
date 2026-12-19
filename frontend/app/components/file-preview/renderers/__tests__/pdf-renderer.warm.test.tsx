/**
 * PDFRenderer warms the other cited pages of a PDF read by ranges, only after the page the user opened has been
 * drawn, and stops when it goes away. A PDF loaded whole is never warmed. At that same moment it tells the viewer's
 * range handle that the opened page is shown.
 */
import React, { StrictMode } from 'react';
import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { render, cleanup, act } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

const highlighterProps = vi.hoisted(() => [] as Array<Record<string, unknown>>);
const viewer = vi.hoisted(() => ({
  currentPageNumber: 1,
  listeners: new Set<(e: { pageNumber: number }) => void>(),
  rendered: new Set<number>(),
}));
const warmPages = vi.hoisted(() => vi.fn(async () => 0));
const rangeHandle = vi.hoisted(() => ({ openedPageShown: vi.fn() }));

vi.mock('@/lib/record-content/warm-pages', () => ({ warmPages }));

vi.mock('../owned-pdf-loader', () => ({
  OwnedPdfLoader: ({ children, rangeSource }: { children: (doc: unknown, handle?: unknown) => React.ReactNode; rangeSource?: unknown }) =>
    children(rangeSource ?? { numPages: 12 }, rangeSource ? rangeHandle : undefined),
}));

vi.mock('react-pdf-highlighter', () => ({
  PdfHighlighter: class PdfHighlighter extends React.Component<Record<string, unknown>> {
    viewer = {
      get currentPageNumber() {
        return viewer.currentPageNumber;
      },
      set currentPageNumber(n: number) {
        viewer.currentPageNumber = n;
      },
      currentScaleValue: 'page-width',
      eventBus: {
        on: (_name: string, l: (e: { pageNumber: number }) => void) => viewer.listeners.add(l),
        off: (_name: string, l: (e: { pageNumber: number }) => void) => viewer.listeners.delete(l),
      },
      getPageView: (i: number) => ({ renderingState: viewer.rendered.has(i + 1) ? 3 : 0 }),
    };
    render() {
      highlighterProps.push(this.props);
      return null;
    }
  },
  Highlight: () => null,
  AreaHighlight: () => null,
  Popup: () => null,
}));

import { PDFRenderer } from '../pdf-renderer';
import type { RecordRangeSource } from '@/lib/record-content/pdf-range-transport';

const CITATIONS = [
  { id: 'c2', content: 'a', pageNumbers: [2] },
  { id: 'c5', content: 'b', pageNumbers: [5] },
  { id: 'c9', content: 'c', pageNumbers: [9] },
  { id: 'c5b', content: 'd', pageNumbers: [5] },
];

const transport = (n = 1) => ({ length: 200, stats: { requests: 1, viewedBytes: 0, fetchedBytes: 0, inFlight: 0 }, id: n }) as unknown as RecordRangeSource;

function renderer(props: {
  rangeSource?: RecordRangeSource;
  citations?: typeof CITATIONS;
  active?: string | null;
  currentPage?: number;
}) {
  return (
    <Theme>
      <PDFRenderer
        fileUrl=""
        fileName="big.pdf"
        rangeSource={props.rangeSource}
        citations={props.citations ?? CITATIONS}
        activeCitationId={props.active === undefined ? 'c2' : props.active}
        pagination={props.currentPage ? { currentPage: props.currentPage, totalPages: null } : undefined}
      />
    </Theme>
  );
}

const last = () => highlighterProps[highlighterProps.length - 1];
const viewerReady = () =>
  act(() => {
    (last().scrollRef as (scrollTo: () => void) => void)(() => {});
  });
const pageDrawn = (pageNumber: number) =>
  act(() => {
    viewer.rendered.add(pageNumber);
    for (const l of [...viewer.listeners]) l({ pageNumber });
  });
type WarmCall = [unknown, unknown, number[], { signal: AbortSignal; canCleanUp: (n: number) => boolean }];
const calls = () => warmPages.mock.calls as unknown as WarmCall[];

beforeEach(() => {
  viewer.currentPageNumber = 1;
  viewer.listeners.clear();
  viewer.rendered.clear();
  warmPages.mockClear();
  rangeHandle.openedPageShown.mockClear();
});

afterEach(() => {
  cleanup();
  highlighterProps.length = 0;
});

describe('PDFRenderer warming the other cited pages', () => {
  it('starts only after the opened citation page is drawn, with the other cited pages in order', () => {
    const t = transport();
    render(renderer({ rangeSource: t }));
    expect(warmPages).not.toHaveBeenCalled();

    viewerReady();
    expect(warmPages).not.toHaveBeenCalled();
    pageDrawn(1); // pdf.js draws page 1 first; the user is waiting for page 2
    expect(warmPages).not.toHaveBeenCalled();
    pageDrawn(2);

    expect(warmPages).toHaveBeenCalledTimes(1);
    const [doc, tr, pages, opts] = calls()[0];
    expect(doc).toBe(t);
    expect(tr).toBe(t);
    expect(pages).toEqual([5, 9]);
    expect(opts.signal.aborted).toBe(false);
  });

  it('cleans up only pages the viewer has not drawn', () => {
    render(renderer({ rangeSource: transport() }));
    viewerReady();
    pageDrawn(2);
    const { canCleanUp } = calls()[0][3];
    expect(canCleanUp(9)).toBe(true);
    viewer.rendered.add(9);
    expect(canCleanUp(9)).toBe(false);
  });

  it('never warms a PDF loaded whole', () => {
    render(
      <Theme>
        <PDFRenderer fileUrl="blob:x" fileName="small.pdf" citations={CITATIONS} activeCitationId="c2" />
      </Theme>,
    );
    viewerReady();
    pageDrawn(2);
    expect(warmPages).not.toHaveBeenCalled();
  });

  it('a later citation click does not restart it, nor does a new citations array with the same pages', () => {
    const t = transport();
    const view = render(renderer({ rangeSource: t }));
    viewerReady();
    pageDrawn(2);
    view.rerender(renderer({ rangeSource: t, active: 'c9' }));
    view.rerender(renderer({ rangeSource: t, active: 'c9', citations: CITATIONS.map((c) => ({ ...c })) }));
    expect(warmPages).toHaveBeenCalledTimes(1);
    expect(calls()[0][3].signal.aborted).toBe(false);
  });

  it('stops when the renderer goes away, and when the transport changes', () => {
    const view = render(renderer({ rangeSource: transport(1) }));
    viewerReady();
    pageDrawn(2);
    const first = calls()[0][3].signal;
    view.rerender(renderer({ rangeSource: transport(2) }));
    expect(first.aborted).toBe(true);

    viewerReady();
    pageDrawn(2);
    const second = calls()[calls().length - 1][3].signal;
    view.unmount();
    expect(second.aborted).toBe(true);
  });

  it('stops waiting for the opened page when it goes away before that page is drawn', () => {
    const view = render(renderer({ rangeSource: transport() }));
    viewerReady();
    expect(viewer.listeners.size).toBe(1);
    view.unmount();
    expect(viewer.listeners.size).toBe(0);
    pageDrawn(2);
    expect(warmPages).not.toHaveBeenCalled();
  });

  it('under StrictMode starts one warm-up that is not aborted', () => {
    render(<StrictMode>{renderer({ rangeSource: transport() })}</StrictMode>);
    viewerReady();
    pageDrawn(2);
    const live = calls().filter(([, , , o]) => !o.signal.aborted);
    expect(live).toHaveLength(1);
  });
});

describe('PDFRenderer telling the range handle the opened page is shown', () => {
  it('tells it once, when the opened citation page is drawn, for a single-citation viewer too', () => {
    render(renderer({ rangeSource: transport(), citations: [CITATIONS[0]] }));
    viewerReady();
    pageDrawn(1);
    expect(rangeHandle.openedPageShown).not.toHaveBeenCalled();
    pageDrawn(2);
    expect(rangeHandle.openedPageShown).toHaveBeenCalledTimes(1);
    pageDrawn(2);
    expect(rangeHandle.openedPageShown).toHaveBeenCalledTimes(1);
    expect(warmPages).not.toHaveBeenCalled();
  });

  it('with no citation, tells it when the page the viewer opened at is drawn', () => {
    viewer.currentPageNumber = 3;
    render(renderer({ rangeSource: transport(), citations: [], active: null }));
    viewerReady();
    pageDrawn(1);
    expect(rangeHandle.openedPageShown).not.toHaveBeenCalled();
    pageDrawn(3);
    expect(rangeHandle.openedPageShown).toHaveBeenCalledTimes(1);
  });

  it('with no matching citation, tells it when the page pagination opened the viewer at is drawn', () => {
    // The chat search-result preview: no citations, opened at page 7 only through pagination.currentPage.
    render(renderer({ rangeSource: transport(), citations: [], active: 'search-r-0', currentPage: 7 }));
    viewerReady();
    expect(viewer.currentPageNumber).toBe(7);
    pageDrawn(1);
    expect(rangeHandle.openedPageShown).not.toHaveBeenCalled();
    pageDrawn(7);
    expect(rangeHandle.openedPageShown).toHaveBeenCalledTimes(1);
  });

  it('tells it at once when the opened page is already drawn', () => {
    viewer.rendered.add(2);
    render(renderer({ rangeSource: transport() }));
    viewerReady();
    expect(rangeHandle.openedPageShown).toHaveBeenCalledTimes(1);
  });

  it('does not tell it when the viewer goes away before the opened page is drawn', () => {
    const view = render(renderer({ rangeSource: transport() }));
    viewerReady();
    view.unmount();
    pageDrawn(2);
    expect(rangeHandle.openedPageShown).not.toHaveBeenCalled();
  });
});
