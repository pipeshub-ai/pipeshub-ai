'use client';

import { useState, useEffect, useCallback } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Button, Flex, Text, IconButton } from '@radix-ui/themes';
import { RelatedRecords } from '@/app/(main)/graph/components/related-records';
import { SegmentedTabs } from '@/app/components/ui/segmented-tabs';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { FileIcon } from '@/app/components/ui/file-icon';

import { ICON_SIZES } from '@/lib/constants/icon-sizes';
import { FilePreviewRenderer } from './renderers/file-preview-renderer';
import { CitationsPanel } from './citations-panel';
import { VersionSwitcher } from './version-switcher';
import { useCitationSync } from './use-citation-sync';
import { usePdfZoom } from './use-pdf-zoom';
import { downloadPreviewFile, shouldShowPagination, resolvePreviewIconExtension } from './utils';
import { resolveWebUrl } from './resolve-web-url';
import { useOrgHref } from '@/lib/navigation';
import { useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import {
  PDF_ZOOM_MAX,
  PDF_ZOOM_MIN,
} from './types';
import type { FilePreviewProps, PaginationControls } from './types';
import { useCitationsColumnResize } from './use-citations-column-resize';
import {
  PREVIEW_TOOLBAR_BAR,
  PREVIEW_TOOLBAR_BUTTON,
  PREVIEW_TOOLBAR_DIVIDER,
  PREVIEW_TOOLBAR_PAGE,
  PREVIEW_TOOLBAR_VALUE,
} from './preview-toolbar-styles';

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
  relatedRecordId,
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
  // The 24px header buttons keep their look but get a 44px tap area on touch screens.
  const headerButtonClass = belowDesktop ? 'touch-hit' : undefined;
  const [stackedView, setStackedView] = useState<'document' | 'citations'>('document');
  const showDocument = !stackCitations || stackedView === 'document';
  const [currentPage, setCurrentPage] = useState(initialPage ?? 1);
  const [totalPages, setTotalPages] = useState<number | null>(null);
  const { pdfScale, pdfScaleValue, setPdfScale, handlePdfZoomIn, handlePdfZoomOut, isZoomLocked, toggleZoomLock } =
    usePdfZoom(file.id, file.url, initialPage);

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
    scale: pdfScaleValue,
    onScaleChange: setPdfScale,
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
      style={{
        position: 'fixed',
        inset: 0,
        minHeight: 0,
        backgroundColor: 'var(--color-background)',
        display: 'flex',
        flexDirection: 'column',
        zIndex: 100,
      }}
    >
      {/* Header */}
      <Flex
        align="center"
        justify="between"
        style={{
          padding: 'var(--space-2) var(--space-3)',
          borderBottom: '1px solid var(--slate-6)',
          backdropFilter: 'var(--frost-filter-subtle)',
          backgroundColor: 'var(--color-panel-translucent)',
          height: '40px',
        }}
      >
        <Flex align="center" gap="2" style={{ flex: 1, minWidth: 0 }}>
          <FileIcon
            extension={resolvePreviewIconExtension(_recordDetails, file.type, file.sourceType)}
            filename={file.name}
            mimeType={file.type}
            size={16}
            fallbackIcon="description"
          />
          <Text 
            size="2" 
            weight="medium"
            style={{
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
            }}
          >
            {file.name}
          </Text>
          {linkedWebUrl && (
            <a
              href={linkedWebUrl}
              target="_blank"
              rel="noopener noreferrer"
              aria-label={t('filePreview.openNamedInSource', { name: file.name })}
              title={t('filePreview.openInSource')}
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                justifyContent: 'center',
                flexShrink: 0,
                color: 'var(--accent-11)',
                lineHeight: 0,
              }}
            >
              <MaterialIcon name="open_in_new" size={ICON_SIZES.HEADER} color="var(--accent-11)" />
            </a>
          )}
          {file.version !== undefined && onVersionChange && (
            <VersionSwitcher
              version={file.version}
              latestVersion={latestVersion ?? file.version}
              onVersionChange={onVersionChange}
              isSwitching={isSwitchingVersion}
            />
          )}
        </Flex>

        <Flex align="center" gap="2" style={{ flexShrink: 0 }}>
          {onChat && (
            <Button size="1" variant="soft" onClick={onChat} style={{ fontWeight: 500, gap: 'var(--space-1)', cursor: 'pointer' }}>
              <MaterialIcon name="assistant" size={16} />
              {t('kb.chatWithSelection')}
            </Button>
          )}
          {canDownload && (
            <IconButton
              variant="ghost"
              color="gray"
              size="2"
              onClick={() =>
                downloadPreviewFile({
                  name: file.name,
                  url: file.url,
                  blob: file.blob,
                  onDownload,
                })
              }
              className={headerButtonClass}
              style={{ margin: 0 }}
              title={t('action.download')}
            >
              <MaterialIcon name="download" size={ICON_SIZES.FILE_ICON_SMALL} />
            </IconButton>
          )}
          {onExitFullscreen && (
            <IconButton
              variant="ghost"
              color="gray"
              size="2"
              onClick={onExitFullscreen}
              className={headerButtonClass}
              style={{ margin: 0 }}
              title={t('recordView.exitFullscreen')}
            >
              <MaterialIcon name="close_fullscreen" size={ICON_SIZES.FILE_ICON_SMALL} />
            </IconButton>
          )}
          <IconButton
            variant="ghost"
            color="gray"
            size="2"
            onClick={onClose}
            className={headerButtonClass}
              style={{ margin: 0 }}
            title={t('common.close')}
          >
            <MaterialIcon name="close" size={ICON_SIZES.FILE_ICON_SMALL} />
          </IconButton>
        </Flex>
      </Flex>

      {relatedRecordId ? (
        <Box px="4" py="2">
          <RelatedRecords recordId={relatedRecordId} />
        </Box>
      ) : null}

      {stackCitations && (
        <Box style={{ padding: 'var(--space-2) var(--space-3)', borderBottom: '1px solid var(--slate-6)' }}>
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
            background: 'linear-gradient(180deg, var(--slate-2) 0%, var(--slate-1) 100%)',
            boxSizing: 'border-box',
          }}
          className="file-preview-scroll-area"
        >
          {isLoading ? (
            <Flex align="center" justify="center" style={{ flex: 1, minHeight: '12rem' }}>
              <div className="loading-spinner" />
            </Flex>
          ) : hasError ? (
            <Flex
              direction="column"
              align="center"
              justify="center"
              gap="3"
              style={{ padding: 'var(--space-6)' }}
            >
              <MaterialIcon name="error_outline" size={48} color="var(--red-11)" />
              <Text size="3" weight="medium" color="red">
                {error}
              </Text>
            </Flex>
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
            <Flex
              align="center"
              justify="center"
              gap="1"
              style={{
                position: 'absolute',
                bottom: 'var(--space-6)',
                left: '50%',
                transform: 'translateX(-50%)',
                ...PREVIEW_TOOLBAR_BAR,
                backgroundColor: 'var(--color-panel-solid)',
                border: '1px solid var(--slate-3)',
                borderRadius: 'var(--radius-1)',
                boxShadow: '0px 20px 28px 0px rgba(0, 0, 0, 0.15)',
                // Above .PdfHighlighter__highlight-layer (z-3) / tips (z-6); avoid PDF text/hit target stealing clicks
                zIndex: 20,
                isolation: 'isolate',
                pointerEvents: 'auto',
              }}
            >
              <IconButton
                variant="ghost"
                color="gray"
                size="1"
                onClick={handlePdfZoomOut}
                disabled={pdfScale <= PDF_ZOOM_MIN}
                style={PREVIEW_TOOLBAR_BUTTON}
                aria-label={t('chat.zoomOut')}
              >
                <MaterialIcon name="remove" size={ICON_SIZES.SECONDARY} />
              </IconButton>
              <Box style={PREVIEW_TOOLBAR_VALUE}>
                <Text
                  as="span"
                  size="2"
                  weight="medium"
                  style={{ color: 'var(--slate-11)' }}
                >
                  {Math.round(pdfScale * 100)}%
                </Text>
              </Box>
              <IconButton
                variant="ghost"
                color="gray"
                size="1"
                onClick={handlePdfZoomIn}
                disabled={pdfScale >= PDF_ZOOM_MAX}
                style={PREVIEW_TOOLBAR_BUTTON}
                aria-label={t('chat.zoomIn')}
              >
                <MaterialIcon name="add" size={ICON_SIZES.SECONDARY} />
              </IconButton>

              <IconButton
                variant="ghost"
                color="gray"
                size="1"
                onClick={toggleZoomLock}
                style={PREVIEW_TOOLBAR_BUTTON}
                title={isZoomLocked ? t('filePreview.unlockZoom') : t('filePreview.lockZoom')}
                aria-label={isZoomLocked ? t('filePreview.unlockZoom') : t('filePreview.lockZoom')}
                aria-pressed={isZoomLocked}
              >
                <MaterialIcon
                  name={isZoomLocked ? 'lock' : 'lock_open'}
                  size={ICON_SIZES.SECONDARY}
                  color={isZoomLocked ? 'var(--accent-11)' : undefined}
                />
              </IconButton>

              <Box style={PREVIEW_TOOLBAR_DIVIDER} aria-hidden />

              <IconButton
                aria-label={t('common.previousPage')}
                variant="ghost"
                color="gray"
                size="1"
                onClick={handlePrevPage}
                disabled={currentPage === 1}
                style={PREVIEW_TOOLBAR_BUTTON}
              >
                <MaterialIcon name="chevron_left" size={ICON_SIZES.SECONDARY} />
              </IconButton>

              <Box style={PREVIEW_TOOLBAR_PAGE}>
                <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
                  {totalPages === null ? `${currentPage}/?` : `${currentPage}/${totalPages}`}
                </Text>
              </Box>

              <IconButton
                aria-label={t('common.nextPage')}
                variant="ghost"
                color="gray"
                size="1"
                onClick={handleNextPage}
                disabled={totalPages === null || currentPage === totalPages}
                style={PREVIEW_TOOLBAR_BUTTON}
              >
                <MaterialIcon name="chevron_right" size={ICON_SIZES.SECONDARY} />
              </IconButton>
            </Flex>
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
            <Box
              role="separator"
              aria-orientation="vertical"
              aria-label={t('filePreview.resizeCitations')}
              onPointerDown={beginCitationsSplitResize}
              style={{
                width: '6px',
                flexShrink: 0,
                alignSelf: 'stretch',
                cursor: 'col-resize',
                touchAction: 'none',
                borderLeft: '1px solid var(--olive-3)',
                backgroundColor: 'transparent',
              }}
              onPointerEnter={(ev) => {
                ev.currentTarget.style.backgroundColor = 'var(--olive-4)';
              }}
              onPointerLeave={(ev) => {
                ev.currentTarget.style.backgroundColor = 'transparent';
              }}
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
