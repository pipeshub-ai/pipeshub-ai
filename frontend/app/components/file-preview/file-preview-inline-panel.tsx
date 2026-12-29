'use client';

import { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex } from '@radix-ui/themes';
import { FilePreviewTabs } from './file-preview-tabs';
import { FilePreviewRenderer } from './renderers/file-preview-renderer';
import { FileDetailsTab } from './file-details-tab';
import { RecordMetadataPanel } from '@/app/(main)/record/components/record-metadata-panel';
import { CitationsPanel } from './citations-panel';
import { PdfToolbar } from './pdf-toolbar';
import { PreviewError } from './preview-error';
import { PreviewHeader } from './preview-header';
import { useCitationSync } from './use-citation-sync';
import { usePdfZoom } from './use-pdf-zoom';
import { formatFileSize, getTabsForSource, isNonFileRecord, tabAfterTabsChange, shouldShowPagination, resolvePreviewIconExtension } from './utils';
import { resolveWebUrl } from './resolve-web-url';
import { ResizeHandle } from './resize-handle';
import { useOrgHref } from '@/lib/navigation';
import type { FilePreviewProps, FilePreviewTab, PaginationControls } from './types';
import { useCitationsColumnResize } from './use-citations-column-resize';
import { PreviewLoader } from './preview-loader';

/**
 * Props for FilePreviewInlinePanel.
 *
 * Extends FilePreviewProps but drops Dialog-specific fields (`open`,
 * `onOpenChange`, `onExitFullscreen`). The component renders as a plain flex
 * column that fits any container — no Dialog wrapper, no mobile redirect.
 */
export interface FilePreviewInlinePanelProps
  extends Omit<FilePreviewProps, 'open' | 'onOpenChange' | 'onExitFullscreen'> {
  /** Called when the close (×) button is pressed. */
  onClose?: () => void;
  /**
   * When true, a left-edge resize strip is rendered so the Dialog shell can
   * expand/shrink the panel by dragging. Omit (or false) for split-pane mode
   * where the resize is managed externally by the parent.
   */
  showLeftEdgeResizeHandle?: boolean;
  /** Pointer-down handler for the left-edge resize strip. */
  onPointerDownLeftEdgeResize?: (e: React.PointerEvent) => void;
  /** Optional inline styles applied to the root container. */
  style?: React.CSSProperties;
}

/**
 * The body of the file-preview panel — header, tabs, renderer, citations —
 * without any Dialog wrapper or mobile detection. Used directly in the chat
 * split-pane layout, and also composed inside `FilePreviewSidebar`'s Dialog
 * shell.
 */
