'use client';

import { useState, useEffect, useCallback } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex } from '@radix-ui/themes';
import { SegmentedTabs } from '@/app/components/ui/segmented-tabs';

import { FilePreviewRenderer } from './renderers/file-preview-renderer';
import { CitationsPanel } from './citations-panel';
import { PdfToolbar } from './pdf-toolbar';
import { PreviewError } from './preview-error';
import { PreviewHeader } from './preview-header';
import { useCitationSync } from './use-citation-sync';
import { usePdfZoom } from './use-pdf-zoom';
import { shouldShowPagination } from './utils';
import { resolveWebUrl } from './resolve-web-url';
import { PreviewLoader } from './preview-loader';
import { ResizeHandle } from './resize-handle';
import { useOrgHref } from '@/lib/navigation';
import { useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import type { FilePreviewProps, PaginationControls } from './types';
import { useCitationsColumnResize } from './use-citations-column-resize';

export function FilePreviewFullscreen({
  source: _source,
  file,
  defaultTab: _defaultTab = 'preview',
  onClose,
  onExitFullscreen,
  isLoading = false,
  error,
  recordDetails: _recordDetails,
  initialPage,
  highlightBox,
  citations,
  initialCitationId,
  jumpSeq,
  showDownload,
  onDownload,
  onChat,
  latestVersion,
  onVersionChange,
  isSwitchingVersion,
}: FilePreviewProps) {
  const { t } = useTranslation();
  const hasCitations = citations && citations.length > 0;
  const hasError = !isLoading && !!error;
  const canDownload =
    !!showDownload && !isLoading && !hasError && (!!file.blob || !!file.url);
  const externalWebUrl = resolveWebUrl(_recordDetails?.record, file.webUrl);
  const linkedWebUrl = useOrgHref(externalWebUrl ?? undefined);
  const { citationsWidthPx, beginCitationsSplitResize } = useCitationsColumnResize();
  // Below desktop a citations column leaves the document too narrow; show one at a time.
  const belowDesktop = useIsBelowDesktop();
  const stackCitations = belowDesktop && !!hasCitations;
  const [stackedView, setStackedView] = useState<'document' | 'citations'>('document');
  const showDocument = !stackCitations || stackedView === 'document';
  const [currentPage, setCurrentPage] = useState(initialPage ?? 1);
  const [totalPages, setTotalPages] = useState<number | null>(null);
  const zoom = usePdfZoom(file.id, file.url, initialPage);

  // Calculate pagination visibility
  const paginationVisibility = shouldShowPagination(
    file.type,
    file.name,
    totalPages,
    isLoading,
    false
  );

  // Reset pagination when file changes
  useEffect(() => {
    setCurrentPage(initialPage ?? 1);
    setTotalPages(null);
  }, [file.id, file.url, initialPage]);

  // Handle page detection callback from renderer
  const handleTotalPagesDetected = useCallback((numPages: number) => {
    setTotalPages(numPages);
  }, []);

  const handlePrevPage = () => {
    setCurrentPage(prev => Math.max(1, prev - 1));
  };

  const handleNextPage = () => {
    if (totalPages !== null) {
      setCurrentPage(prev => Math.min(totalPages, prev + 1));
    }
  };

  const handlePageChange = (page: number) => {
    setCurrentPage(page);
  };

  // Bidirectional citation ↔ page sync
  const {
    activeCitationId,
    citationClickVersion,
    highlightBox: syncHighlightBox,
    highlightPage: syncHighlightPage,
    handleCitationClick,
  } = useCitationSync({
    citations,
    currentPage,
    onPageChange: handlePageChange,
    initialHighlightBox: highlightBox,
    initialPage,
    initialCitationId,
    jumpSeq,
  });

  // Create pagination controls object
  const paginationControls: PaginationControls = {
    currentPage,
    totalPages,
    onPageChange: handlePageChange,
    onTotalPagesDetected: handleTotalPagesDetected,
    scale: zoom.pdfScaleValue,
    onScaleChange: zoom.setPdfScale,
  };

  const handleHighlightClick = useCallback(
    (id: string) => {
      const citation = citations?.find((c) => c.id === id);
      if (citation) handleCitationClick(citation);
    },
    [citations, handleCitationClick]
  );

  return (
    <Box
      className="fullscreen-view"
      style={{
        position: 'fixed',
        inset: 0,
        minHeight: 0,
        backgroundColor: 'var(--color-background)',
        display: 'flex',
        flexDirection: 'column',
        zIndex: 'var(--z-panel)',
      }}
    >
      <PreviewHeader
        file={file}
        recordDetails={_recordDetails}
        sourceUrl={linkedWebUrl}
        latestVersion={latestVersion}
        onVersionChange={onVersionChange}
        isSwitchingVersion={isSwitchingVersion}
        onChat={onChat}
        canDownload={canDownload}
        onDownload={onDownload}
        isFullscreen
        onToggleFullscreen={onExitFullscreen}
        onClose={onClose}
      />

      {stackCitations && (
        <Box style={{ padding: 'var(--space-2) var(--space-3)', borderBottom: '1px solid var(--border-subtle)' }}>
          <SegmentedTabs<'document' | 'citations'>
            fill
            value={stackedView}
            onValueChange={setStackedView}
            items={[
              { value: 'document', label: t('filePreview.preview') },
              { value: 'citations', label: t('chat.citations') },
            ]}
          />
        </Box>
      )}

      {/* Main Content Area */}
      <Flex style={{ flex: 1, overflow: 'hidden', minHeight: 0, minWidth: 0, alignItems: 'stretch' }}>
        {/* Left Side - Document Preview */}
        <Box
          style={{
            flex: 1,
            minWidth: 0,
            minHeight: 0,
            position: 'relative',
            display: showDocument ? 'flex' : 'none',
            flexDirection: 'column',
            alignItems: 'stretch',
            justifyContent: 'flex-start',
            padding: 'var(--space-6)',
            overflow: 'auto',
            background: 'linear-gradient(180deg, var(--surface-subtle) 0%, var(--surface-raised) 100%)',
            boxSizing: 'border-box',
          }}
          className="file-preview-scroll-area keep-scrollbar"
        >
          {isLoading ? (
            <PreviewLoader />
          ) : hasError ? (
            <PreviewError title={error} />
          ) : (
            <Box
              style={{
                width: '100%',
                maxWidth: '100%',
                minWidth: 0,
                minHeight: '100%',
                boxSizing: 'border-box',
              }}
            >
              <FilePreviewRenderer
                fileUrl={file.url}
                fileName={file.name}
                fileType={file.type}
                fileBlob={file.blob}
                rangeSource={file.rangeSource}
                webUrl={linkedWebUrl}
                previewRenderable={file.previewRenderable}
                pagination={paginationControls}
                highlightBox={hasCitations ? syncHighlightBox : highlightBox}
                highlightPage={hasCitations ? syncHighlightPage : undefined}
                citations={hasCitations ? citations : undefined}
                activeCitationId={hasCitations ? activeCitationId : undefined}
                citationClickVersion={hasCitations ? citationClickVersion : undefined}
                onHighlightClick={hasCitations ? handleHighlightClick : undefined}
              />
            </Box>
          )}

          {/* Floating Pagination - Bottom Center */}
          {paginationVisibility.shouldShow && (
            <PdfToolbar
              zoom={zoom}
              currentPage={currentPage}
              totalPages={totalPages}
              onPrevPage={handlePrevPage}
              onNextPage={handleNextPage}
              style={{ bottom: 'var(--space-6)' }}
            />
          )}
        </Box>

        {/* Citations — full-width view below desktop */}
        {stackCitations && (
          <Box
            style={{
              flex: 1,
              minWidth: 0,
              minHeight: 0,
              display: showDocument ? 'none' : 'flex',
              flexDirection: 'column',
            }}
          >
            <CitationsPanel
              citations={citations}
              activeCitationId={activeCitationId}
              onCitationClick={(citation) => {
                handleCitationClick(citation);
                setStackedView('document');
              }}
            />
          </Box>
        )}

        {/* Citations — resizable column */}
        {hasCitations && !stackCitations && (
          <>
            <ResizeHandle
              label={t('filePreview.resizeCitations')}
              onPointerDown={beginCitationsSplitResize}
              style={{ borderLeft: '1px solid var(--border-subtle)' }}
            />
            <Box
              style={{
                width: `${citationsWidthPx}px`,
                flexShrink: 0,
                minWidth: 0,
                height: '100%',
                minHeight: 0,
                display: 'flex',
                flexDirection: 'column',
              }}
            >
              <CitationsPanel
                citations={citations}
                activeCitationId={activeCitationId}
                onCitationClick={handleCitationClick}
              />
            </Box>
          </>
        )}


      </Flex>
    </Box>
  );
}
