'use client';

import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Flex, Text, Tooltip } from '@radix-ui/themes';
import { IconButton } from '@/app/components/ui/icon-button';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { FileIcon } from '@/app/components/ui/file-icon';
import { formatFileSize } from '@/app/components/file-preview/utils';
import { getIndexStatusIcon } from '@/lib/utils/index-status-icon';
import { KnowledgeHubApi, KnowledgeBaseApi } from '@/knowledge-base/api';
import type { KnowledgeHubNode } from '@/knowledge-base/types';
import { ProjectApi } from '@/chat/project-api';
import { toastApiFailure } from '@/lib/api/error-toast';
import { useKbStreamUpload } from '../hooks/use-kb-stream-upload';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { Notice } from '@/app/components/ui/notice';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';
import { checkUploadReady } from '@/lib/api/upload-readiness';

const FILES_LIST_LIMIT = 100;

/** The list shows a file some seconds after its upload has finished, so it is read again until the new files are in it. */
const RELOAD_AFTER_UPLOAD_MS = [2_000, 3_000, 5_000, 10_000];

const INDEX_STATUS_COLOR: Record<string, string> = {
  COMPLETED: 'var(--emerald-11)',
  IN_PROGRESS: 'var(--amber-11)',
  QUEUED: 'var(--blue-11)',
  FAILED: 'var(--red-11)',
  FILE_TYPE_NOT_SUPPORTED: 'var(--red-11)',
  PASSWORD_PROTECTED: 'var(--amber-11)',
};

const INDEX_STATUS_LABEL_KEY: Record<string, string> = {
  COMPLETED: 'kb.indexingStatus.completed',
  IN_PROGRESS: 'kb.indexingStatus.inProgress',
  QUEUED: 'kb.indexingStatus.queued',
  NOT_STARTED: 'kb.indexingStatus.notStarted',
  FAILED: 'kb.indexingStatus.failed',
  FILE_TYPE_NOT_SUPPORTED: 'kb.indexingStatus.fileTypeNotSupported',
  AUTO_INDEX_OFF: 'kb.indexingStatus.manualIndexing',
  PAUSED: 'kb.indexingStatus.paused',
  EMPTY: 'kb.indexingStatus.empty',
  ENABLE_MULTIMODAL_MODELS: 'kb.indexingStatus.needsMultimodalModel',
  SKIPPED: 'kb.indexingStatus.skipped',
};

interface FilesCardProps {
  projectId: string;
  linkedKnowledgeBaseId: string | null | undefined;
  canEdit: boolean;
  /** False when the editor role comes only from a team. The collection then goes by the person's role inside that team, and a plain team member may only read. */
  isDirectEditor?: boolean;
  /** Called once the first upload lazily creates the project's hidden KB, so the parent's `project` state stays in sync. */
  onKbCreated: (kbId: string) => void;
  /** Reports the current file count + total size so the parent's "Project setup" row can show them without a second fetch. */
  onSummaryChange?: (summary: { count: number; totalBytes: number }) => void;
}

/** The file row's indexing icon, named for screen readers and explained on hover/focus. */
function IndexStatusMark({ status }: { status: string }) {
  const { t } = useTranslation();
  const statusText = INDEX_STATUS_LABEL_KEY[status] ? t(INDEX_STATUS_LABEL_KEY[status]) : status;
  const label = t('chat.projects.workspace.indexingStatusLabel', { status: statusText });
  return (
    <Tooltip content={label}>
      <span
        role="img"
        aria-label={label}
        tabIndex={0}
        style={{ display: 'inline-flex', flexShrink: 0, lineHeight: 0 }}
      >
        <MaterialIcon
          name={getIndexStatusIcon(status)}
          size={14}
          color={INDEX_STATUS_COLOR[status] ?? 'var(--text-secondary)'}
        />
      </span>
    </Tooltip>
  );
}

/**
 * Project Files card — same per-file status experience as Collections
 * uploads (`KnowledgeBaseApi.streamUpload` + the global `UploadProgressTracker`),
 * backed by the project's lazily-created hidden Collection
 * (`linkedKnowledgeBaseId`, see `ProjectKnowledgeBaseService.ensureLinkedKb`).
 */
