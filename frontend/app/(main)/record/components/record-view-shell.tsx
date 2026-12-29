'use client';

import React, { useCallback, useEffect, useMemo, useReducer, useRef, useState } from 'react';
import { useRouter } from 'next/navigation';
import { Box, Flex, Text } from '@radix-ui/themes';
import { IconButton } from '@/app/components/ui/icon-button';
import { Badge } from '@/app/components/ui/badge';
import { Button, type ButtonProps } from '@/app/components/ui/button';
import { EmptyState } from '@/app/components/ui/empty-state';
import { PreviewError } from '@/app/components/file-preview/preview-error';
import { PreviewPageControls, PreviewToolbar, PreviewToolbarDivider } from '@/app/components/file-preview/preview-toolbar';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';
import { useThemeAppearance } from '@/app/components/theme-provider';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { FileIcon } from '@/app/components/ui/file-icon';
import { FilePreviewRenderer } from '@/app/components/file-preview/renderers/file-preview-renderer';
import {
  isPresentationFile,
  isDocxFile,
  shouldShowPagination,
  resolvePreviewIconExtension,
  resolvePreviewMimeAfterStream,
} from '@/app/components/file-preview/utils';
import { resolveWebUrl } from '@/app/components/file-preview/resolve-web-url';
import { withCurrentOrgId } from '@/lib/navigation';
import type { PaginationControls } from '@/app/components/file-preview/types';
import { KnowledgeBaseApi } from '@/app/(main)/knowledge-base/api';
import { refusalMessage } from '@/lib/api/api-error';
import type { RecordRangeSource } from '@/lib/record-content/pdf-range-transport';
import { openPreviewRange } from '@/lib/record-content/open-preview-range';
import { openRecordContent, PartyLeftError, SessionEndedError, type Pending, type RecordLease, type Variant, type Grant } from '@/lib/record-content';
import {
  getReindexMenuOptions,
  getReindexNodeFromHubItem,
  isRecordReindexBlocked,
  requiresForceReindexConfirmation,
} from '@/app/(main)/knowledge-base/utils/reindex-label';
import { toast } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { isProcessedError } from '@/lib/api/api-error';
import { asSentence, describeFailure } from '@/lib/api/error-description';
import { NoAccessPage } from '@/app/components/feedback';
import type { RecordDetailsResponse } from '@/app/(main)/knowledge-base/types';
import { DeleteConfirmationDialog } from '@/app/(main)/knowledge-base/components/dialogs/delete-confirmation-dialog';
import { ReindexBlockedDialog } from '@/app/(main)/knowledge-base/components/dialogs/reindex-blocked-dialog';
import { RecordMetadataPanel } from './record-metadata-panel';
import { useSharedCitation } from '../hooks/use-shared-citation';
import { ZoomActionBar } from './zoom-action-bar';
import { LoadingScreen } from '@/app/components/ui/auth-guard';
import { canGoBackInApp } from '@/lib/electron';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { usePollWhile } from '@/lib/hooks/use-poll-while';
import { hasIndexingInFlight } from '@/app/(main)/knowledge-base/hooks/use-preparing-retry';

const STILL_INDEXING = new Set(['NOT_STARTED', 'QUEUED', 'IN_PROGRESS', 'PAUSED']);
const RECORD_STATUS_POLL_MS = 10_000;

const ZOOM_MIN = 0.25;
const ZOOM_MAX = 3;
const ZOOM_STEP = 0.1;

/** An action of the page's header: a button with its words, or just its icon on a phone. */
function HeaderAction({
  iconOnly,
  label,
  icon,
  ...button
}: { iconOnly: boolean; label: string; icon: string } & Pick<ButtonProps, 'intent' | 'onClick' | 'disabled'>) {
  return iconOnly ? (
    <IconButton size="md" icon={icon} aria-label={label} tooltip {...button} />
  ) : (
    <Button icon={icon} {...button}>
      {label}
    </Button>
  );
}

