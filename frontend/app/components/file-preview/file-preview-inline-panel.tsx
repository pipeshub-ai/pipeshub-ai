'use client';

import { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Button, Flex, Text, IconButton } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { FileIcon } from '@/app/components/ui/file-icon';
import { ICON_SIZES } from '@/lib/constants/icon-sizes';
import { FilePreviewTabs } from './file-preview-tabs';
import { FilePreviewRenderer } from './renderers/file-preview-renderer';
import { FileDetailsTab } from './file-details-tab';
import { RecordMetadataPanel } from '@/app/(main)/record/components/record-metadata-panel';
import { CitationsPanel } from './citations-panel';
import { VersionSwitcher } from './version-switcher';
import { useCitationSync } from './use-citation-sync';
import { usePdfZoom } from './use-pdf-zoom';
import { downloadPreviewFile, formatFileSize, getTabsForSource, isNonFileRecord, tabAfterTabsChange, shouldShowPagination, resolvePreviewIconExtension } from './utils';
import { resolveWebUrl } from './resolve-web-url';
import { useOrgHref } from '@/lib/navigation';
import { PDF_ZOOM_MAX, PDF_ZOOM_MIN } from './types';
import type { FilePreviewProps, FilePreviewTab, PaginationControls } from './types';
import { useCitationsColumnResize } from './use-citations-column-resize';
import {
  PREVIEW_TOOLBAR_BAR,
  PREVIEW_TOOLBAR_BUTTON,
  PREVIEW_TOOLBAR_DIVIDER,
  PREVIEW_TOOLBAR_PAGE,
  PREVIEW_TOOLBAR_VALUE,
} from './preview-toolbar-styles';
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

/** Radix ghost buttons have a negative margin equal to their padding; without this they overlap neighbours. */
const GHOST_NO_BLEED: React.CSSProperties = { margin: 0 };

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

  const { pdfScale, pdfScaleValue, setPdfScale, handlePdfZoomIn, handlePdfZoomOut, isZoomLocked, toggleZoomLock } =
    usePdfZoom(file.id, file.url, initialPage);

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
    scale: pdfScaleValue,
    onScaleChange: setPdfScale,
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
      {/* ── Header ── */}
      <Flex
        align="center"
        justify="between"
        style={{
          padding: '10px 12px 10px 14px',
          flexShrink: 0,
          borderBottom: '1px solid var(--olive-3)',
          // Translucent so a frosted host (the records preview sidebar) shows through
          background: 'var(--olive-a2)',
        }}
      >
        <Flex align="center" gap="2" style={{ flex: 1, minWidth: 0 }}>
          <FileIcon
            extension={resolvePreviewIconExtension(recordDetails, file.type, file.sourceType)}
            filename={file.name}
            mimeType={file.type}
            size={ICON_SIZES.FILE_ICON_LARGE}
            fallbackIcon="description"
          />
          <Flex direction="column" style={{ minWidth: 0 }}>
            <Text
              size="2"
              weight="medium"
              style={{
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
                color: 'var(--slate-12)',
              }}
            >
              {file.name}
            </Text>
            {/* With no Details tab to hold them, the type and size sit under the name. */}
            {singleTab && fileFacts && (
              <Text size="1" style={{ color: 'var(--text-secondary)', whiteSpace: 'nowrap' }}>
                {fileFacts}
              </Text>
            )}
          </Flex>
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
              <MaterialIcon name="open_in_new" size={ICON_SIZES.FILE_ICON_SMALL} color="var(--accent-11)" />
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

        <Flex align="center" gap="2">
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
              style={GHOST_NO_BLEED}
              onClick={() =>
                downloadPreviewFile({ name: file.name, url: file.url, blob: file.blob, onDownload })
              }
              title={t('action.download')}
            >
              <MaterialIcon name="download" size={ICON_SIZES.FILE_ICON_SMALL} color="var(--slate-11)" />
            </IconButton>
          )}

          {onToggleFullscreen && (
            <IconButton
              variant="ghost"
              color="gray"
              size="2"
              style={GHOST_NO_BLEED}
              onClick={onToggleFullscreen}
              title={t('recordView.openFullscreen')}
            >
              <MaterialIcon name="open_in_full" size={ICON_SIZES.FILE_ICON_SMALL} color="var(--slate-11)" />
            </IconButton>
          )}

          {onClose && (
            <IconButton variant="ghost" color="gray" size="2" style={GHOST_NO_BLEED} onClick={onClose} aria-label={t('filePreview.closePreview')}>
              <MaterialIcon name="close" size={ICON_SIZES.FILE_ICON_SMALL} color="var(--slate-11)" />
            </IconButton>
          )}
        </Flex>
      </Flex>

      {/* ── Tabs: none for a lone Preview ── */}
      {!singleTab && (
      <Box
        style={{
          flexShrink: 0,
          paddingTop: 'var(--space-4)',
          paddingLeft: 'var(--space-4)',
          paddingRight: 'var(--space-4)',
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
                <Flex
                  direction="column"
                  align="center"
                  justify="center"
                  gap="3"
                  style={{ height: '100%', padding: 'var(--space-6)' }}
                >
                  <MaterialIcon name="error_outline" size={48} color="var(--red-11)" />
                  <Text size="3" weight="medium" color="red">
                    {error}
                  </Text>
                </Flex>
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
              <Flex
                align="center"
                justify="center"
                gap="1"
                style={{
                  position: 'absolute',
                  bottom: 'var(--space-4)',
                  left: '50%',
                  transform: 'translateX(-50%)',
                  ...PREVIEW_TOOLBAR_BAR,
                  backgroundColor: 'var(--color-panel-solid)',
                  border: '1px solid var(--slate-3)',
                  borderRadius: 'var(--radius-1)',
                  boxShadow: '0px 20px 28px 0px rgba(0, 0, 0, 0.15)',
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
                  <Text as="span" size="2" weight="medium" style={{ color: 'var(--slate-11)' }}>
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

          {/* Citations panel — only on the Preview tab */}
          {hasCitations && activeTab === 'preview' && (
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

        {/* Left-edge resize strip — only rendered when inside the Dialog shell */}
        {showLeftEdgeResizeHandle && onPointerDownLeftEdgeResize && (
          <Box
            role="separator"
            aria-orientation="vertical"
            aria-label={t('filePreview.resizePreview')}
            onPointerDown={onPointerDownLeftEdgeResize}
            style={{
              position: 'absolute',
              left: 0,
              top: 0,
              bottom: 0,
              width: '6px',
              zIndex: 20,
              cursor: 'col-resize',
              touchAction: 'none',
            }}
            onPointerEnter={(ev) => {
              ev.currentTarget.style.backgroundColor = 'var(--olive-5)';
            }}
            onPointerLeave={(ev) => {
              ev.currentTarget.style.backgroundColor = 'transparent';
            }}
          />
        )}
      </Box>
    </Flex>
  );
}
