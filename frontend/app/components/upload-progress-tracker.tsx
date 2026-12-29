'use client';

import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Box, Text } from '@radix-ui/themes';
import { IconButton } from '@/app/components/ui/icon-button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Fold } from '@/app/components/ui/fold';
import { Spinner } from '@/app/components/ui/spinner';
import { SegmentedTabs } from '@/app/components/ui/segmented-tabs';
import { FileIcon } from '@/app/components/ui/file-icon';
import { useUploadStore } from '@/lib/store/upload-store';
import type { UploadItem, UploadSession } from '@/lib/store/upload-store';

type TrackerTab = 'all' | 'completed' | 'failed';
const TRACKER_TABS: TrackerTab[] = ['all', 'completed', 'failed'];

// Format bytes to human readable
const formatSize = (bytes: number): string => {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
};

interface UploadItemRowProps {
  item: UploadItem;
}

function UploadStatusIcon({ status }: { status: UploadItem['status'] }) {
  switch (status) {
    case 'completed':
      return <MaterialIcon name="check_circle" size={20} color="var(--accent-11)" className="pop-in" />;
    case 'failed':
      return <MaterialIcon name="error" size={20} color="var(--red-11)" className="pop-in" />;
    case 'uploading':
      return <Spinner size={18} color="var(--accent-11)" />;
    default:
      return <MaterialIcon name="schedule" size={20} color="var(--text-secondary)" />;
  }
}

function UploadItemRow({ item }: UploadItemRowProps) {
  const { t } = useTranslation();
  const isFailed = item.status === 'failed';
  // A file can fail for more than one reason (size, type, backend error). Show
  // them all; fall back to a generic hint when the backend gave none.
  const failureReasons =
    isFailed
      ? (item.errors?.map((e) => e?.trim()).filter((e): e is string => !!e) ?? [])
      : [];
  const resolvedReasons =
    isFailed && failureReasons.length === 0
      ? [t('uploadProgress.genericFailureHint')]
      : failureReasons;
  const failureDetail = resolvedReasons.join(' · ');

  const statusLabel = t(`uploadProgress.status.${item.status}`);
  const rowAriaLabel = isFailed
    ? failureDetail
      ? t('uploadProgress.ariaFailedWithDetail', { name: item.name, detail: failureDetail })
      : t('uploadProgress.ariaFailed', { name: item.name })
    : t('uploadProgress.ariaItemStatus', { name: item.name, status: statusLabel });

  return (
    <Flex
      align="center"
      justify="between"
      gap="3"
      p="2"
      className="hover-fill"
      style={{
        width: '100%',
        borderRadius: 'var(--radius-2)',
        // Let the browser skip layout/paint for rows scrolled out of view, so a
        // multi-thousand-file list stays smooth. The intrinsic-size estimate
        // (taller for failed rows, which carry reason text) keeps the scrollbar
        // stable before a row is first rendered.
        contentVisibility: 'auto',
        containIntrinsicSize: isFailed ? '0 76px' : '0 56px',
      }}
      role="group"
      data-testid="upload-item-row"
      data-status={item.status}
      data-name={item.name}
      tabIndex={isFailed ? 0 : -1}
      aria-label={rowAriaLabel}
      // Native tooltip with the full failure detail (reasons can be long / wrap).
      title={isFailed ? failureDetail : undefined}
    >
      <Flex align="center" gap="3" style={{ minWidth: 0, flex: 1 }}>
        <Box
          style={{
            width: '32px',
            height: '32px',
            flexShrink: 0,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            backgroundColor: item.type === 'folder' ? 'var(--accent-a3)' : 'var(--fill-hover)',
            borderRadius: 'var(--radius-1)',
          }}
        >
          {item.type === 'folder' ? (
            <MaterialIcon name="folder" size={16} color="var(--accent-11)" />
          ) : (
            <FileIcon filename={item.name} size={16} />
          )}
        </Box>
        <Flex direction="column" gap="1" style={{ minWidth: 0, flex: 1 }}>
          <Text
            size="2"
            title={item.name}
            truncate
            style={{ color: 'var(--text-primary)' }}
          >
            {item.name}
          </Text>
          {isFailed ? (
            <Flex direction="column" gap="0">
              {resolvedReasons.map((reason, idx) => (
                <Text
                  key={idx}
                  size="1"
                  title={reason}
                  style={{
                    color: 'var(--red-11)',
                    lineHeight: 1.35,
                    overflowWrap: 'anywhere',
                  }}
                >
                  {reason}
                </Text>
              ))}
              <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                {formatSize(item.size)}
              </Text>
            </Flex>
          ) : (
            <Text size="1" style={{ color: 'var(--text-secondary)' }}>
              {formatSize(item.size)}
            </Text>
          )}
        </Flex>
      </Flex>
      {/* The row's own name already says the status. */}
      <Flex align="center" justify="center" aria-hidden="true" style={{ width: 20, flexShrink: 0 }}>
        <UploadStatusIcon status={item.status} />
      </Flex>
    </Flex>
  );
}

