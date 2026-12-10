/**
 * Copying text out of the PDF preview. pdf.js 4 reads `textLayerMode: 2` as ENABLE_PERMISSIONS, and in that mode
 * its text layer cancels every `copy` event without putting the selection on the clipboard: text could be selected
 * but Ctrl+C copied nothing, for scanned and text PDFs alike. react-pdf-highlighter 7 passes 2 (an older pdf.js
 * meaning), so the viewer the preview builds must not get it. The browser check is
 * tests/e2e/knowledge-base/pdf-preview-copy.spec.ts.
 */
import React from 'react';
import { describe, it, expect, vi } from 'vitest';
import { render, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

// pdf.js 4.10 `TextLayerMode` (web/ui_utils.js); the viewer module does not export it.
const TEXT_LAYER_ENABLE = 1;
const TEXT_LAYER_ENABLE_PERMISSIONS = 2;

const viewerOptions = vi.hoisted(() => [] as Array<Record<string, unknown>>);

vi.mock('pdfjs-dist/web/pdf_viewer.mjs', () => ({
  EventBus: class {
    on() {}
    off() {}
  },
  PDFLinkService: class {
    setDocument() {}
    setViewer() {}
  },
  LinkTarget: { BLANK: 2 },
  PDFViewer: class {
    constructor(options: Record<string, unknown>) {
      viewerOptions.push(options);
    }
    setDocument() {}
  },
}));

vi.mock('../owned-pdf-loader', () => ({
  OwnedPdfLoader: ({ children }: { children: (doc: unknown) => React.ReactNode }) => children({ numPages: 1 }),
}));

import { PDFRenderer } from '../pdf-renderer';

describe('PDF preview text layer', () => {
  it('builds the pdf.js viewer with a text layer that lets a selection be copied', async () => {
    render(
      <Theme>
        <PDFRenderer fileUrl="https://files.example/scan.pdf" fileName="scan.pdf" />
      </Theme>,
    );

    await waitFor(() => expect(viewerOptions).toHaveLength(1));
    const mode = viewerOptions[0].textLayerMode ?? TEXT_LAYER_ENABLE;
    expect(mode).not.toBe(TEXT_LAYER_ENABLE_PERMISSIONS);
    expect(mode).toBe(TEXT_LAYER_ENABLE);
    expect(viewerOptions[0].removePageBorders).toBe(true);
  });
});