export function FilePreviewInlinePanel({
  source,
  file,
  defaultTab = 'preview',
  onClose,
  onToggleFullscreen,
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
  showLeftEdgeResizeHandle = false,
  onPointerDownLeftEdgeResize,
  style,
}: FilePreviewInlinePanelProps) {
  const { t } = useTranslation();
  const hasCitations = citations && citations.length > 0;
  const hasError = !isLoading && !!error;
  const canDownload =
    !!showDownload && !isLoading && !hasError && (!!file.blob || !!file.url);

  const externalWebUrl = resolveWebUrl(recordDetails?.record, file.webUrl);
  const linkedWebUrl = useOrgHref(externalWebUrl ?? undefined);

  const { citationsWidthPx, beginCitationsSplitResize } = useCitationsColumnResize();

  const [activeTab, setActiveTab] = useState<FilePreviewTab>(defaultTab);
  const [currentPage, setCurrentPage] = useState(initialPage ?? 1);
  const [totalPages, setTotalPages] = useState<number | null>(null);

  const zoom = usePdfZoom(file.id, file.url, initialPage);

  // Connector records such as Jira tickets open the source site from the web icon, so the
  // /record page's details are shown here instead of making users type the record URL.
  const showRecordDetails = !hideFileDetails && isNonFileRecord(recordDetails);

  const tabs = useMemo(
    () => getTabsForSource(source, { hideFileDetails, showRecordDetails }),
    [source, hideFileDetails, showRecordDetails],
  );
  const singleTab = tabs.filter((tab) => tab.visible).length <= 1;
  const fileType = (resolvePreviewIconExtension(recordDetails, file.sourceType ?? file.type, undefined) || file.name.split('.').pop() || '').toUpperCase();
  const fileFacts = [fileType, file.size ? formatFileSize(file.size) : ''].filter(Boolean).join(' · ');

  const paginationVisibility = shouldShowPagination(
    file.type,
    file.name,
    totalPages,
    isLoading,
    false,
  );

  // Reset pagination when the file changes
  useEffect(() => {
    setCurrentPage(initialPage ?? 1);
    setTotalPages(null);
  }, [file.id, file.url, initialPage]);

  // If the active tab disappears (e.g. artifacts have no file-details), fall back to preview
  useEffect(() => {
    const next = tabAfterTabsChange(activeTab, tabs);
    if (next !== activeTab) setActiveTab(next);
  }, [tabs, activeTab]);

  const handleTotalPagesDetected = useCallback((numPages: number) => {
    setTotalPages(numPages);
  }, []);

  const handleTabChange = (tab: FilePreviewTab) => setActiveTab(tab);

  const handlePrevPage = useCallback(() => setCurrentPage((prev) => Math.max(1, prev - 1)), []);

  // Stable ref for totalPages so handleNextPage callback stays stable
  const totalPagesRef = useRef(totalPages);
  useEffect(() => { totalPagesRef.current = totalPages; }, [totalPages]);

  const handleNextPage = useCallback(() => {
    if (totalPagesRef.current !== null) {
      setCurrentPage((prev) => Math.min(totalPagesRef.current!, prev + 1));
    }
  }, []);

  // Memoised so useCitationSync's stable ref picks up the same reference
  // across renders and doesn't re-trigger the re-seed effect unnecessarily.
  const handlePageChange = useCallback((page: number) => setCurrentPage(page), []);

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

  const paginationControls: PaginationControls = {
    currentPage,
    totalPages,
    onPageChange: handlePageChange,
    onTotalPagesDetected: handleTotalPagesDetected,
    scale: zoom.pdfScaleValue,
    onScaleChange: zoom.setPdfScale,
  };

  return (
    <Flex
      direction="column"
      style={{
        height: '100%',
        width: '100%',
        overflow: 'hidden',
        background: 'var(--color-background)',
        ...style,
      }}
    >
      <PreviewHeader
        file={file}
        recordDetails={recordDetails}
        // With no Details tab to hold them, the type and size sit under the name.
        facts={singleTab ? fileFacts : undefined}
        sourceUrl={linkedWebUrl}
        latestVersion={latestVersion}
        onVersionChange={onVersionChange}
        isSwitchingVersion={isSwitchingVersion}
        onChat={onChat}
        canDownload={canDownload}
        onDownload={onDownload}
        onToggleFullscreen={onToggleFullscreen}
        onClose={onClose}
        closeLabel={t('filePreview.closePreview')}
      />

      {/* ── Tabs: none for a lone Preview ── */}
      {!singleTab && (
      <Box
        style={{
          flexShrink: 0,
          padding: 'var(--space-3) var(--space-4) 0',
          display: 'flex',
          justifyContent: 'center',
        }}
      >
        <FilePreviewTabs tabs={tabs} activeTab={activeTab} onTabChange={handleTabChange} />
      </Box>
      )}

      {/* ── Content area (tab body + optional citations column) ──
          `position: relative` so the left-edge resize handle can use absolute positioning.
          `display: flex; flexDirection: column` so the inner row can use flex: 1 + minHeight: 0. */}
      <Box
        style={{
          flex: 1,
          minHeight: 0,
          minWidth: 0,
          position: 'relative',
          overflow: 'hidden',
          display: 'flex',
          flexDirection: 'column',
        }}
      >
        <Flex style={{ flex: 1, minHeight: 0, minWidth: 0, overflow: 'hidden', alignItems: 'stretch' }}>
          {/* Main preview / details body */}
          <Box
            style={{
              flex: 1,
              minHeight: 0,
              minWidth: 0,
              position: 'relative',
              display: 'flex',
              flexDirection: 'column',
              overflow: 'hidden',
              paddingLeft: 'var(--space-4)',
              paddingRight: 'var(--space-4)',
              paddingBottom: 'var(--space-2)',
              paddingTop: 'var(--space-2)',
            }}
          >
            {/* Tab content scroll area */}
            <Box
              style={{
                flex: 1,
                minHeight: 0,
                height: '100%',
                width: '100%',
                maxWidth: '100%',
                minWidth: 0,
                overflow: 'auto',
                boxSizing: 'border-box',
              }}
              className="file-preview-scroll-area keep-scrollbar"
            >
              {isLoading ? (
                <PreviewLoader />
              ) : hasError && activeTab === 'preview' ? (
                <PreviewError title={error} />
              ) : activeTab === 'preview' ? (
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
                  onHighlightClick={
                    hasCitations
                      ? (id: string) => {
                          const citation = citations?.find((c) => c.id === id);
                          if (citation) handleCitationClick(citation);
                        }
                      : undefined
                  }
                />
              ) : activeTab === 'file-details' ? (
                <FileDetailsTab recordDetails={recordDetails ?? null} />
              ) : activeTab === 'record-details' && recordDetails ? (
                <RecordMetadataPanel recordDetails={recordDetails} />
              ) : null}
            </Box>

            {/* Floating pagination / zoom controls */}
            {activeTab === 'preview' && paginationVisibility.shouldShow && (
              <PdfToolbar
                zoom={zoom}
                currentPage={currentPage}
                totalPages={totalPages}
                onPrevPage={handlePrevPage}
                onNextPage={handleNextPage}
              />
            )}
          </Box>

          {/* Citations panel — only on the Preview tab */}
          {hasCitations && activeTab === 'preview' && (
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

        {/* Left-edge resize strip — only rendered when inside the Dialog shell */}
        {showLeftEdgeResizeHandle && onPointerDownLeftEdgeResize && (
          <ResizeHandle
            label={t('filePreview.resizePreview')}
            onPointerDown={onPointerDownLeftEdgeResize}
            style={{ position: 'absolute', left: 0, top: 0, bottom: 0, zIndex: 'var(--z-float)' }}
          />
        )}
      </Box>
    </Flex>
  );
}