interface SessionGroup {
  uploadId: string;
  session?: UploadSession;
  items: UploadItem[];
}

// Order rows so failures and in-flight files sit above completed ones, but keep
// EVERY item — the user must be able to scroll the whole list in each tab. The
// row itself uses `content-visibility: auto` so off-screen rows are skipped by
// the browser's layout/paint, keeping even a multi-thousand-file list smooth
// without a windowing library.
function orderRows(items: UploadItem[]): UploadItem[] {
  const rank = (s: UploadItem['status']) =>
    s === 'failed' ? 0 : s === 'uploading' || s === 'pending' ? 1 : 2;
  // Stable sort by status priority; preserves arrival order within a group.
  return [...items].sort((a, b) => rank(a.status) - rank(b.status));
}

function SessionCard({ group, filter }: { group: SessionGroup; filter: TrackerTab }) {
  const { t } = useTranslation();
  const { items, session } = group;

  // Counts always reflect the whole session (so the header is stable across tabs).
  const total = items.length;
  const completed = items.filter((i) => i.status === 'completed').length;
  const failed = items.filter((i) => i.status === 'failed').length;
  const inFlight = total - completed - failed;

  // Rows are filtered by the active tab.
  const filteredItems =
    filter === 'completed'
      ? items.filter((i) => i.status === 'completed')
      : filter === 'failed'
        ? items.filter((i) => i.status === 'failed')
        : items;

  const rows = orderRows(filteredItems);

  const label = session?.label || t('uploadProgress.tab_all', { defaultValue: 'Files' });

  return (
    <Box
      style={{
        border: '1px solid var(--border-subtle)',
        // The header carries the top edge, so it stays visible when the header sticks.
        borderTop: 'none',
        borderRadius: 'var(--radius-3)',
        // Clear, so the tray's frost shows through between the rows.
        background: 'transparent',
        // clip (not hidden) keeps the rounded corners without making the card a scroll
        // container, so the header can stay stuck to the tray's scroll area.
        overflow: 'clip',
      }}
    >
      {/* Session header */}
      <Flex
        align="center"
        justify="between"
        gap="2"
        px="3"
        py="2"
        style={{ background: 'var(--surface-subtle)', borderTop: '1px solid var(--border-subtle)', position: 'sticky', top: 0, zIndex: 1 }}
      >
        <Flex direction="column" gap="0" style={{ minWidth: 0, flex: 1 }}>
          <Text
            size="2"
            weight="medium"
            title={label}
            truncate
            style={{ color: 'var(--text-primary)' }}
          >
            {label}
          </Text>
          <Text size="1" className="figures" style={{ color: 'var(--text-secondary)' }}>
            {completed}/{total}
            {failed > 0 ? ` · ${t('uploadProgress.tab_failed', { defaultValue: 'Failed' })}: ${failed}` : ''}
            {inFlight > 0 ? ` · ${inFlight} ${t('uploadProgress.status.uploading', { defaultValue: 'uploading' })}` : ''}
          </Text>
        </Flex>
      </Flex>

      <Flex direction="column" p="1">
        {rows.map((item) => (
          <UploadItemRow key={item.id} item={item} />
        ))}
      </Flex>
    </Box>
  );
}