interface RecordViewShellProps {
  recordId: string;
}

function isStreamableRecordType(recordType: string): boolean {
  return recordType === 'FILE' || recordType === 'ARTIFACT';
}

/**
 * What failed, then why in the server's words (with its reference) when it wrote them for a reader.
 * Our own code's error text ("Cannot read properties of undefined", "Session ended") is never shown.
 */
function getErrorMessage(e: unknown, fallback: string): string {
  const reason = isProcessedError(e) ? describeFailure(e) : '';
  return reason ? `${asSentence(fallback)} ${reason}` : fallback;
}

/** Returns a Material icon name matching the record type. */
function recordTypeIcon(recordType: string): string {
  switch (recordType) {
    case 'EMAIL':
      return 'email';
    case 'TICKET':
      return 'confirmation_number';
    case 'WEBPAGE':
      return 'language';
    case 'MESSAGE':
      return 'chat';
    default:
      return 'description';
  }
}

/** How long the object URL of a download stays valid after the click. */
const DOWNLOAD_URL_LIFETIME_MS = 5 * 60 * 1000;

export function RecordViewShell({ recordId }: RecordViewShellProps) {
  const { t } = useTranslation();
  const router = useRouter();
  // Read after mount: the static export renders without `window`.
  const [showBack, setShowBack] = useState(false);
  useEffect(() => setShowBack(canGoBackInApp()), []);
  const isMobile = useIsMobile();
  const [metadataOpen, setMetadataOpen] = useState(false);
  const { appearance } = useThemeAppearance();
  const previewHostRef = useRef<HTMLDivElement>(null);
  const sharedCitation = useSharedCitation(recordId);
  // One array per citation: a new one each render would send the PDF back to the cited page on every page turn or zoom.
  const sharedCitations = useMemo(() => (sharedCitation ? [sharedCitation] : undefined), [sharedCitation]);

  const [recordDetails, setRecordDetails] = useState<RecordDetailsResponse | null>(null);
  const [fileName, setFileName] = useState('');
  const [fileUrl, setFileUrl] = useState('');
  const [fileBlob, setFileBlob] = useState<Blob | undefined>(undefined);
  // A large PDF read by byte ranges; `rangeBlockedFor` is the record whose range mode ended (it then opens whole).
  const [rangeSource, setRangeSource] = useState<RecordRangeSource | undefined>(undefined);
  const [rangeBlockedFor, setRangeBlockedFor] = useState<string | null>(null);
  const rangeRef = useRef<RecordRangeSource | null>(null);
  const [fileType, setFileType] = useState('');
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [noAccess, setNoAccess] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [loadAttempt, retryLoad] = useReducer((n: number) => n + 1, 0);

  const [currentPage, setCurrentPage] = useState(1);
  const [totalPages, setTotalPages] = useState<number | null>(null);
  const [isFs, setIsFs] = useState(false);
  const [zoomLevel, setZoomLevel] = useState(1);

  const [isDeleteOpen, setIsDeleteOpen] = useState(false);
  const [isForceReindexOpen, setIsForceReindexOpen] = useState(false);
  const [isReindexing, setIsReindexing] = useState(false);
  const [isReindexBlockedOpen, setIsReindexBlockedOpen] = useState(false);
  const [isDeleting, setIsDeleting] = useState(false);

  const leaseRef = useRef<RecordLease | null>(null);
  const pendingRef = useRef<Pending | null>(null);
  // Bumped whenever the page lets go of its content (unmount, record change): an open that lands after
  // that must not keep a lease nobody will release.
  const epochRef = useRef(0);

  // The page's hold on the cached content: dropping it lets the cache revoke the object URL.
  const revokeBlobUrl = useCallback(() => {
    epochRef.current += 1;
    rangeRef.current?.destroy();
    rangeRef.current = null;
    pendingRef.current?.leave();
    pendingRef.current = null;
    leaseRef.current?.release();
    leaseRef.current = null;
  }, []);

  const openContent = useCallback(
    async (id: string, variant: Variant, grant?: Grant | null) => {
      const epoch = epochRef.current;
      const pending = openRecordContent(id, variant, grant ?? undefined);
      pendingRef.current = pending;
      const lease = await pending.promise;
      if (epochRef.current !== epoch) {
        lease.release();
        throw new PartyLeftError();
      }
      pendingRef.current = null;
      leaseRef.current = lease;
      return lease;
    },
    [],
  );

  useEffect(() => {
    let cancelled = false;
    setIsLoading(true);
    setError(null);
    setNoAccess(false);
    setPreviewError(null);
    setRecordDetails(null);
    revokeBlobUrl();
    setFileUrl('');
    setFileBlob(undefined);
    setRangeSource(undefined);
    setFileName('');
    setFileType('');
    setCurrentPage(1);
    setTotalPages(null);

    (async () => {
      try {
        let details: RecordDetailsResponse;
        let grant: Grant | null = null;
        try {
          // No toast for a refusal: the server's words for a 403 ("not shared with this connected app") would confirm the record exists.
          ({ details, grant } = await KnowledgeBaseApi.getRecordDetailsForOpen(recordId, {
            suppressErrorToast: (e) => e.statusCode === 403 || e.statusCode === 404,
          }));
        } catch (detailsErr) {
          if (cancelled) return;
          // Only this request says "no access": a 403 or 404 from it looks the same on purpose (revoked, never held and
          // deleted must not be told apart). A failure of the preview or the stream below keeps its own handling.
          const status = (detailsErr as { statusCode?: number })?.statusCode;
          if (status === 403 || status === 404) {
            setNoAccess(true);
            setIsLoading(false);
            return;
          }
          throw detailsErr;
        }
        if (cancelled) return;

        const canPreviewRecord =
          isStreamableRecordType(details.record.recordType) &&
          details.record.previewRenderable !== false;

        const name = details.record.recordName || details.record.fileRecord?.name || 'Record';
        const resolvedType = details.record.mimeType || '';

        // Record metadata is independent of stream/preview success.
        setRecordDetails(details);
        setFileName(name);
        setFileType(resolvedType);

        if (!canPreviewRecord) {
          setIsLoading(false);
          return;
        }

        // A large PDF is read by the pages shown. Anything but a partial answer opens the whole record as usual.
        if (rangeBlockedFor !== recordId) {
          const epoch = epochRef.current;
          const opened = await openPreviewRange({
            recordId,
            record: details.record,
            grant,
            isStale: () => cancelled,
            onFallback: () => {
              if (epochRef.current === epoch) setRangeBlockedFor(recordId);
            },
          });
          if (cancelled) return;
          if (opened) {
            rangeRef.current = opened;
            setRangeSource(opened);
            setFileType('application/pdf');
            setIsLoading(false);
            return;
          }
        }

        const wantsPdfConversion = isPresentationFile(
          details.record.mimeType,
          details.record.recordName,
        );

        try {
          let blob: Blob;
          let usedPdfConversion = false;

          if (wantsPdfConversion) {
            try {
              blob = (await openContent(recordId, 'pdf', grant)).blob;
              usedPdfConversion = true;
            } catch (conversionErr) {
              // The page leaving or the session ending is not a failed conversion: do not stream the original for nobody.
              if (conversionErr instanceof PartyLeftError || conversionErr instanceof SessionEndedError) throw conversionErr;
              // The page may have gone while the failure was in flight: an original opened now would hold a lease nobody releases.
              if (cancelled) return;
              // Conversion failed — still fetch the original so download works.
              const lease = await openContent(recordId, 'original');
              blob = lease.blob;
              if (cancelled) return;
              const isDocx = isDocxFile(resolvedType, name);
              if (isDocx) {
                setFileBlob(blob);
                setFileUrl('');
              } else {
                setFileUrl(lease.url);
                setFileBlob(undefined);
              }
              setPreviewError(
                t('recordView.previewConversionFailed', {
                  defaultValue: 'Preview conversion failed. You can still download the file.',
                }),
              );
              setIsLoading(false);
              return;
            }
          } else {
            blob = (await openContent(recordId, 'original', grant)).blob;
          }

          if (cancelled) return;

          const previewMime = resolvePreviewMimeAfterStream(
            resolvedType,
            name,
            blob,
            usedPdfConversion,
          );
          const isDocx = isDocxFile(previewMime, name);
          const nextUrl = isDocx ? '' : (leaseRef.current?.url ?? '');

          setFileType(previewMime);
          setFileBlob(isDocx ? blob : undefined);
          setFileUrl(isDocx ? '' : nextUrl);
          setIsLoading(false);
        } catch (streamErr) {
          if (cancelled) return;
          setPreviewError(
            getErrorMessage(streamErr, t('recordView.previewUnavailable')),
          );
          setIsLoading(false);
        }
      } catch (e) {
        if (cancelled) return;
        setError(getErrorMessage(e, t('recordView.loadFailed')));
        setIsLoading(false);
      }
    })();

    return () => {
      cancelled = true;
    };
  }, [recordId, rangeBlockedFor, revokeBlobUrl, openContent, t, loadAttempt]);

  useEffect(() => () => revokeBlobUrl(), [revokeBlobUrl]);

  useEffect(() => {
    const onFs = () => setIsFs(Boolean(document.fullscreenElement));
    document.addEventListener('fullscreenchange', onFs);
    return () => document.removeEventListener('fullscreenchange', onFs);
  }, []);

  const handleTotalPagesDetected = useCallback((n: number) => {
    setTotalPages(n);
  }, []);

  const handlePageChange = useCallback((page: number) => {
    setCurrentPage(page);
  }, []);

  useEffect(() => {
    setCurrentPage(1);
    setTotalPages(null);
    setZoomLevel(1);
  }, [recordId, fileUrl, fileBlob, rangeSource]);

  const handlePrevPage = () => setCurrentPage((p) => Math.max(1, p - 1));
  const handleNextPage = () => {
    if (totalPages !== null) {
      setCurrentPage((p) => Math.min(totalPages, p + 1));
    }
  };

  const handleZoomIn = useCallback(() => {
    setZoomLevel((z) => Math.min(ZOOM_MAX, Math.round((z + ZOOM_STEP) * 100) / 100));
  }, []);

  const handleZoomOut = useCallback(() => {
    setZoomLevel((z) => Math.max(ZOOM_MIN, Math.round((z - ZOOM_STEP) * 100) / 100));
  }, []);

  const handleFitScreen = useCallback(() => {
    setZoomLevel(1);
  }, []);

  const paginationControls: PaginationControls = {
    currentPage,
    totalPages,
    onPageChange: handlePageChange,
    onTotalPagesDetected: handleTotalPagesDetected,
  };

  const paginationVisibility = shouldShowPagination(fileType, fileName, totalPages, isLoading, false);
  const hasError = !isLoading && !!error;
  const hasPreviewError = !isLoading && !!previewError;
  const hasDownloadableFile = Boolean(fileUrl || fileBlob || rangeSource);
  const headerTitle = recordDetails?.record.recordName || fileName || t('recordView.loading');
  const handleFullscreenToggle = async () => {
    const el = previewHostRef.current;
    if (!el) return;
    try {
      if (document.fullscreenElement) {
        await document.exitFullscreen();
      } else {
        await el.requestFullscreen();
      }
    } catch {
      // eslint-disable-next-line api-errors/no-toast-without-error -- the browser refused fullscreen, not an API call
      toast.error(t('recordView.fullscreenBlocked'));
    }
  };

  const handleDownload = useCallback(async () => {
    const mime = (recordDetails?.record?.mimeType ?? '').toLowerCase();
    if (mime === 'application/pdf' || (!mime && /\.pdf$/i.test(fileName))) {
      // A PDF preview may be the copy with its OCR text layer, and a range-mode one holds only the pages viewed: a
      // download is always the original file, read whole into an object URL of its own.
      try {
        await KnowledgeBaseApi.streamDownloadRecord(recordId, fileName);
      } catch {
        // apiClient has already shown the failure.
      }
      return;
    }
    let url = fileUrl;
    let created = false;
    const source = fileBlob;
    if (!url && source) {
      url = URL.createObjectURL(source);
      created = true;
    }
    if (!url) return;
    const a = document.createElement('a');
    a.href = url;
    a.download = fileName;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    // The browser reads the object URL after the click returns; a large file needs far longer than a moment.
    if (created) setTimeout(() => URL.revokeObjectURL(url), DOWNLOAD_URL_LIFETIME_MS);
  }, [fileUrl, fileBlob, fileName, recordDetails, recordId]);

  const handleReindexClick = () => {
    const indexingStatus = recordDetails?.record?.indexingStatus;
    const reindexNode = getReindexNodeFromHubItem({
      nodeType: 'record',
      indexingStatus,
      hasChildren: false,
      connector: recordDetails?.record?.connectorName,
    });
    if (isRecordReindexBlocked(reindexNode)) {
      setIsReindexBlockedOpen(true);
      return;
    }
    if (requiresForceReindexConfirmation(reindexNode)) {
      setIsForceReindexOpen(true);
    } else {
      void handleForceReindex(false);
    }
  };

  const watchIndexing = usePollWhile(
    hasIndexingInFlight([
      { indexingStatus: recordDetails?.record?.indexingStatus },
      { indexingStatus: recordDetails?.record?.extractionStatus },
      ...(recordDetails?.stageStates ?? []).map((stage) => ({ indexingStatus: stage.status })),
    ]),
    async () => {
      const updated = await KnowledgeBaseApi.getRecordDetails(recordId, { suppressErrorToast: true });
      // The page may have moved to another record while this was read.
      setRecordDetails((shown) => (shown?.record.id === updated.record.id ? updated : shown));
    },
  );

  // ``force`` is what the dialog displayed when it opened (a Force reindex of an indexed file): the status is not read
  // again here, so a reload while the dialog is open cannot turn a confirmed Force reindex into a plain one.
  const handleForceReindex = async (force: boolean) => {
    setIsReindexing(true);
    setIsForceReindexOpen(false);
    try {
      // A Force reindex re-parses and re-indexes the file: nothing stored is reused.
      await toast.promise(force ? KnowledgeBaseApi.reindexItem(recordId, 0, undefined, true) : KnowledgeBaseApi.reindexItem(recordId), {
        loading: t('recordView.reindexLoading'),
        success: t('recordView.reindexSuccess'),
        error: (err) => refusalMessage(err) ?? t('recordView.reindexError'),
      });
      watchIndexing();
      const updated = await KnowledgeBaseApi.getRecordDetails(recordId);
      setRecordDetails(updated);
    } catch {
      // error already shown via toast
    } finally {
      setIsReindexing(false);
    }
  };

  // The desktop app returns to the previous screen. A web tab opened from chat has no
  // in-app history, so it goes to the record's collection (or Collections).
  const kbId = recordDetails?.knowledgeBase?.id;
  const goBack = () =>
    showBack
      ? router.back()
      : router.push(kbId ? `/knowledge-base/?nodeType=app&nodeId=${encodeURIComponent(kbId)}` : '/knowledge-base/');

  const handleDeleteConfirm = async () => {
    setIsDeleting(true);
    try {
      await KnowledgeBaseApi.deleteRecord(recordId);
      setIsDeleteOpen(false);
      goBack();
    } catch (e) {
      toastApiFailure(e, t('recordView.deleteFailed'));
    } finally {
      setIsDeleting(false);
    }
  };

  const indexingStatus = recordDetails?.record?.indexingStatus;

  const [statusPollRetries, retryStatusPoll] = useReducer((n: number) => n + 1, 0);

  // Until the record is searchable, keep its status current without re-streaming the file.
  useEffect(() => {
    if (!recordId || !indexingStatus || !STILL_INDEXING.has(indexingStatus)) return;
    let cancelled = false;
    const timeoutId = window.setTimeout(async () => {
      try {
        const updated = await KnowledgeBaseApi.getRecordDetails(recordId);
        if (!cancelled) setRecordDetails(updated);
      } catch {
        // Not worth an error; try again on the next tick.
        if (!cancelled) retryStatusPoll();
      }
    }, RECORD_STATUS_POLL_MS);
    return () => {
      cancelled = true;
      window.clearTimeout(timeoutId);
    };
  }, [recordId, indexingStatus, recordDetails, statusPollRetries]);

  const getReindexButtonLabel = (status: string | undefined): string => {
    switch (status) {
      case 'COMPLETED':
        return t('recordView.forceReindex', { defaultValue: 'Force reindex' });
      case 'AUTO_INDEX_OFF':
      case 'NOT_STARTED':
        return t('recordView.startIndexing');
      case 'PAUSED':
        return t('recordView.resumeIndexing');
      default:
        return t('recordView.retryIndexing');
    }
  };

  const reindexButtonLabel = getReindexButtonLabel(indexingStatus);
  // Same rule as the file list's menu: no reindex for a file that cannot be indexed (an unsupported type or over the page limit).
  const showReindexButton =
    getReindexMenuOptions(
      getReindexNodeFromHubItem({
        nodeType: 'record',
        indexingStatus,
        hasChildren: false,
      }),
    ).length > 0;

  const isConnectorRecord = recordDetails?.record?.origin === 'CONNECTOR';
  // The server lets only owners and editors of the collection delete.
  const canDelete = !isConnectorRecord && ['OWNER', 'WRITER'].includes(recordDetails?.permissions?.[0]?.relationship ?? '');
  const isAttachment = recordDetails?.record?.connectorName?.toUpperCase() === 'ATTACHMENTS';

  const canPreview = recordDetails
    ? isStreamableRecordType(recordDetails.record.recordType) &&
    recordDetails.record.previewRenderable !== false
    : true;

  const showZoom =
    !isLoading && !hasError && !hasPreviewError && canPreview && hasDownloadableFile;

  const webUrl = recordDetails ? resolveWebUrl(recordDetails.record) : null;

  const handleOpenExternal = () => {
    if (webUrl) {
      window.open(withCurrentOrgId(webUrl), '_blank', 'noopener,noreferrer');
    }
  };



  if (isLoading) {
    return (
      <LoadingScreen />
    );
  }

  if (noAccess) return <NoAccessPage recordId={recordId} onBack={goBack} />;

  return (
    <Flex
      direction="column"
      data-appearance={appearance}
      style={{
        height: '100%',
        minHeight: 0,
        overflow: 'hidden',
        width: '100%',
        flex: 1,
        backgroundColor: 'var(--surface-raised)',
      }}
    >
      <Flex
        align="center"
        justify="between"
        gap="3"
        style={{
          flexShrink: 0,
          minHeight: 48,
          padding: '0 var(--space-3)',
          borderBottom: '1px solid var(--border-default)',
          backgroundColor: 'var(--surface-subtle)',
        }}
      >
        <Flex align="center" gap="2" style={{ flex: 1, minWidth: 0 }}>
          {/* The record page has no sidebar, so Back is the way out at every width. */}
          <IconButton size="md" icon="arrow_back" onClick={goBack} aria-label={t('common.back')} tooltip />
          <FileIcon extension={resolvePreviewIconExtension(recordDetails, fileType)} filename={fileName} mimeType={fileType} size={20} fallbackIcon="description" />
          <Text size="3" weight="medium" truncate title={headerTitle} style={{ color: 'var(--text-primary)' }}>
            {headerTitle}
          </Text>
        </Flex>
        <Flex align="center" gap="2" style={{ flexShrink: 0 }}>
          {!isLoading && !!recordDetails && !isAttachment && (
            <>
              {showReindexButton && (
                <HeaderAction
                  iconOnly={isMobile}
                  intent="secondary"
                  icon="sync"
                  label={reindexButtonLabel}
                  onClick={handleReindexClick}
                  disabled={isReindexing}
                />
              )}
              {canDelete && (
                <HeaderAction
                  iconOnly={isMobile}
                  intent="dangerQuiet"
                  icon="delete"
                  label={t('recordView.deleteRecord')}
                  onClick={() => setIsDeleteOpen(true)}
                />
              )}
            </>
          )}
        </Flex>
      </Flex>

      <Flex
        direction={isMobile ? 'column' : 'row'}
        align="stretch"
        style={{ flex: 1, minHeight: 0, overflow: isMobile ? 'auto' : 'hidden' }}
      >
        <Box
          ref={previewHostRef}
          style={{
            flex: isMobile ? '0 0 auto' : '1 1 75%',
            ...(isMobile ? { height: '70dvh', minHeight: 320 } : null),
            minWidth: 0,
            position: 'relative',
            display: 'flex',
            flexDirection: 'column',
          }}
        >
          <Box
            style={{
              flex: 1,
              minHeight: 0,
              display: 'flex',
              alignItems: 'stretch',
              justifyContent: 'center',
              padding: isMobile ? 'var(--space-3)' : 'var(--space-6)',
              overflow: 'auto',
              overscrollBehavior: 'contain',
              background: 'linear-gradient(180deg, var(--surface-subtle) 0%, var(--surface-raised) 100%)',
            }}
            className="keep-scrollbar"
          >
            {hasError ? (
              <PreviewError
                title={error}
                action={
                  <Button intent="secondary" icon="refresh" onClick={retryLoad}>
                    {t('action.tryAgain')}
                  </Button>
                }
              />
            ) : hasPreviewError ? (
              <PreviewError
                title={fileName}
                description={previewError}
                action={
                  hasDownloadableFile && (
                    <Button icon="download" onClick={handleDownload}>
                      {t('recordView.download')}
                    </Button>
                  )
                }
              />
            ) : !canPreview ? (
              <EmptyState
                icon={
                  recordDetails && isStreamableRecordType(recordDetails.record.recordType) ? (
                    <FileIcon
                      extension={resolvePreviewIconExtension(recordDetails, fileType)}
                      filename={fileName}
                      mimeType={fileType}
                      size={40}
                      fallbackIcon="description"
                    />
                  ) : (
                    <MaterialIcon
                      name={recordTypeIcon(recordDetails?.record.recordType ?? '')}
                      size={40}
                      color="var(--text-secondary)"
                    />
                  )
                }
                title={fileName}
                description={
                  <>
                    <Badge mt="1">
                      {t(`recordView.labels.recordTypes.${recordDetails?.record.recordType}`, {
                        defaultValue: recordDetails?.record.recordType ?? '',
                      })}
                    </Badge>
                    {!webUrl && <Box mt="2">{t('recordView.previewUnavailable')}</Box>}
                  </>
                }
                action={
                  webUrl && (
                    <Button icon="open_in_new" onClick={handleOpenExternal}>
                      {t('recordView.openExternal')}
                    </Button>
                  )
                }
              />
            ) : (
              <div
                style={{
                  zoom: zoomLevel,
                  ['--preview-zoom' as string]: zoomLevel,
                  display: 'flex',
                  alignItems: 'stretch',
                  justifyContent: 'center',
                  flex: 1,
                  // Without this a wide image widens the wrapper and its left edge is cut off.
                  minWidth: 0,
                }}
              >
                <FilePreviewRenderer
                  fileUrl={fileUrl}
                  fileName={fileName}
                  fileType={fileType}
                  fileBlob={fileBlob}
                  rangeSource={rangeSource}
                  webUrl={webUrl}
                  pagination={paginationControls}
                  citations={sharedCitations}
                  activeCitationId={sharedCitation?.id ?? null}
                />
              </div>
            )}
          </Box>

          {showZoom && (
            <PreviewToolbar style={{ bottom: 'var(--space-6)' }}>
              {paginationVisibility.shouldShow && (
                <>
                  <PreviewPageControls
                    currentPage={currentPage}
                    totalPages={totalPages}
                    onPrev={handlePrevPage}
                    onNext={handleNextPage}
                  />
                  <PreviewToolbarDivider />
                </>
              )}
              {!isMobile && (
                <ZoomActionBar
                  zoomLevel={zoomLevel}
                  onZoomIn={handleZoomIn}
                  onZoomOut={handleZoomOut}
                  onFitScreen={handleFitScreen}
                  minZoom={ZOOM_MIN}
                  maxZoom={ZOOM_MAX}
                />
              )}
              <IconButton icon="download" aria-label={t('recordView.download')} tooltip onClick={handleDownload} />
              <IconButton
                icon={isFs ? 'close_fullscreen' : 'open_in_full'}
                aria-label={isFs ? t('recordView.exitFullscreen') : t('recordView.openFullscreen')}
                tooltip
                onClick={handleFullscreenToggle}
              />
            </PreviewToolbar>
          )}
        </Box>

        {isMobile && recordDetails && (
          <Button
            intent="quiet"
            size="lg"
            iconEnd={metadataOpen ? 'expand_less' : 'expand_more'}
            onClick={() => setMetadataOpen((o) => !o)}
            aria-expanded={metadataOpen}
            style={{ justifyContent: 'space-between', padding: '0 var(--space-3)', borderRadius: 0, borderTop: '1px solid var(--border-default)' }}
          >
            {t('recordView.tabRecordInformation')}
          </Button>
        )}
        {recordDetails && (!isMobile || metadataOpen) && (
        <Box
          style={
            isMobile
              ? { flex: '0 0 auto', minHeight: 320, display: 'flex', flexDirection: 'column', borderTop: '1px solid var(--border-default)' }
              : {
                  flex: '0 0 25%',
                  minWidth: 'min(320px, 100%)',
                  maxWidth: '440px',
                  minHeight: 0,
                  overflow: 'hidden',
                  display: 'flex',
                  flexDirection: 'column',
                  borderLeft: '1px solid var(--border-default)',
                }
          }
        >
          <RecordMetadataPanel recordDetails={recordDetails} />
        </Box>
        )}
      </Flex>

      <ConfirmationDialog
        open={isForceReindexOpen}
        onOpenChange={setIsForceReindexOpen}
        confirmVariant="primary"
        title={t('recordView.forceReindexTitle', { defaultValue: 'Start force reindex?' })}
        message={t('recordView.forceReindexDescription', {
          defaultValue:
            'This re-indexes the document from scratch and may incur extra cost. Use this when search results are stale, or the document is not searchable even after indexing is complete.',
        })}
        confirmLabel={t('common.confirm', { defaultValue: 'Confirm' })}
        isLoading={isReindexing}
        onConfirm={() => void handleForceReindex(true)}
      />

      <ReindexBlockedDialog
        open={isReindexBlockedOpen}
        onOpenChange={setIsReindexBlockedOpen}
        connector={recordDetails?.record?.connectorName}
      />

      {/* Delete Confirmation Dialog */}
      <DeleteConfirmationDialog
        open={isDeleteOpen}
        onOpenChange={setIsDeleteOpen}
        onConfirm={handleDeleteConfirm}
        itemName={fileName}
        itemType="record"
        isDeleting={isDeleting}
      />
    </Flex>
  );
}
