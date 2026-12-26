'use client';

import React, { useCallback, useEffect, useMemo, useReducer, useRef, useState } from 'react';
import { useRouter } from 'next/navigation';
import { AlertDialog, Box, Flex, Text, IconButton, Button, Tooltip } from '@radix-ui/themes';
import { useThemeAppearance } from '@/app/components/theme-provider';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { FileIcon } from '@/app/components/ui/file-icon';
import { ICON_SIZES } from '@/lib/constants/icon-sizes';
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
import { touchTarget } from '@/app/components/ui/responsive';

const STILL_INDEXING = new Set(['NOT_STARTED', 'QUEUED', 'IN_PROGRESS', 'PAUSED']);
const RECORD_STATUS_POLL_MS = 10_000;

const ZOOM_MIN = 0.25;
const ZOOM_MAX = 3;
const ZOOM_STEP = 0.1;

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
  }, [recordId, rangeBlockedFor, revokeBlobUrl, openContent, t]);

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
        backgroundColor: 'var(--gray-1)',
      }}
    >
      <Flex
        align="center"
        justify="between"
        style={{
          flexShrink: 0,
          padding: isMobile ? 'var(--space-2) var(--space-3)' : 'var(--space-2) var(--space-4)',
          borderBottom: '1px solid var(--olive-4)',
          backgroundColor: 'var(--gray-2)',
          height: '64px',
        }}
      >
        <Flex align="center" gap="2" style={{ flex: 1, minWidth: 0 }}>
          {/* The record page has no sidebar, so Back is the way out at every width. */}
          <IconButton variant="ghost" color="gray" size="2" onClick={goBack} aria-label={t('common.back')} style={touchTarget(isMobile)}>
            <MaterialIcon name="chevron_left" size={24} color="var(--slate-11)" />
          </IconButton>
          <FileIcon extension={resolvePreviewIconExtension(recordDetails, fileType)} filename={fileName} mimeType={fileType} size={18} fallbackIcon="description" />
          <Text
            size="2"
            weight="medium"
            style={{
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
              color: 'var(--gray-12)',
            }}
          >
            {headerTitle}
          </Text>
        </Flex>
        <Flex align="center" gap="2" style={{ flexShrink: 0 }}>
          {!isLoading && !!recordDetails && !isAttachment && (
            <>
              {showReindexButton && (
              <Button
                variant="outline"
                color="gray"
                size="2"
                onClick={handleReindexClick}
                disabled={isReindexing}
                aria-label={reindexButtonLabel}
                style={touchTarget(isMobile)}
              >
                <MaterialIcon name="sync" size={ICON_SIZES.HEADER} />
                {!isMobile && reindexButtonLabel}
              </Button>
              )}
              {canDelete && (
                <Button
                  variant="outline"
                  color="red"
                  size="2"
                  onClick={() => setIsDeleteOpen(true)}
                  aria-label={t('recordView.deleteRecord')}
                  style={touchTarget(isMobile)}
                >
                  <MaterialIcon name="delete" size={ICON_SIZES.HEADER} />
                  {!isMobile && t('recordView.deleteRecord')}
                </Button>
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
            flex: isMobile ? '0 0 auto' : showZoom ? '1 1 72%' : '1 1 75%',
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
              padding: 'var(--space-6)',
              overflow: 'auto',
              overscrollBehavior: 'contain',
              background: 'linear-gradient(180deg, var(--gray-2) 0%, var(--gray-1) 100%)',
            }}
            className="keep-scrollbar"
          >
            {hasError ? (
              <Flex direction="column" align="center" justify="center" gap="3" style={{ padding: 'var(--space-6)' }}>
                <MaterialIcon name="error_outline" size={48} color="var(--red-11)" />
                <Text size="3" weight="medium" color="red">
                  {error}
                </Text>
              </Flex>
            ) : hasPreviewError ? (
              <Flex
                direction="column"
                align="center"
                justify="center"
                gap="4"
                style={{ width: '100%', height: '100%', minHeight: '280px', padding: 'var(--space-6)' }}
              >
                <MaterialIcon name="error_outline" size={48} color="var(--amber-11)" />
                <Flex direction="column" align="center" gap="1" style={{ maxWidth: '360px', textAlign: 'center' }}>
                  <Text size="3" weight="medium" style={{ color: 'var(--gray-12)' }}>
                    {fileName}
                  </Text>
                  <Text size="2" style={{ color: 'var(--gray-11)' }}>
                    {previewError}
                  </Text>
                </Flex>
                {hasDownloadableFile && (
                  <Button variant="solid" size="2" onClick={handleDownload}>
                    <MaterialIcon name="download" size={18} />
                    {t('recordView.download')}
                  </Button>
                )}
              </Flex>
            ) : !canPreview ? (
              <Flex
                direction="column"
                align="center"
                justify="center"
                gap="4"
                style={{ width: '100%', height: '100%', minHeight: '280px' }}
              >
                <Box
                  style={{
                    width: 72,
                    height: 72,
                    borderRadius: 'var(--radius-3)',
                    backgroundColor: 'var(--gray-3)',
                    border: '1px solid var(--olive-4)',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                  }}
                >
                  {recordDetails && isStreamableRecordType(recordDetails.record.recordType) ? (
                    <FileIcon
                      extension={resolvePreviewIconExtension(recordDetails, fileType)}
                      filename={fileName}
                      mimeType={fileType}
                      size={36}
                      fallbackIcon="description"
                    />
                  ) : (
                    <MaterialIcon
                      name={recordTypeIcon(recordDetails?.record.recordType ?? '')}
                      size={36}
                      color="var(--gray-11)"
                    />
                  )}
                </Box>

                <Flex direction="column" align="center" gap="1" style={{ maxWidth: '360px', textAlign: 'center' }}>
                  <Text
                    size="3"
                    weight="medium"
                    style={{
                      color: 'var(--gray-12)',
                      overflow: 'hidden',
                      textOverflow: 'ellipsis',
                      display: '-webkit-box',
                      WebkitLineClamp: 2,
                      WebkitBoxOrient: 'vertical',
                    }}
                  >
                    {fileName}
                  </Text>
                  <Box
                    style={{
                      backgroundColor: 'var(--gray-3)',
                      border: '1px solid var(--olive-4)',
                      borderRadius: 'var(--radius-2)',
                      padding: '2px var(--space-2)',
                    }}
                  >
                    <Text size="1" weight="medium" style={{ color: 'var(--gray-11)' }}>
                      {recordDetails?.record.recordType ?? ''}
                    </Text>
                  </Box>
                </Flex>

                {webUrl ? (
                  <Button variant="solid" size="2" onClick={handleOpenExternal}>
                    <MaterialIcon name="open_in_new" size={18} />
                    {t('recordView.openExternal')}
                  </Button>
                ) : (
                  <Text size="2" style={{ color: 'var(--gray-11)', textAlign: 'center', maxWidth: '280px' }}>
                    {t('recordView.previewUnavailable')}
                  </Text>
                )}
              </Flex>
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
            <Flex
              align="center"
              justify="center"
              gap="3"
              wrap="wrap"
              style={{
                position: 'absolute',
                bottom: 'var(--space-6)',
                left: '50%',
                transform: 'translateX(-50%)',
                padding: 'var(--space-2) var(--space-4)',
                backgroundColor: 'var(--gray-3)',
                border: '1px solid var(--olive-5)',
                borderRadius: 'var(--radius-full)',
                boxShadow: '0px 12px 32px rgba(0, 0, 0, 0.35)',
                maxWidth: 'calc(100% - var(--space-8))',
                zIndex: 20,
                isolation: 'isolate',
                pointerEvents: 'auto',
              }}
            >
              {paginationVisibility.shouldShow ? (
                <>
                  <Flex align="center" gap="2">
                    <IconButton
                      variant="ghost"
                      color="gray"
                      size="1"
                      onClick={handlePrevPage}
                      disabled={currentPage === 1}
                      style={{ width: 28, height: 28, padding: 0 }}
                      aria-label="Previous page"
                    >
                      <MaterialIcon name="chevron_left" size={ICON_SIZES.SECONDARY} />
                    </IconButton>
                    <Box
                      style={{
                        backgroundColor: 'var(--gray-4)',
                        border: '1px solid var(--olive-5)',
                        borderRadius: 'var(--radius-2)',
                        padding: '4px 12px',
                      }}
                    >
                      <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
                        {totalPages === null ? `${currentPage}/?` : `${currentPage}/${totalPages}`}
                      </Text>
                    </Box>
                    <IconButton
                      variant="ghost"
                      color="gray"
                      size="1"
                      onClick={handleNextPage}
                      disabled={totalPages === null || currentPage === totalPages}
                      style={{ width: 28, height: 28, padding: 0 }}
                      aria-label="Next page"
                    >
                      <MaterialIcon name="chevron_right" size={ICON_SIZES.SECONDARY} />
                    </IconButton>
                  </Flex>
                  <Box style={{ width: 1, alignSelf: 'stretch', backgroundColor: 'var(--olive-5)', flexShrink: 0 }} />
                </>
              ) : null}

              <Tooltip content={t('recordView.download')}>
                <Button aria-label={t('recordView.download')} variant="outline" color="gray" size="2" onClick={handleDownload}>
                  <MaterialIcon name="download" size={18} />
                </Button>
              </Tooltip>

              <Tooltip content={isFs ? t('recordView.exitFullscreen') : t('recordView.openFullscreen')}>
                <Button aria-label={isFs ? t('recordView.exitFullscreen') : t('recordView.openFullscreen')} variant="outline" color="gray" size="2" onClick={handleFullscreenToggle}>
                  <MaterialIcon name={isFs ? 'close_fullscreen' : 'open_in_full'} size={18} />
                </Button>
              </Tooltip>
            </Flex>
          )}
        </Box>

        {showZoom && !isMobile && (
          <Box
            style={{
              flex: '0 0 3%',
              minWidth: '44px',
              maxWidth: '56px',
              minHeight: 0,
              display: 'flex',
              flexDirection: 'column',
              borderLeft: '1px solid var(--olive-4)',
            }}
          >
            <ZoomActionBar
              zoomLevel={zoomLevel}
              onZoomIn={handleZoomIn}
              onZoomOut={handleZoomOut}
              onFitScreen={handleFitScreen}
              minZoom={ZOOM_MIN}
              maxZoom={ZOOM_MAX}
            />
          </Box>
        )}

        {isMobile && (
          <Button
            variant="ghost"
            color="gray"
            size="3"
            onClick={() => setMetadataOpen((o) => !o)}
            aria-expanded={metadataOpen}
            style={{ flexShrink: 0, justifyContent: 'space-between', margin: 0, padding: '0 var(--space-3)', borderRadius: 0, borderTop: '1px solid var(--olive-4)', minHeight: 44 }}
          >
            {t('recordView.tabRecordInformation')}
            <MaterialIcon name={metadataOpen ? 'expand_less' : 'expand_more'} size={20} />
          </Button>
        )}
        {(!isMobile || metadataOpen) && (
        <Box
          style={
            isMobile
              ? { flex: '0 0 auto', minHeight: 320, display: 'flex', flexDirection: 'column', borderTop: '1px solid var(--olive-4)' }
              : {
                  flex: '0 0 25%',
                  minWidth: 'min(320px, 100%)',
                  maxWidth: '440px',
                  minHeight: 0,
                  overflow: 'hidden',
                  display: 'flex',
                  flexDirection: 'column',
                  borderLeft: '1px solid var(--olive-4)',
                }
          }
        >
          {recordDetails ? (
            <RecordMetadataPanel recordDetails={recordDetails} />
          ) : hasError ? (
            <Flex align="center" justify="center" style={{ flex: 1, padding: 'var(--space-4)' }}>
              <Text size="2" color="gray" style={{ textAlign: 'center' }}>
                {error}
              </Text>
            </Flex>
          ) : null}
        </Box>
        )}
      </Flex>

      {/* Force Reindex Confirmation Dialog */}
      <AlertDialog.Root open={isForceReindexOpen} onOpenChange={setIsForceReindexOpen}>
        <AlertDialog.Content maxWidth="28rem">
          <AlertDialog.Title>
            <Flex align="center" gap="2">
              <MaterialIcon name="sync" size={20} />
              {t('recordView.forceReindexTitle', { defaultValue: 'Start force reindex?' })}
            </Flex>
          </AlertDialog.Title>
          <AlertDialog.Description size="2" style={{ color: 'var(--gray-11)' }}>
            {t('recordView.forceReindexDescription', {
              defaultValue:
                'This re-indexes the document from scratch and may incur extra cost. Use this when search results are stale, or the document is not searchable even after indexing is complete.',
            })}
          </AlertDialog.Description>
          <Flex gap="3" justify="end" style={{ marginTop: 'var(--space-4)' }}>
            <AlertDialog.Cancel>
              <Button variant="outline" color="gray">
                {t('action.cancel')}
              </Button>
            </AlertDialog.Cancel>
            <AlertDialog.Action>
              <Button
                variant="solid"
                color="jade"
                onClick={() => void handleForceReindex(true)}
                disabled={isReindexing}
              >
                <MaterialIcon name="sync" size={16} />
                {t('common.confirm', { defaultValue: 'Confirm' })}
              </Button>
            </AlertDialog.Action>
          </Flex>
        </AlertDialog.Content>
      </AlertDialog.Root>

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
