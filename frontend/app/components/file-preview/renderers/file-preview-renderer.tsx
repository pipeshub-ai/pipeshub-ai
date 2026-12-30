'use client';

import dynamic from 'next/dynamic';
import { ImageRenderer } from './image-renderer';
import { TextRenderer } from './text-renderer';
import { MarkdownRenderer } from './markdown-renderer';
import { BlocksRenderer } from './blocks-renderer';
import { MediaRenderer } from './media-renderer';
import { SpreadsheetRenderer } from './spreadsheet-renderer';
import { DocxRenderer } from './docx-renderer';
import { HtmlRenderer } from './html-renderer';
import { DocumentPreview, UnknownPreview } from './index';

// react-pdf-highlighter bundles pdfjs-dist which accesses `document` at module
// init — it must be excluded from the server bundle with ssr:false.
// PDFRenderer is intentionally NOT re-exported from ./index for the same reason.
const PDFRenderer = dynamic(() => import('./pdf-renderer').then((m) => m.PDFRenderer), { ssr: false });
import { getRendererType } from '../utils';
import type { FilePreviewRendererProps } from '../types';
import { ErrorBoundary, ErrorFallback } from '@/app/components/ui/error-boundary';

function FilePreviewRendererInner({ fileUrl, fileName, fileType, fileBlob, rangeSource, pagination, highlightBox, highlightPage, citations, activeCitationId, citationClickVersion, onHighlightClick, webUrl, previewRenderable }: FilePreviewRendererProps) {
  const rendererType = getRendererType(fileType || '', fileName);

  // Callers skip the stream for non-previewable records, so there is no content to
  // hand a renderer. Without this the type-matched renderer reports "File URL not
  // available" instead of the fallback panel with its "Open in Browser" link.
  if (previewRenderable === false && !fileUrl?.trim() && !fileBlob && !rangeSource) {
    return <UnknownPreview fileUrl={fileUrl} fileName={fileName} fileType={fileType} webUrl={webUrl} previewRenderable={previewRenderable} />;
  }

  switch (rendererType) {
    case 'pdf':
      // PDFs support pagination
      return <PDFRenderer fileUrl={fileUrl} fileName={fileName} rangeSource={rangeSource} pagination={pagination} highlightBox={highlightBox} highlightPage={highlightPage} citations={citations} activeCitationId={activeCitationId} citationClickVersion={citationClickVersion} onHighlightClick={onHighlightClick} />;
    case 'image':
      return <ImageRenderer fileUrl={fileUrl} fileName={fileName} citations={citations} activeCitationId={activeCitationId} citationClickVersion={citationClickVersion} onHighlightClick={onHighlightClick} />;
    case 'markdown':
      return <MarkdownRenderer fileUrl={fileUrl} fileName={fileName} citations={citations} activeCitationId={activeCitationId} citationClickVersion={citationClickVersion} onHighlightClick={onHighlightClick} />;
    case 'blocks':
      return <BlocksRenderer fileUrl={fileUrl} fileName={fileName} citations={citations} activeCitationId={activeCitationId} citationClickVersion={citationClickVersion} onHighlightClick={onHighlightClick} />;
    case 'html':
      return <HtmlRenderer fileUrl={fileUrl} fileName={fileName} citations={citations} activeCitationId={activeCitationId} citationClickVersion={citationClickVersion} onHighlightClick={onHighlightClick} />;
    case 'text':
      // Text files could support chunked pagination in the future
      return <TextRenderer fileUrl={fileUrl} fileName={fileName} fileType={fileType} citations={citations} activeCitationId={activeCitationId} citationClickVersion={citationClickVersion} onHighlightClick={onHighlightClick} />;
    case 'media':
      return <MediaRenderer fileUrl={fileUrl} fileName={fileName} fileType={fileType || ''} />;
    case 'spreadsheet':
      return <SpreadsheetRenderer fileUrl={fileUrl} fileName={fileName} fileType={fileType} citations={citations} activeCitationId={activeCitationId} citationClickVersion={citationClickVersion} onHighlightClick={onHighlightClick} />;
    case 'docx':
      return <DocxRenderer fileUrl={fileUrl} fileName={fileName} fileBlob={fileBlob} citations={citations} activeCitationId={activeCitationId} citationClickVersion={citationClickVersion} onHighlightClick={onHighlightClick} />;
    case 'document':
      return <DocumentPreview fileUrl={fileUrl} fileName={fileName} fileType={fileType} fileBlob={fileBlob} />;
    default:
      return <UnknownPreview fileUrl={fileUrl} fileName={fileName} fileType={fileType} webUrl={webUrl} previewRenderable={previewRenderable} />;
  }
}

export function FilePreviewRenderer(props: FilePreviewRendererProps) {
  return (
    <ErrorBoundary
      resetKeys={[props.fileUrl, props.fileName, props.rangeSource]}
      fallback={(error, reset) => <ErrorFallback error={error} reset={reset} compact />}
    >
      <div data-preview-renderer style={{ display: 'contents' }}>
        <FilePreviewRendererInner {...props} />
      </div>
    </ErrorBoundary>
  );
}
