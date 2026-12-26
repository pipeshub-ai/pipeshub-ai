'use client';

import { useState, useEffect, useRef, useCallback, useMemo } from 'react';
import { Box, Flex, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import {
  PdfHighlighter,
  Highlight,
  AreaHighlight,
  Popup,
} from 'react-pdf-highlighter';
import type { IHighlight } from 'react-pdf-highlighter';
import type { PDFDocumentProxy } from 'pdfjs-dist';
import { OwnedPdfLoader } from './owned-pdf-loader';
import type { PDFRendererProps, PreviewCitation } from '../types';
import { RECORD_RANGE_LOADER_OPTIONS } from '@/lib/record-content/range-options';
import type { RecordRangeHandle, RecordRangeSource } from '@/lib/record-content/pdf-range-transport';
import { warmPages } from '@/lib/record-content/warm-pages';

// Constants matching the demo (scaled "paper" space for citation rects)
const PDF_PAGE_WIDTH = 967;
const PDF_PAGE_HEIGHT = 747.2272727272727;
const SCROLL_DELAY_MS = 300;
// One array, so an empty highlight list never looks like a change to PdfHighlighter.
const NO_HIGHLIGHTS: IHighlight[] = [];
const NAVIGATION_SETTLE_MS = 500;

// OwnedPdfLoader passes its props straight to pdf.js getDocument(), but its prop
// types omit this option, hence the spread. Turning eval off stops a crafted
// PDF font from running script in the page.
const PDF_LOADER_SAFE_OPTIONS = { isEvalSupported: false };

// The worker ships with the app. PdfLoader's default is a CDN copy of another pdf.js
// version, which pdf.js refuses, the CSP's worker-src blocks, and an offline install can't reach.
// PdfLoader only loads when it has a url, and pdf.js ignores the url once it has a range transport.
const RANGE_MODE_URL = 'record-range:';

const PDF_WORKER_SRC = new URL('pdfjs-dist/build/pdf.worker.min.mjs', import.meta.url).toString();

// Longer than OwnedPdfLoader's WORKER_GRACE_MS (1 s): by then the closed document's worker has ended, so no page
// fetch can still be answered.
const VIEWER_RELEASE_TIMEOUT_MS = 2000;

type PdfJsViewer = {
  currentPageNumber: number;
  currentScaleValue: string;
  currentScale?: number;
  pagesCount?: number;
  container?: HTMLElement;
  eventBus?: {
    on(name: 'pagerendered' | 'pagechanging', listener: (event: { pageNumber: number }) => void): void;
    off(name: 'pagerendered' | 'pagechanging', listener: (event: { pageNumber: number }) => void): void;
  };
  getPageView?: (index: number) => { renderingState?: number } | undefined;
};

// pdf.js viewer's RenderingStates.
const RENDERING_INITIAL = 0;
const RENDERING_FINISHED = 3;

// Inputs by which a user moves the viewer: scroll, scrollbar drag, keys, touch, toolbar and citation clicks.
const USER_INPUT_EVENTS = ['wheel', 'pointerdown', 'keydown', 'touchstart'] as const;

/**
 * PdfHighlighter with pdf.js's default text layer.
 *
 * react-pdf-highlighter 7 builds its PDFViewer with `textLayerMode: 2`, which pdf.js 4 reads as
 * ENABLE_PERMISSIONS: the text layer then cancels every copy and puts nothing on the clipboard, so
 * text could be selected but not copied. This is the library's `init` without that option.
 */
class CopyablePdfHighlighter extends PdfHighlighter<IHighlight> {
  async init() {
    const { pdfDocument } = this.props;
    const pdfjs = await import('pdfjs-dist/web/pdf_viewer.mjs');
    const eventBus = new pdfjs.EventBus();
    const linkService = new pdfjs.PDFLinkService({ eventBus, externalLinkTarget: pdfjs.LinkTarget.BLANK });
    if (!this.containerNodeRef.current) throw new Error('PdfHighlighter container is not mounted');
    this.viewer =
      this.viewer ||
      new pdfjs.PDFViewer({
        container: this.containerNodeRef.current,
        eventBus,
        removePageBorders: true,
        linkService,
      });
    linkService.setDocument(pdfDocument);
    linkService.setViewer(this.viewer);
    this.viewer.setDocument(pdfDocument);
    this.attachRef(eventBus);
  }

  componentWillUnmount() {
    super.componentWillUnmount();
    // pdf.js removes the viewer's `document` copy listener only on a reset; without one, every closed preview keeps
    // all its page views alive. The reset waits for the viewer's page fetches, as one answered after it throws.
    const { viewer } = this;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const timeout = new Promise<void>((resolve) => {
      timer = setTimeout(resolve, VIEWER_RELEASE_TIMEOUT_MS);
    });
    // A first page that failed to load rejects pagesPromise for good; the viewer is still released.
    void Promise.race([viewer?.pagesPromise?.catch(() => undefined), timeout]).then(() => {
      clearTimeout(timer);
      // Mounted again (React Strict Mode): the viewer is in use.
      if (this.containerNodeRef.current) return;
      // The library never unmounts its per-page highlight roots, and one that renders after the reset throws.
      for (const { reactRoot } of Object.values(this.highlightRoots)) reactRoot.unmount();
      this.highlightRoots = {};
      viewer?.setDocument(null);
    });
  }
}

function toValidPageNumber(value: unknown): number | null {
  const normalized =
    typeof value === 'number'
      ? value
      : typeof value === 'string'
        ? Number.parseInt(value, 10)
        : NaN;
  if (!Number.isFinite(normalized) || normalized < 1) return null;
  return Math.trunc(normalized);
}

function clampToPageBounds(
  targetPage: number,
  knownTotalPages: number | null | undefined,
  viewerPagesCount?: number,
): number {
  const upperBound = knownTotalPages ?? viewerPagesCount;
  if (!upperBound || upperBound < 1) return targetPage;
  return Math.max(1, Math.min(targetPage, upperBound));
}

/**
 * Small component that reports page count via useEffect,
 * avoiding the "setState during render" error that occurs
 * when calling onTotalPagesDetected inside PdfLoader's render callback.
 */
function PageCountReporter({
  numPages,
  onReport,
}: {
  numPages: number;
  onReport: (n: number) => void;
}) {
  useEffect(() => {
    onReport(numPages);
  }, [numPages, onReport]);
  return null;
}

/**
 * For a PDF read by ranges, once the page the viewer opened at (the cited page, else the host's page, else its
 * current page) has been drawn: tells the viewer's range handle (`openedPageShown`), so a fast scroll is not taken
 * for pdf.js reading the whole file, and fetches the other cited pages in idle time (`warmPages`), so jumping to
 * another citation does not wait on the network. The page opened is read when the wait starts, so a later click does not restart it.
 * A user who moves the view off that page before it is drawn also tells the handle, but does not start the warm-up.
 */
function OpenedPageDrawnEffects({
  pdfDocument,
  transport,
  rangeHandle,
  pagesKey,
  openedAt,
  ready,
  getViewer,
}: {
  pdfDocument: PDFDocumentProxy;
  transport: RecordRangeSource;
  rangeHandle: RecordRangeHandle | undefined;
  /** The cited pages, comma-joined, so a new citations array with the same pages does not restart warming. */
  pagesKey: string;
  /** The page the viewer is being opened at (the active citation's, else the host's), if known. */
  openedAt: number | null;
  ready: boolean;
  getViewer: () => PdfJsViewer | undefined;
}) {
  const openedAtRef = useRef(openedAt);
  useEffect(() => {
    openedAtRef.current = openedAt;
  });

  useEffect(() => {
    const viewer = getViewer();
    const eventBus = viewer?.eventBus;
    if (!ready || !eventBus) return undefined;
    // Not the viewer's current page alone: this runs before PDFRenderer's pagination effect moves the viewer there.
    // Clamped: a cited page past the end (stale citation data) is never drawn, so the limit would never lift.
    const openedPage = clampToPageBounds(
      openedAtRef.current ?? toValidPageNumber(viewer.currentPageNumber) ?? 1,
      pdfDocument.numPages,
    );
    const pages = pagesKey ? pagesKey.split(',').map(Number).filter((n) => n !== openedPage) : [];
    const controller = new AbortController();
    const renderingState = (n: number) => viewer.getPageView?.(n - 1)?.renderingState ?? RENDERING_INITIAL;
    // pdf.js draws only pages in view, so a user who moves off the opened page before it draws may never draw it, and a
    // fast scroll would then trip the limit. Only a move after user input counts: the open's own scroll to a citation can
    // land on the next page, and lifting then would let a shared-/Resources file read most of itself by ranges.
    let userActed = false;
    const onUserInput = (event: Event) => {
      // Typing text (the chat box) never moves the PDF.
      const target = event.target as HTMLElement | null;
      if (event.type === 'keydown' && (target?.isContentEditable || target?.tagName === 'INPUT' || target?.tagName === 'TEXTAREA')) return;
      userActed = true;
    };
    const onPageChanging = ({ pageNumber }: { pageNumber: number }) => {
      if (!userActed || pageNumber === openedPage) return;
      stopWatchingMoves();
      rangeHandle?.openedPageShown();
    };
    const stopWatchingMoves = () => {
      eventBus.off('pagechanging', onPageChanging);
      for (const type of USER_INPUT_EVENTS) document.removeEventListener(type, onUserInput, true);
    };
    const start = () => {
      stopWatchingMoves();
      rangeHandle?.openedPageShown();
      if (pages.length === 0) return;
      void warmPages(pdfDocument, transport, pages, {
        signal: controller.signal,
        // A page the viewer has drawn keeps its decoded data: cleaning it would cost a re-parse on the next zoom.
        canCleanUp: (n) => renderingState(n) === RENDERING_INITIAL,
      });
    };
    // Warming before the opened page is drawn would put its requests ahead of the page the user is waiting for.
    const onRendered = ({ pageNumber }: { pageNumber: number }) => {
      if (pageNumber !== openedPage) return;
      eventBus.off('pagerendered', onRendered);
      start();
    };
    if (renderingState(openedPage) === RENDERING_FINISHED) start();
    else {
      eventBus.on('pagerendered', onRendered);
      if (rangeHandle) {
        eventBus.on('pagechanging', onPageChanging);
        for (const type of USER_INPUT_EVENTS) document.addEventListener(type, onUserInput, { capture: true, passive: true });
      }
    }
    return () => {
      controller.abort();
      eventBus.off('pagerendered', onRendered);
      stopWatchingMoves();
    };
  }, [pdfDocument, transport, rangeHandle, pagesKey, ready, getViewer]);
  return null;
}

/**
 * Convert a PreviewCitation into an IHighlight for react-pdf-highlighter.
 * Follows the demo's processHighlight logic.
 */
function citationToHighlight(citation: PreviewCitation): IHighlight | null {
  const pageNumber = toValidPageNumber(citation.pageNumbers?.[0]);
  if (!pageNumber) return null;

  const boundingBox = citation.boundingBox;

  // If no valid bounding box, create a page-level highlight
  if (!boundingBox || boundingBox.length < 4) {
    const pageTopRect = {
      x1: 0,
      y1: 0,
      x2: PDF_PAGE_WIDTH,
      y2: PDF_PAGE_HEIGHT,
      width: PDF_PAGE_WIDTH,
      height: PDF_PAGE_HEIGHT,
      pageNumber,
    };
    return {
      id: citation.id,
      content: { text: citation.content || '' },
      position: {
        boundingRect: pageTopRect,
        rects: [pageTopRect],
        pageNumber,
      },
      comment: { text: '', emoji: '' },
    };
  }

  // Convert normalized 0-1 coordinates to absolute positions
  const mainRect = {
    x1: boundingBox[0].x * PDF_PAGE_WIDTH,
    y1: boundingBox[0].y * PDF_PAGE_HEIGHT,
    x2: boundingBox[2].x * PDF_PAGE_WIDTH,
    y2: boundingBox[2].y * PDF_PAGE_HEIGHT,
    width: PDF_PAGE_WIDTH,
    height: PDF_PAGE_HEIGHT,
    pageNumber,
  };

  return {
    id: citation.id,
    content: { text: citation.content || '' },
    position: {
      boundingRect: mainRect,
      rects: [mainRect],
      pageNumber,
    },
    comment: { text: '', emoji: '' },
  };
}

/**
 * PDF renderer using react-pdf-highlighter for native highlight support.
 *
 * Renders the PDF via pdfjs with text layer and highlight overlays.
 * Citation highlights are positioned using bounding box coordinates,
 * and the active citation is scrolled into view.
 *
 * Page tracking and navigation work through the pdf.js PDFViewer that the
 * PdfHighlighter instance holds as `.viewer` (read through a ref).
 */
export function PDFRenderer({
  fileUrl,
  fileName,
  rangeSource,
  pagination,
  citations,
  activeCitationId,
  citationClickVersion,
  onHighlightClick,
}: PDFRendererProps) {
  const scrollViewerTo = useRef<(highlight: IHighlight) => void>(() => {});
  const highlighterRef = useRef<CopyablePdfHighlighter | null>(null);
  // The pdf.js viewer, once PdfHighlighter has built it.
  const getPdfJsViewer = useCallback(
    () => highlighterRef.current?.viewer as PdfJsViewer | undefined,
    [],
  );
  const [viewerReadyEpoch, setViewerReadyEpoch] = useState(0);
  // The same readiness as isViewerReady, as state so render can read it.
  const [viewerReady, setViewerReady] = useState(false);

  // Stable ref to latest pagination callbacks — avoids effects re-running on every render
  const paginationRef = useRef(pagination);
  useEffect(() => { paginationRef.current = pagination; });

  // 0 = “not yet synchronized” with the pdf.js viewer; never a real page.
  const lastReportedPage = useRef<number>(0);
  const isNavigating = useRef(false);
  // Set to true when scrollRef fires (i.e. PDFViewer "pagesinit" is done).
  const isViewerReady = useRef(false);
  // Holds a citation highlight to scroll to once the viewer becomes ready.
  const pendingCitationScroll = useRef<IHighlight | null>(null);
  const navigatingTimeoutRef = useRef<number | null>(null);
  const pendingScrollTimeoutRef = useRef<number | null>(null);

  const clearNavigatingSoon = useCallback(() => {
    if (navigatingTimeoutRef.current !== null) {
      window.clearTimeout(navigatingTimeoutRef.current);
    }
    navigatingTimeoutRef.current = window.setTimeout(() => {
      isNavigating.current = false;
      navigatingTimeoutRef.current = null;
    }, NAVIGATION_SETTLE_MS);
  }, []);

  useEffect(
    () => () => {
      if (navigatingTimeoutRef.current !== null) {
        window.clearTimeout(navigatingTimeoutRef.current);
      }
      if (pendingScrollTimeoutRef.current !== null) {
        window.clearTimeout(pendingScrollTimeoutRef.current);
      }
    },
    [],
  );

  const navigateToHighlightSafely = useCallback(
    (scrollTo: (highlight: IHighlight) => void, highlight: IHighlight) => {
      const pageNumber = toValidPageNumber(highlight.position.pageNumber);
      if (!pageNumber) return;

      const viewer = getPdfJsViewer();
      const safePageNumber = clampToPageBounds(
        pageNumber,
        paginationRef.current?.totalPages,
        viewer?.pagesCount,
      );
      isNavigating.current = true;

      // Ensure pdf.js page state is synchronized even if highlight scrolling fails.
      if (viewer) {
        try {
          viewer.currentPageNumber = safePageNumber;
          lastReportedPage.current = safePageNumber;
          paginationRef.current?.onPageChange?.(safePageNumber);
        } catch {
          // Ignore invalid-page throws during document/viewer transitions.
        }
      } else {
        lastReportedPage.current = safePageNumber;
        paginationRef.current?.onPageChange?.(safePageNumber);
      }

      try {
        scrollTo(highlight);
      } catch {
        // pdf-highlighter can throw while page views are still being built.
        // We already synced page number above, so keep non-fatal.
      }

      clearNavigatingSoon();
    },
    [clearNavigatingSoon, getPdfJsViewer],
  );

  // Convert citations to highlights
  const highlights = useMemo(() => {
    if (!citations?.length) return [];
    return citations
      .map(citationToHighlight)
      .filter((h): h is IHighlight => h !== null);
  }, [citations]);

  const citedPagesKey = useMemo(
    () => [...new Set(highlights.map((h) => h.position.pageNumber))].join(','),
    [highlights],
  );
  const activePage = highlights.find((h) => h.id === activeCitationId)?.position.pageNumber ?? null;

  // react-pdf-highlighter 7 builds its viewer after an async import, and draws highlights on
  // every change of this prop: a change before the viewer exists throws reading getPageView.
  const shownHighlights = useMemo(
    () =>
      viewerReady && activeCitationId
        ? highlights.filter((h) => h.id === activeCitationId)
        : NO_HIGHLIGHTS,
    // citationClickVersion: a repeat click on the same citation must hand over a new array,
    // since the library redraws the layer (and replays the pulse) only when the identity changes.
    [activeCitationId, highlights, viewerReady, citationClickVersion],
  );

  // Inject custom highlight CSS
  useEffect(() => {
    const style = document.createElement('style');
    style.textContent = `

      @keyframes citationBracketPulse {
        0%, 100% { opacity: 1; }
        45%      { opacity: 0.15; }
      }

      .Highlight__part {
        cursor: pointer;
        position: absolute;
        background: rgba(139, 250, 209, 0.2);
        transition: background 0.3s;
      }

      .Highlight--scrolledTo .Highlight__part {
        background: rgba(139, 250, 209, 0.4);
      }

      .Highlight--scrolledTo .Highlight__part::before {
        content: '';
        position: absolute;
        top: -2px;
        left: -16px;
        bottom: -2px;
        height: calc(100% + 4px);
        width: 8px;
        border-left: 3px solid #006400;
        border-top: 3px solid #006400;
        border-bottom: 3px solid #006400;
        border-top-left-radius: 2px;
        border-bottom-left-radius: 2px;
        box-sizing: border-box;
        z-index: 10;
        pointer-events: none;
        animation: citationBracketPulse 0.85s ease-in-out 3 forwards;
      }

      .Highlight--scrolledTo .Highlight__part::after {
        content: '';
        position: absolute;
        top: -2px;
        right: -16px;
        bottom: -2px;
        height: calc(100% + 4px);
        width: 8px;
        border-right: 3px solid #006400;
        border-top: 3px solid #006400;
        border-bottom: 3px solid #006400;
        border-top-right-radius: 2px;
        border-bottom-right-radius: 2px;
        box-sizing: border-box;
        z-index: 10;
        pointer-events: none;
        animation: citationBracketPulse 0.85s ease-in-out 3 forwards;
      }
    `;
    document.head.appendChild(style);
    return () => {
      document.head.removeChild(style);
    };
  }, []);

  // Stable scroll-tracking effect: runs once, uses paginationRef for callbacks.
  // Attaches to the PDF viewer container and syncs currentPage as the user scrolls.
  useEffect(() => {
    let scrollEl: HTMLElement | null = null;
    let rafId: number | null = null;

    const detectCurrentPage = () => {
      if (isNavigating.current) return;
      const viewer = getPdfJsViewer();
      if (!viewer) return;
      const pageNum = toValidPageNumber(viewer.currentPageNumber);
      if (pageNum && pageNum !== lastReportedPage.current) {
        lastReportedPage.current = pageNum;
        paginationRef.current?.onPageChange?.(pageNum);
      }
    };

    const handleScroll = () => {
      if (rafId !== null) cancelAnimationFrame(rafId);
      rafId = requestAnimationFrame(detectCurrentPage);
    };

    // Poll until the viewer container is available (created after pagesinit)
    const timer = setInterval(() => {
      const container = getPdfJsViewer()?.container;
      if (container) {
        clearInterval(timer);
        scrollEl = container;
        scrollEl.addEventListener('scroll', handleScroll, { passive: true });
      }
    }, 200);

    return () => {
      clearInterval(timer);
      if (rafId !== null) cancelAnimationFrame(rafId);
      if (scrollEl) scrollEl.removeEventListener('scroll', handleScroll);
    };
  }, [getPdfJsViewer]);

  // New document: reset the viewer; keep lastReported at 0 so the page sync effect
  // runs and applies `currentPage` (e.g. citation initial page) once `pagesinit` is done.
  useEffect(() => {
    lastReportedPage.current = 0;
    isViewerReady.current = false;
    // A citation scroll parked or scheduled for the previous document must not move this one.
    pendingCitationScroll.current = null;
    if (pendingScrollTimeoutRef.current !== null) {
      window.clearTimeout(pendingScrollTimeoutRef.current);
      pendingScrollTimeoutRef.current = null;
    }
    setViewerReady(false);
    setViewerReadyEpoch((n) => n + 1);
  }, [fileUrl, rangeSource]);

  // When toolbar prev/next (or any host-driven page change) updates `currentPage`,
  // use pdf.js `currentPageNumber` so navigation works for pages that are not yet
  // laid out the way `PdfHighlighter.scrollTo` expects (it calls `getPageView` for the dest).
  useEffect(() => {
    const targetPage = toValidPageNumber(pagination?.currentPage);
    if (!targetPage) return;
    if (!isViewerReady.current) return;

    const viewer = getPdfJsViewer();
    if (!viewer) return;
    const safeTargetPage = clampToPageBounds(
      targetPage,
      pagination?.totalPages,
      viewer.pagesCount,
    );
    if (safeTargetPage === lastReportedPage.current) return;

    isNavigating.current = true;
    try {
      viewer.currentPageNumber = safeTargetPage;
      lastReportedPage.current = safeTargetPage;
    } catch {
      // Ignore invalid-page throws during document/viewer transitions.
    }

    clearNavigatingSoon();
  }, [pagination?.currentPage, pagination?.totalPages, viewerReadyEpoch, clearNavigatingSoon, getPdfJsViewer]);

  // react-pdf-highlighter only applies `pdfScaleValue` on `pagesinit`; re-apply when
  // scale (or a new document) changes once the global pdf.js viewer is present.
  // No scale yet (the person has not zoomed): fit the page to the panel, never above 100 %,
  // so a phone shows the whole slide and a page that already fits stays as it was.
  // shortcut: react-pdf-highlighter re-applies `page-width` on resize without the 100 % cap; cap it there if a wide panel complains.
  const scale = pagination?.scale;
  const scaleValue = scale === undefined ? 'page-width' : String(scale);
  const onScaleChange = pagination?.onScaleChange;
  useEffect(() => {
    const viewer = getPdfJsViewer();
    if (!viewer) return;
    const container = viewer.container;
    if (container) {
      const isLaidOut =
        container.isConnected &&
        (container.offsetParent !== null || container.getClientRects().length > 0);
      if (!isLaidOut) return;
    }
    try {
      viewer.currentScaleValue = scaleValue;
      if (scale === undefined && typeof viewer.currentScale === 'number') {
        if (viewer.currentScale > 1) viewer.currentScaleValue = '1';
        onScaleChange?.(Math.round(viewer.currentScale * 100) / 100);
      }
    } catch {
      // Ignore transient pdf.js layout errors while the viewer is mounting/unmounting.
    }
  }, [scale, scaleValue, fileUrl, rangeSource, viewerReadyEpoch, onScaleChange, getPdfJsViewer]);

  // Scroll to a citation when activeCitationId changes or when highlights load.
  // If the viewer isn't ready yet (PDF still loading), park the scroll in
  // pendingCitationScroll and execute it from the scrollRef callback below.
  useEffect(() => {
    const targetHighlight = activeCitationId
      ? highlights.find((h) => h.id === activeCitationId)
      : undefined;
    if (!targetHighlight) {
      pendingCitationScroll.current = null;
      return;
    }

    if (!isViewerReady.current) {
      // Defer: execute once viewer signals ready via scrollRef
      pendingCitationScroll.current = targetHighlight;
      return;
    }

    const timer = setTimeout(() => {
      navigateToHighlightSafely(scrollViewerTo.current, targetHighlight);
    }, SCROLL_DELAY_MS);

    return () => clearTimeout(timer);
    // fileUrl: a new document re-parks its own matching citation after the reset above.
  }, [fileUrl, rangeSource, activeCitationId, highlights, navigateToHighlightSafely]);

  // Detect page count for pagination
  const handleDocumentLoaded = useCallback(
    (numPages: number) => {
      pagination?.onTotalPagesDetected?.(numPages);
    },
    [pagination],
  );

  if (!fileUrl && !rangeSource) {
    return (
      <Flex
        align="center"
        justify="center"
        direction="column"
        gap="3"
        style={{
          width: '100%',
          height: '100%',
          padding: 'var(--space-5)',
        }}
      >
        <MaterialIcon name="description" size={48} color="var(--olive-11)" />
        <Text size="2" color="gray" align="center">
          PDF file URL not available
        </Text>
        <Text size="1" color="gray" align="center">
          Unable to load preview for {fileName}
        </Text>
      </Flex>
    );
  }

  return (
    <Box
      className="file-preview-pdf-root"
      style={{
        width: '100%',
        minHeight: '100%',
        height: '100%',
        position: 'relative',
        overflow: 'hidden',
      }}
    >
      <OwnedPdfLoader
        url={rangeSource ? RANGE_MODE_URL : fileUrl}
        workerSrc={PDF_WORKER_SRC}
        {...PDF_LOADER_SAFE_OPTIONS}
        {...(rangeSource
          ? { rangeSource, ...RECORD_RANGE_LOADER_OPTIONS }
          : {})}
        beforeLoad={
          <Flex
            align="center"
            justify="center"
            style={{
              width: '100%',
              minHeight: '300px',
              padding: 'var(--space-5)',
            }}
          >
            <Text size="2" color="gray">
              Loading PDF...
            </Text>
          </Flex>
        }
        errorMessage={
          <Flex
            align="center"
            justify="center"
            direction="column"
            gap="3"
            style={{
              width: '100%',
              height: '100%',
              padding: 'var(--space-5)',
            }}
          >
            <MaterialIcon name="error_outline" size={48} color="var(--olive-11)" />
            <Text size="2" color="gray" align="center">
              Failed to load PDF file
            </Text>
            <Text size="1" color="gray" align="center">
              Unable to load preview for {fileName}
            </Text>
          </Flex>
        }
      >
        {(pdfDocument, rangeHandle) => (
          <>
            <PageCountReporter
              numPages={pdfDocument.numPages}
              onReport={handleDocumentLoaded}
            />
            {rangeSource && (
              <OpenedPageDrawnEffects
                pdfDocument={pdfDocument}
                transport={rangeSource}
                rangeHandle={rangeHandle}
                pagesKey={citedPagesKey}
                openedAt={activePage ?? toValidPageNumber(pagination?.currentPage)}
                ready={viewerReady}
                getViewer={getPdfJsViewer}
              />
            )}
            <CopyablePdfHighlighter
              ref={highlighterRef}
              pdfDocument={pdfDocument}
              enableAreaSelection={(event: MouseEvent) => event.altKey}
              onScrollChange={() => {}}
              scrollRef={(scrollTo) => {
                scrollViewerTo.current = scrollTo;
                if (!isViewerReady.current) {
                  isViewerReady.current = true;
                  setViewerReady(true);
                  setViewerReadyEpoch((n) => n + 1);
                }

                // Execute any citation scroll that was requested before the viewer was ready
                if (pendingCitationScroll.current) {
                  const highlight = pendingCitationScroll.current;
                  pendingCitationScroll.current = null;
                  if (pendingScrollTimeoutRef.current !== null) {
                    window.clearTimeout(pendingScrollTimeoutRef.current);
                  }
                  pendingScrollTimeoutRef.current = window.setTimeout(() => {
                    pendingScrollTimeoutRef.current = null;
                    navigateToHighlightSafely(scrollTo, highlight);
                  }, 100);
                }
              }}
              pdfScaleValue={scaleValue}
              onSelectionFinished={() => null}
              highlightTransform={(
                highlight,
                _index,
                setTip,
                hideTip,
                _viewportToScaled,
                _screenshot,
                _isScrolledTo,
              ) => {
                const isHighlighted =
                  activeCitationId !== null &&
                  activeCitationId === highlight.id;

                const isTextHighlight = !highlight.content?.image;
                const component = isTextHighlight ? (
                  <div
                    onClick={() => {
                      onHighlightClick?.(highlight.id);
                    }}
                    style={{
                      cursor: 'pointer',
                    }}
                  >
                    <Highlight
                      isScrolledTo={isHighlighted}
                      position={highlight.position}
                      comment={highlight.comment}
                    />
                  </div>
                ) : (
                  <AreaHighlight
                    isScrolledTo={isHighlighted}
                    highlight={highlight}
                    onChange={() => {}}
                  />
                );

                return (
                  <Popup
                    popupContent={<div />}
                    onMouseOver={() => {}}
                    onMouseOut={hideTip}
                    key={`${activeCitationId ?? 'none'}-${citationClickVersion ?? 0}`}
                  >
                    {component}
                  </Popup>
                );
              }}
              highlights={shownHighlights}
            />
          </>
        )}
      </OwnedPdfLoader>
    </Box>
  );
}

