/**
 * Closing the PDF preview must release its pdf.js viewer. pdf.js 4.10 `PDFViewer.setDocument(doc)` adds a `copy`
 * listener on `document`, bound to the viewer, and removes it only when the viewer is reset (`setDocument(null)` or
 * another document). react-pdf-highlighter 7 only unsubscribes its own listeners on unmount, so without a reset
 * `document` kept every closed viewer and all its page views alive.
 *
 * The reset must not break work still in flight at close: pdf.js answers each page fetch by looking up the page view
 * again, and react-pdf-highlighter renders one React root per page that reads the page views. Either one running
 * after the reset throws.
 */
import React from 'react';
import { describe, it, expect, afterEach, vi } from 'vitest';
import { render, waitFor, cleanup } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

type PageView = { pdfPage: unknown; div: HTMLElement; textLayer: { div: HTMLElement }; viewport: { width: number; height: number } };
type FakeDocument = { numPages: number; getPage: (n: number) => Promise<unknown> };
type FakeViewer = { documents: unknown[]; copies: number; errors: unknown[] };

const viewers = vi.hoisted(() => [] as FakeViewer[]);
// Called after a highlight layer's root has been asked to render, before React has rendered it.
const onHighlightRender = vi.hoisted(() => ({ current: null as null | (() => void) }));

