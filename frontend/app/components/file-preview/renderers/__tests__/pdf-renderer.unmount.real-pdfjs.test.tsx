/**
 * The pdf.js behaviour the preview's unmount reset relies on, against the real pdf.js 4.10 viewer: `setDocument(doc)`
 * adds a `copy` listener on `document` bound to the viewer, `setDocument(null)` removes it, the reset does not throw
 * when the preview's loader has already destroyed the document or is still destroying it, and `pagesPromise` settles
 * once the page fetches still out when the document is destroyed have failed.
 */
import { describe, it, expect, vi } from 'vitest';

// jsdom has no ResizeObserver; PDFViewer builds one for its container.
(globalThis as unknown as { ResizeObserver: unknown }).ResizeObserver = class {
  observe() {}
  disconnect() {}
};
const pdfjs = (await import('pdfjs-dist/legacy/build/pdf.mjs')) as typeof import('pdfjs-dist');
(globalThis as unknown as { pdfjsLib: unknown }).pdfjsLib = pdfjs;
(globalThis as unknown as { pdfjsWorker: unknown }).pdfjsWorker = await import('pdfjs-dist/legacy/build/pdf.worker.mjs');
const { EventBus, PDFViewer } = await import('pdfjs-dist/legacy/web/pdf_viewer.mjs');

/** A two-page PDF with empty pages. */
function pdfBytes(): Uint8Array {
  let out = '%PDF-1.4\n';
  const offsets: number[] = [];
  const objects = [
    '<< /Type /Catalog /Pages 2 0 R >>',
    '<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>',
  ];
  objects.forEach((body, i) => {
    offsets.push(out.length);
    out += `${i + 1} 0 obj\n${body}\nendobj\n`;
  });
  const xref = out.length;
  out += `xref\n0 5\n0000000000 65535 f \n${offsets.map((o) => `${String(o).padStart(10, '0')} 00000 n \n`).join('')}`;
  out += `trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`;
  return new TextEncoder().encode(out);
}

/** A viewer showing a loaded document, and the abort signals of the `copy` listeners it put on `document`. */
async function openViewer(prepare?: (doc: import('pdfjs-dist').PDFDocumentProxy) => void) {
  const copyListeners: AbortSignal[] = [];
  const add = document.addEventListener.bind(document);
  document.addEventListener = ((type: string, listener: EventListener, options?: AddEventListenerOptions) => {
    if (type === 'copy' && options?.signal) copyListeners.push(options.signal);
    add(type, listener, options);
  }) as typeof document.addEventListener;
  const container = document.createElement('div');
  container.style.position = 'absolute';
  container.appendChild(document.createElement('div'));
  document.body.appendChild(container);
  const viewer = new PDFViewer({ container, eventBus: new EventBus() });
  const task = pdfjs.getDocument({ data: pdfBytes() });
  const doc = await task.promise;
  prepare?.(doc);
  viewer.setDocument(doc);
  try {
    for (let i = 0; i < 50 && copyListeners.length === 0; i++) await new Promise((r) => setTimeout(r, 20));
  } finally {
    document.addEventListener = add;
  }
  return { viewer, task, copyListeners, container };
}

describe('pdf.js viewer reset', () => {
  it('removes the document copy listener the viewer added', async () => {
    const { viewer, task, copyListeners, container } = await openViewer();
    expect(copyListeners).toHaveLength(1);
    expect(copyListeners[0].aborted).toBe(false);

    viewer.setDocument(null);

    expect(copyListeners[0].aborted).toBe(true);
    expect(viewer.pagesCount).toBe(0);
    await task.destroy();
    container.remove();
  });

  it('does not throw while the document is being destroyed or once it is', async () => {
    const pending = await openViewer();
    const destroying = pending.task.destroy();
    expect(() => pending.viewer.setDocument(null)).not.toThrow();
    expect(pending.copyListeners[0].aborted).toBe(true);
    await destroying;
    pending.container.remove();

    const done = await openViewer();
    await done.task.destroy();
    done.container.remove();
    expect(() => done.viewer.setDocument(null)).not.toThrow();
    expect(done.copyListeners[0].aborted).toBe(true);
  });

  it('settles pagesPromise once page fetches answered after the document was destroyed have failed', async () => {
    // The preview resets the viewer only after this promise settles: a page answered after a reset throws.
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
    let answer!: () => void;
    const held = new Promise<void>((resolve) => {
      answer = resolve;
    });
    const { viewer, task, container } = await openViewer((doc) => {
      const getPage = doc.getPage.bind(doc);
      doc.getPage = (n: number) => (n === 1 ? getPage(n) : held.then(() => getPage(n)));
    });
    try {
      let settled = false;
      const pages = viewer.pagesPromise.then(() => {
        settled = true;
      });
      expect(settled).toBe(false);

      await task.destroy();
      answer();
      await pages;

      expect(() => viewer.setDocument(null)).not.toThrow();
      expect(consoleError).toHaveBeenCalledWith(expect.stringContaining('Unable to get page 2'), expect.anything());
    } finally {
      container.remove();
      consoleError.mockRestore();
    }
  });
});