export function FilesCard({
  projectId,
  linkedKnowledgeBaseId,
  canEdit,
  isDirectEditor = true,
  onKbCreated,
  onSummaryChange,
}: FilesCardProps) {
  const { t } = useTranslation();
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [items, setItems] = useState<KnowledgeHubNode[]>([]);
  const [isLoading, setIsLoading] = useState(false);
  const [loadError, setLoadError] = useState(false);
  const [canUpload, setCanUpload] = useState<boolean | undefined>();
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const [pendingRemove, setPendingRemove] = useState<{ id: string; name: string } | null>(null);

  // The collection on screen; null once the card is gone.
  const shownKbId = useRef<string | null | undefined>(linkedKnowledgeBaseId);
  useEffect(() => {
    shownKbId.current = linkedKnowledgeBaseId;
    return () => {
      shownKbId.current = null;
    };
  }, [linkedKnowledgeBaseId]);

  const load = useCallback(async (kbId: string): Promise<number> => {
    setIsLoading(true);
    setLoadError(false);
    try {
      const res = await KnowledgeHubApi.getNodeChildren('app', kbId, {
        onlyContainers: false,
        limit: FILES_LIST_LIMIT,
        include: 'permissions',
      });
      setItems(res.items ?? []);
      setCanUpload(res.permissions?.canUpload);
      return res.items?.length ?? 0;
    } catch {
      setLoadError(true);
      return 0;
    } finally {
      setIsLoading(false);
    }
  }, []);

  useEffect(() => {
    if (linkedKnowledgeBaseId) {
      void load(linkedKnowledgeBaseId);
    } else {
      setItems([]);
    }
  }, [linkedKnowledgeBaseId, load]);

  // Reports the loaded count + size to the parent (e.g. `setFileSummary`) —
  // this effect only fires when `items` actually changes, not on every
  // parent render, as long as the caller passes a stable state setter.
  useEffect(() => {
    const totalBytes = items.reduce((sum, item) => sum + (item.sizeInBytes ?? 0), 0);
    onSummaryChange?.({ count: items.length, totalBytes });
  }, [items, onSummaryChange]);

  const getKbId = useCallback(async (): Promise<string> => {
    if (linkedKnowledgeBaseId) return linkedKnowledgeBaseId;
    const kbId = await ProjectApi.ensureKnowledgeBase(projectId);
    onKbCreated(kbId);
    return kbId;
  }, [linkedKnowledgeBaseId, projectId, onKbCreated]);

  const loadUntilShown = useCallback(
    async (kbId: string, expected: number) => {
      let shown = await load(kbId);
      for (const delay of RELOAD_AFTER_UPLOAD_MS) {
        if (shown >= Math.min(expected, FILES_LIST_LIMIT)) return;
        await new Promise((resolve) => setTimeout(resolve, delay));
        if (shownKbId.current !== kbId) return;
        // Quiet: no skeleton over the list, and a failed read leaves it as it is.
        const res = await KnowledgeHubApi.getNodeChildren('app', kbId, {
          onlyContainers: false,
          limit: FILES_LIST_LIMIT,
        }).catch(() => undefined);
        if (!res) continue;
        if (shownKbId.current !== kbId) return;
        setItems(res.items ?? []);
        shown = res.items?.length ?? 0;
      }
    },
    [load],
  );

  const { uploadFiles } = useKbStreamUpload({ getKbId, projectId });

  const handleFilesSelected = useCallback(
    (fileList: FileList | null) => {
      if (!fileList || fileList.length === 0) return;
      const expected = items.length + fileList.length;
      void uploadFiles(Array.from(fileList))
        .then((finished) =>
          // Cancelled by a sign-out: reloading would run in the next person's session.
          finished
            ? // Re-resolve the kbId (idempotent — `ensureLinkedKb` short-circuits
              // once linked) since the very first upload creates it mid-flight and
              // this closure's `linkedKnowledgeBaseId` may still be stale.
              getKbId().then((kbId) => loadUntilShown(kbId, expected))
            : undefined,
        )
        .catch(() => setLoadError(true));
    },
    [uploadFiles, getKbId, loadUntilShown, items.length],
  );

  const confirmRemove = useCallback(
    async () => {
      if (!linkedKnowledgeBaseId || !pendingRemove) return;
      const { id: recordId } = pendingRemove;
      setPendingRemove(null);
      setDeletingId(recordId);
      try {
        await KnowledgeBaseApi.deleteRecord(recordId);
        setItems((prev) => prev.filter((i) => i.id !== recordId));
      } catch (error) {
        toastApiFailure(error, t('chat.projects.workspace.removeFileFailed'));
      } finally {
        setDeletingId(null);
      }
    },
    [linkedKnowledgeBaseId, pendingRemove, t],
  );

  // Through a team the collection decides, once it exists.
  const canChangeFiles = canEdit && (isDirectEditor || (Boolean(linkedKnowledgeBaseId) && canUpload !== false));

  return (
    <Flex direction="column" gap="2">
      <Flex align="center" justify="between">
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>
          {t('chat.projects.workspace.filesSubtitle', {
            defaultValue: 'Files here are searched only within this project.',
          })}
        </Text>
        {canChangeFiles && (
          <>
            <input
              ref={fileInputRef}
              type="file"
              multiple
              hidden
              onChange={(e) => {
                handleFilesSelected(e.target.files);
                e.target.value = '';
              }}
            />
            <IconButton
              icon="upload_file"
              tooltip
              aria-label={t('chat.projects.workspace.uploadFiles')}
              onClick={() =>
                void checkUploadReady('files').then((ready) => {
                  if (ready) fileInputRef.current?.click();
                })
              }
            />
          </>
        )}
      </Flex>
      {canEdit && !canChangeFiles && (
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>
          {t('chat.projects.workspace.filesTeamEditorOnly')}
        </Text>
      )}

      {loadError ? (
        <Notice
          tone="danger"
          role="alert"
          action={
            linkedKnowledgeBaseId && (
              <Button intent="secondary" size="sm" onClick={() => void load(linkedKnowledgeBaseId)}>
                {t('common.retry')}
              </Button>
            )
          }
        >
          {t('chat.projects.workspace.failedToLoadFiles', { defaultValue: 'Failed to load files' })}
        </Notice>
      ) : isLoading ? (
        <ListSkeleton variant="menu-row" count={3} />
      ) : items.length === 0 ? (
        <Text size="2" style={{ color: 'var(--text-secondary)' }}>
          {t('chat.projects.workspace.noFiles')}
        </Text>
      ) : (
        <Flex direction="column" gap="1" className="enter-fade">
          {items.map((item) => (
            <Flex
              key={item.id}
              align="center"
              justify="between"
              gap="2"
              style={{
                padding: 'var(--space-1) var(--space-1) var(--space-1) var(--space-2)',
                minHeight: 'var(--control-md)',
                boxSizing: 'border-box',
                borderRadius: 'var(--radius-2)',
                background: 'var(--surface-raised)',
              }}
            >
              <Flex align="center" gap="2" style={{ minWidth: 0, flex: 1 }}>
                <FileIcon extension={item.extension ?? undefined} mimeType={item.mimeType ?? undefined} size={16} />
                <Text size="1" truncate title={item.name} style={{ color: 'var(--text-primary)' }}>
                  {item.name}
                </Text>
                {item.indexingStatus && (
                  <IndexStatusMark status={item.indexingStatus} />
                )}
                {typeof item.sizeInBytes === 'number' && (
                  <Text size="1" style={{ color: 'var(--text-secondary)', flexShrink: 0 }}>
                    {formatFileSize(item.sizeInBytes)}
                  </Text>
                )}
              </Flex>
              {canChangeFiles && (
                <IconButton
                  icon="close"
                  aria-label={t('chat.projects.workspace.removeFile')}
                  loading={deletingId === item.id}
                  onClick={() => setPendingRemove({ id: item.id, name: item.name })}
                />
              )}
            </Flex>
          ))}
        </Flex>
      )}

      <ConfirmationDialog
        open={pendingRemove !== null}
        onOpenChange={(open) => {
          if (!open) setPendingRemove(null);
        }}
        title={t('chat.projects.workspace.removeFileConfirmTitle', { defaultValue: 'Remove file' })}
        message={t('chat.projects.workspace.removeFileConfirmDescription', {
          defaultValue: 'Are you sure you want to remove "{{fileName}}" from this project? This cannot be undone.',
          fileName: pendingRemove?.name ?? '',
        })}
        confirmLabel={t('action.delete')}
        cancelLabel={t('action.cancel')}
        onConfirm={() => void confirmRemove()}
      />
    </Flex>
  );
}
