'use client';

import { useState, useEffect, useCallback, useRef } from 'react';
import { Box, Flex, Text } from '@radix-ui/themes';
import { FilePreviewRenderer } from './renderers/file-preview-renderer';
import { FileDetailsTab } from './file-details-tab';
import { CitationCard } from './citations-panel';
import { useTranslation } from 'react-i18next';
import { PdfToolbar } from './pdf-toolbar';
import { PreviewError } from './preview-error';
import { PreviewHeader } from './preview-header';
import { useCitationSync } from './use-citation-sync';
import { usePdfZoom } from './use-pdf-zoom';
import { getRendererType, shouldShowPagination } from './utils';
import { resolveWebUrl } from './resolve-web-url';
import { useOrgHref } from '@/lib/navigation';
import type { FilePreviewProps, PaginationControls, PreviewCitation } from './types';
import { PreviewLoader } from './preview-loader';
import { Button } from '@/app/components/ui/button';
import { IconButton } from '@/app/components/ui/icon-button';

export function FilePreviewMobile({
  file,
  onOpenChange,
  isLoading = false,
  error,
  recordDetails,
  initialPage,
  highlightBox,
  citations,
  initialCitationId,
  jumpSeq,
  hideFileDetails,
  showDownload,
  onDownload,
  onChat,
  latestVersion,
  onVersionChange,
  isSwitchingVersion,
  defaultTab,
}: FilePreviewProps) {
  const { t } = useTranslation();
  const hasCitations = citations && citations.length > 0;
  const hasError = !isLoading && !!error;
  const canDownload =
    !!showDownload && !isLoading && !hasError && (!!file.blob || !!file.url);
  const externalWebUrl = resolveWebUrl(recordDetails?.record, file.webUrl);
  const linkedWebUrl = useOrgHref(externalWebUrl ?? undefined);
  const [showFileInfo, setShowFileInfo] = useState(defaultTab === 'file-details' && !hideFileDetails);
  const [showCitationsSheet, setShowCitationsSheet] = useState(false);
  const [currentPage, setCurrentPage] = useState(initialPage ?? 1);
  const [totalPages, setTotalPages] = useState<number | null>(null);
  const zoom = usePdfZoom(file.id, file.url, initialPage);

  const cardRefs = useRef<Map<string, HTMLDivElement>>(new Map());

  // Pagination visibility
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

  const handleTotalPagesDetected = useCallback((numPages: number) => {
    setTotalPages(numPages);
  }, []);

  const handlePageChange = (page: number) => {
    setCurrentPage(page);
  };

  const handlePrevPage = () => {
    setCurrentPage(prev => Math.max(1, prev - 1));
  };

  const handleNextPage = () => {
    if (totalPages !== null) {
      setCurrentPage(prev => Math.min(totalPages, prev + 1));
    }
  };

  // Bidirectional citation <-> page sync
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

  // Auto-scroll active citation into view in bottom sheet
  useEffect(() => {
    if (!activeCitationId || !showCitationsSheet) return;
    const timer = setTimeout(() => {
      const el = cardRefs.current.get(activeCitationId);
      if (el) {
        el.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      }
    }, 350);
    return () => clearTimeout(timer);
  }, [activeCitationId, showCitationsSheet]);

  const handleCitationCardClick = (citation: PreviewCitation) => {
    handleCitationClick(citation);
  };

  const paginationControls: PaginationControls = {
    currentPage,
    totalPages,
    onPageChange: handlePageChange,
    onTotalPagesDetected: handleTotalPagesDetected,
    scale: zoom.pdfScaleValue,
    onScaleChange: zoom.setPdfScale,
  };

  const handleClose = () => {
    onOpenChange?.(false);
  };

  return (
    <Box
      className="fullscreen-view"
      style={{
        position: 'fixed',
        inset: 0,
        zIndex: 'var(--z-panel)',
        display: 'flex',
        flexDirection: 'column',
        background: 'linear-gradient(180deg, var(--surface-subtle) 0%, var(--surface-raised) 100%)',
      }}
    >
      <PreviewHeader
        file={file}
        recordDetails={recordDetails}
        latestVersion={latestVersion}
        onVersionChange={onVersionChange}
        isSwitchingVersion={isSwitchingVersion}
        onInfo={hideFileDetails ? undefined : () => setShowFileInfo(true)}
        onChat={onChat}
        canDownload={canDownload}
        onDownload={onDownload}
        onClose={handleClose}
      />

      {/* Content */}
      <Flex direction="column" style={{ flex: 1, minHeight: 0, overflow: 'hidden', position: 'relative' }}>
        {showFileInfo ? (
          /* File Information View */
          <Flex
            direction="column"
            style={{ height: '100%', overflow: 'auto' }}
            className="file-preview-scroll-area keep-scrollbar"
          >
            {/* Back button header */}
            <Flex
              align="center"
              gap="1"
              style={{
                padding: 'var(--space-3) var(--space-2)',
                flexShrink: 0,
              }}
            >
              <IconButton
                icon="chevron_left"
                aria-label={t('common.back')}
                onClick={() => setShowFileInfo(false)}
               />
              <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
                {t('filePreview.fileInformation')}
              </Text>
            </Flex>

            {/* File details */}
            <Box style={{ padding: '0 var(--space-4) var(--space-4)', flex: 1 }}>
              <FileDetailsTab recordDetails={recordDetails ?? null} />
            </Box>
          </Flex>
        ) : (
          /* Document Preview */
          <Box
            style={{
              height: showCitationsSheet ? '45vh' : '100%',
              width: '100%',
              maxWidth: '100%',
              minWidth: 0,
              overflow: 'auto',
              position: 'relative',
              transition: 'height var(--motion-control) var(--motion-ease)',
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
                  // The PDF viewer fills its parent (height: 100%) and draws no pages without a
                  // definite height. Other previews keep an auto height so long ones scroll here.
                  height: getRendererType(file.type || '', file.name) === 'pdf' ? '100%' : undefined,
                  minHeight: '100%',
                  width: '100%',
                  maxWidth: '100%',
                  minWidth: 0,
                  padding: 'var(--space-2)',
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
                  onHighlightClick={hasCitations ? (id: string) => {
                    const citation = citations?.find((c) => c.id === id);
                    if (citation) handleCitationCardClick(citation);
                  } : undefined}
                />
              </Box>
            )}

            {/* Floating pagination controls */}
            {paginationVisibility.shouldShow && !showCitationsSheet && (
              <PdfToolbar
                zoom={zoom}
                currentPage={currentPage}
                totalPages={totalPages}
                onPrevPage={handlePrevPage}
                onNextPage={handleNextPage}
                style={hasCitations ? { bottom: 64 } : undefined}
              />
            )}

            {/* "View Citations" floating button */}
            {hasCitations && !showCitationsSheet && (
              <Button
                intent="secondary"
                icon="format_quote"
                onClick={() => setShowCitationsSheet(true)}
                style={{
                  position: 'absolute',
                  bottom: 'var(--space-4)',
                  left: '50%',
                  transform: 'translateX(-50%)',
                  background: 'var(--color-panel-solid)',
                  boxShadow: 'var(--shadow-4)',
                  zIndex: 'var(--z-float)',
                }}
              >
                {t('filePreview.viewCitations')}
              </Button>
            )}
          </Box>
        )}

        {/* Citations Bottom Sheet */}
        {hasCitations && showCitationsSheet && !showFileInfo && (
          <Box
            style={{
              flexShrink: 0,
              height: '55vh',
              backdropFilter: 'var(--frost-filter)',
              backgroundColor: 'var(--surface-subtle)',
              borderTop: '1px solid var(--border-subtle)',
              borderTopLeftRadius: 'var(--radius-2)',
              borderTopRightRadius: 'var(--radius-2)',
              display: 'flex',
              flexDirection: 'column',
              overflow: 'hidden',
              padding: 'var(--space-4)',
            }}
          >
            {/* Sheet Header */}
            <Flex
              align="center"
              justify="between"
              style={{ flexShrink: 0, marginBottom: 'var(--space-2)' }}
            >
              <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
                {t('chat.citations')}
              </Text>
              <IconButton
                size="md"
                icon="close"
                aria-label={t('common.close')}
                onClick={() => setShowCitationsSheet(false)}
               />
            </Flex>

            {/* Citation Cards */}
            <Flex
              direction="column"
              gap="2"
              className="file-preview-scroll-area keep-scrollbar"
              style={{ flex: 1, overflow: 'auto'}}
            >
              {citations!.map((citation, index) => (
                <CitationCard
                  key={citation.id}
                  ref={(el: HTMLDivElement | null) => {
                    if (el) cardRefs.current.set(citation.id, el);
                    else cardRefs.current.delete(citation.id);
                  }}
                  citation={citation}
                  index={index + 1}
                  isActive={activeCitationId === citation.id}
                  onClick={() => handleCitationCardClick(citation)}
                />
              ))}
            </Flex>
          </Box>
        )}
      </Flex>
    </Box>
  );
}