export function UploadProgressTracker() {
  const { t } = useTranslation();
  const {
    items,
    sessions,
    isVisible,
    isCollapsed,
    totalSize,
    completedCount,
    totalCount,
    clearedCompletedCount,
    setCollapsed,
    clearAll,
  } = useUploadStore();

  const failedCount = items.reduce((n, i) => n + (i.status === 'failed' ? 1 : 0), 0);
  const completedIncludingCleared = completedCount + clearedCompletedCount;
  const [activeTab, setActiveTab] = useState<TrackerTab>('all');

  // Group items into stacked session cards (one per drag-drop), newest first, so
  // multiple concurrent uploads each show their own progress and never collide.
  const groups: SessionGroup[] = (() => {
    const byId = new Map<string, UploadItem[]>();
    for (const item of items) {
      const key = item.uploadId || '__legacy__';
      if (!byId.has(key)) byId.set(key, []);
      byId.get(key)!.push(item);
    }
    const out: SessionGroup[] = [];
    for (const [uploadId, groupItems] of byId) {
      out.push({ uploadId, session: sessions[uploadId], items: groupItems });
    }
    // Newest session first; legacy/ungrouped last.
    out.sort(
      (a, b) => (b.session?.createdAt ?? 0) - (a.session?.createdAt ?? 0),
    );
    return out;
  })();

  // When a tab filters by status, only show session cards that have a matching row.
  const visibleGroups = groups.filter((g) => {
    if (activeTab === 'completed') return g.items.some((i) => i.status === 'completed');
    if (activeTab === 'failed') return g.items.some((i) => i.status === 'failed');
    return true;
  });

  const tabCount = (tab: TrackerTab): number =>
    tab === 'completed' ? completedCount : tab === 'failed' ? failedCount : totalCount;

  const completedBytes = items.reduce(
    (s, i) => s + (i.status === 'completed' ? i.size : 0),
    0,
  );
  const failedBytes = items.reduce(
    (s, i) => s + (i.status === 'failed' ? i.size : 0),
    0,
  );

  const hasActiveUploads = items.some(
    (i) => i.status === 'uploading' || i.status === 'pending'
  );

  useEffect(() => {
    if (!hasActiveUploads) return;
    const handler = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = '';
    };
    window.addEventListener('beforeunload', handler);
    return () => window.removeEventListener('beforeunload', handler);
  }, [hasActiveUploads]);

  if (!isVisible || items.length === 0) {
    return null;
  }

  const headline =
    failedCount > 0
      ? completedIncludingCleared > 0
        ? t('uploadProgress.headerCompletedAndFailed', { completed: completedIncludingCleared, failed: failedCount })
        : t('uploadProgress.headerFailuresOnly', { count: failedCount })
      : t('uploadProgress.headerAllComplete', { completed: completedCount, total: totalCount });
  const settledCount = Math.min(completedCount + failedCount, totalCount);

  return (
    <Box
      data-testid="upload-progress-tracker"
      p="4"
      className="enter"
      style={{
        position: 'fixed',
        bottom: 'var(--space-4)',
        right: 'var(--space-4)',
        width: 'min(360px, calc(100vw - 2 * var(--space-4)))',
        background: 'var(--frost-bg-strong)',
        backdropFilter: 'var(--frost-filter)',
        WebkitBackdropFilter: 'var(--frost-filter)',
        border: '1px solid var(--border-subtle)',
        borderRadius: 'var(--radius-4)',
        overflow: 'hidden',
        zIndex: 'var(--z-overlay)',
      }}
    >
      <Flex align="center" justify="between" gap="3">
        <Flex direction="column" gap="1" style={{ minWidth: 0 }}>
          <Text size="2" weight="medium" className="figures" style={{ color: 'var(--text-primary)' }}>
            {headline}
          </Text>
          <Text size="1" className="figures" style={{ color: 'var(--text-secondary)' }}>
            {failedCount > 0
              ? t('uploadProgress.uploadedAndFailedSize', {
                  uploaded: formatSize(completedBytes),
                  failed: formatSize(failedBytes),
                })
              : t('uploadProgress.totalSizeLabel', { size: formatSize(totalSize) })}
          </Text>
        </Flex>
        <Flex align="center" gap="1" style={{ flexShrink: 0 }}>
          <IconButton
            icon={isCollapsed ? 'expand_less' : 'expand_more'}
            aria-label={isCollapsed ? t('common.expand') : t('common.collapse')}
            aria-expanded={!isCollapsed}
            onClick={() => setCollapsed(!isCollapsed)}
          />
          <IconButton icon="close" aria-label={t('common.clearAll')} onClick={clearAll} />
        </Flex>
      </Flex>

      <Fold open={hasActiveUploads}>
        <Box
          className="meter"
          role="progressbar"
          aria-label={headline}
          aria-valuemin={0}
          aria-valuemax={totalCount}
          aria-valuenow={settledCount}
          mt="3"
          style={{ height: 4 }}
        >
          <span
            style={{
              background: 'var(--accent-9)',
              transform: `translateX(${totalCount > 0 ? (settledCount / totalCount) * 100 - 100 : -100}%)`,
            }}
          />
        </Box>
      </Fold>

      <Fold open={!isCollapsed}>
        <Flex direction="column" gap="3" pt="3">
          {/* View all, only completed, or only failed. */}
          <SegmentedTabs<TrackerTab>
            kind="tabs"
            size="1"
            fill
            value={activeTab}
            onValueChange={setActiveTab}
            items={TRACKER_TABS.map((tab) => ({
              value: tab,
              label: t(`uploadProgress.tab_${tab}`, {
                defaultValue: tab === 'all' ? 'All' : tab === 'completed' ? 'Completed' : 'Failed',
              }),
              // Not in the label: a label that is too long is cut, the number never.
              badge: ` (${tabCount(tab)})`,
            }))}
          />

          {/* Short enough that the tray never dominates the screen; the whole list is a scroll away. */}
          <Box className="no-scrollbar" style={{ maxHeight: 'min(360px, 45vh)', overflowY: 'auto' }}>
            <Flex direction="column" gap="3">
              {visibleGroups.length === 0 ? (
                <Text size="1" align="center" style={{ color: 'var(--text-secondary)', padding: 'var(--space-4) 0' }}>
                  {t('uploadProgress.emptyTab', { defaultValue: 'Nothing here yet.' })}
                </Text>
              ) : (
                visibleGroups.map((group) => <SessionCard key={group.uploadId} group={group} filter={activeTab} />)
              )}
            </Flex>
          </Box>
        </Flex>
      </Fold>
    </Box>
  );
}