vi.mock('pdfjs-dist/web/pdf_viewer.mjs', () => ({
  EventBus: class {
    #listeners = new Map<string, Set<(e: unknown) => void>>();
    on(name: string, fn: (e: unknown) => void) {
      if (!this.#listeners.has(name)) this.#listeners.set(name, new Set());
      this.#listeners.get(name)!.add(fn);
    }
    off(name: string, fn: (e: unknown) => void) {
      this.#listeners.get(name)?.delete(fn);
    }
    dispatch(name: string, e?: unknown) {
      for (const fn of [...(this.#listeners.get(name) ?? [])]) fn(e);
    }
  },
  PDFLinkService: class {
    setDocument() {}
    setViewer() {}
  },
  LinkTarget: { BLANK: 2 },
  // Holds what pdf.js holds: a document listener per document, aborted on a reset, page views that a reset drops, and
  // a fetch of every page whose answer looks its page view up again.
  PDFViewer: class {
    documents: unknown[] = [];
    copies = 0;
    errors: unknown[] = [];
    container: HTMLElement;
    eventBus: { dispatch: (name: string) => void };
    currentScaleValue = 'auto';
    currentPageNumber = 1;
    #abort: AbortController | null = null;
    #pages: PageView[] = [];
    #pagesPromise: Promise<void> | null = null;
    constructor(options: { container: HTMLElement; eventBus: { dispatch: (name: string) => void } }) {
      this.container = options.container;
      this.eventBus = options.eventBus;
      viewers.push(this);
    }
    get pagesPromise() {
      return this.#pagesPromise;
    }
    getPageView(index: number) {
      return this.#pages[index];
    }
    setDocument(doc: FakeDocument | null) {
      this.documents.push(doc);
      this.#abort?.abort();
      this.#abort = null;
      this.#pages.forEach((page) => page.div.remove());
      this.#pages = [];
      this.#pagesPromise = null;
      if (!doc) return;
      this.#abort = new AbortController();
      document.addEventListener('copy', () => { this.copies += 1; }, { signal: this.#abort.signal });
      this.#pages = Array.from({ length: doc.numPages }, () => {
        const div = document.createElement('div');
        const text = document.createElement('div');
        div.appendChild(text);
        (this.container.firstElementChild ?? this.container).appendChild(div);
        return { pdfPage: null, div, textLayer: { div: text }, viewport: { width: 100, height: 100 } };
      });
      const fetches = Array.from({ length: doc.numPages }, (_, i) =>
        doc.getPage(i + 1).then((page) => {
          try {
            this.#pages[i].pdfPage = page;
          } catch (error) {
            this.errors.push(error);
          }
        }),
      );
      this.#pagesPromise = Promise.allSettled(fetches).then(() => undefined);
      setTimeout(() => this.eventBus.dispatch('pagesinit'), 0);
    }
  },
}));

const loaded = vi.hoisted(() => ({ doc: null as unknown }));
vi.mock('../owned-pdf-loader', () => ({
  OwnedPdfLoader: ({ children }: { children: (doc: unknown) => React.ReactNode }) => children(loaded.doc),
}));

vi.mock('react-dom/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('react-dom/client')>();
  return {
    ...actual,
    createRoot: (container: Element, options?: Parameters<typeof actual.createRoot>[1]) => {
      const root = actual.createRoot(container, options);
      if (!container.classList.contains('PdfHighlighter__highlight-layer')) return root;
      return {
        render(element: React.ReactNode) {
          root.render(element);
          onHighlightRender.current?.();
        },
        unmount: () => root.unmount(),
      };
    },
  };
});

import { PDFRenderer } from '../pdf-renderer';

const CITATIONS = [{ id: 'c1', content: 'cited text', pageNumbers: [2] }];

function document2(getPage: (n: number) => Promise<unknown> = (n) => Promise.resolve({ n })): FakeDocument {
  return { numPages: 2, getPage };
}

/** Errors React or the page reports while the test runs. */
function collectErrors() {
  const errors: unknown[] = [];
  const onError = (event: ErrorEvent) => {
    errors.push(event.error ?? event.message);
    event.preventDefault();
  };
  const onUncaught = (error: unknown) => errors.push(error);
  window.addEventListener('error', onError);
  process.on('uncaughtException', onUncaught);
  const consoleError = vi.spyOn(console, 'error').mockImplementation((...args: unknown[]) => {
    errors.push(args[0]);
  });
  return {
    errors,
    stop() {
      window.removeEventListener('error', onError);
      process.off('uncaughtException', onUncaught);
      consoleError.mockRestore();
    },
  };
}

function renderPdf(citations?: typeof CITATIONS) {
  return render(
    <Theme>
      <PDFRenderer
        fileUrl="https://files.example/doc.pdf"
        fileName="doc.pdf"
        citations={citations}
        activeCitationId={citations ? 'c1' : null}
      />
    </Theme>,
  );
}

afterEach(() => {
  cleanup();
  viewers.length = 0;
  onHighlightRender.current = null;
});

describe('PDF preview unmount', () => {
  it('resets the pdf.js viewer so the document no longer holds it', async () => {
    loaded.doc = document2();
    const { unmount } = renderPdf();
    await waitFor(() => expect(viewers[0]?.documents).toEqual([loaded.doc]));
    const viewer = viewers[0];
    document.dispatchEvent(new Event('copy'));
    expect(viewer.copies).toBe(1);

    unmount();

    await waitFor(() => expect(viewer.documents.at(-1)).toBeNull());
    document.dispatchEvent(new Event('copy'));
    expect(viewer.copies).toBe(1);
  });

  it('waits for page fetches still unanswered at close before resetting the viewer', async () => {
    const answers: Array<() => void> = [];
    loaded.doc = document2((n) => new Promise((resolve) => answers.push(() => resolve({ n }))));
    const { unmount } = renderPdf();
    await waitFor(() => expect(answers).toHaveLength(2));
    const viewer = viewers[0];

    unmount();
    await new Promise((r) => setTimeout(r, 0));
    answers.forEach((answer) => answer());

    await waitFor(() => expect(viewer.documents.at(-1)).toBeNull());
    expect(viewer.errors).toEqual([]);
    document.dispatchEvent(new Event('copy'));
    expect(viewer.copies).toBe(0);
  });

  it('resets the viewer when the first page failed to load', async () => {
    loaded.doc = document2();
    const { unmount } = renderPdf();
    await waitFor(() => expect(viewers[0]?.documents).toEqual([loaded.doc]));
    const viewer = viewers[0];
    // pdf.js keeps pagesPromise rejected once page 1 fails while the viewer sets up.
    const failed = Promise.reject(new Error('page 1 failed'));
    failed.catch(() => undefined);
    Object.defineProperty(viewer, 'pagesPromise', { get: () => failed });

    unmount();

    await waitFor(() => expect(viewer.documents.at(-1)).toBeNull());
    document.dispatchEvent(new Event('copy'));
    expect(viewer.copies).toBe(0);
  });

  it('does not let a highlight layer render after the viewer was reset', async () => {
    loaded.doc = document2();
    let renders = 0;
    let armed = false;
    let closed = false;
    const view = renderPdf(CITATIONS);
    // Close the preview right after the library asks a highlight layer to render, before React renders it.
    onHighlightRender.current = () => {
      renders += 1;
      if (!armed || closed) return;
      closed = true;
      queueMicrotask(() => view.unmount());
    };
    await waitFor(() => expect(renders).toBeGreaterThan(0));
    const viewer = viewers[0] as FakeViewer & { eventBus: { dispatch: (name: string) => void } };
    const seen = collectErrors();
    try {
      armed = true;
      // pdf.js reports a drawn text layer from outside React, so the layer's render is scheduled, not run at once.
      setTimeout(() => viewer.eventBus.dispatch('textlayerrendered'), 0);
      await waitFor(() => expect(closed).toBe(true));
      await waitFor(() => expect(viewer.documents.at(-1)).toBeNull());
      await new Promise((r) => setTimeout(r, 50));
      expect(seen.errors).toEqual([]);
    } finally {
      seen.stop();
    }
  });
});
