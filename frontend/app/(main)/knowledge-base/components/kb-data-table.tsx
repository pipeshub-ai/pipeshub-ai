'use client';

import { useDemoDataActive } from '@/app/(main)/workspace/connectors/demo-data/use-demo-data';
import React, { useEffect, useRef, useState } from 'react';
import { Box, Flex, VisuallyHidden } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { EmptyState } from '@/app/components/ui/empty-state';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { TableSkeleton } from '@/app/components/data-display/table-skeleton';
import { KbGridSkeleton } from './kb-grid-skeleton';
import { useKnowledgeBaseStore } from '../store';
import { useTranslation } from 'react-i18next';
import { DeleteConfirmationDialog } from './dialogs'; 
import { KbGridView, KbListView, useKbListExtraColumns } from '@/config';
import type { KbListExtraColumns } from './kb-list-view';
import type {
  KnowledgeBaseItem,
  KnowledgeHubNode,
  NodePermissions,
  AllRecordItem,
  PageViewMode,
} from '../types';
import { AlertSquareIcon, EmptyIcon, NotFoundIcon } from '@/app/components/ui';
import { resolveRootKbIdFromContext } from '../utils/resolve-root-kb-id';
import { TableHeaderCell } from './kb-list-view';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { kbCol, kbColMin, useKbColumnWidths } from './kb-column-widths';
import { KbPaginationFooter } from './kb-pagination';
import { apiErrorStatus } from '@/lib/api/caught-api-error';

// Union type for items that can be displayed
type TableItem = KnowledgeBaseItem | KnowledgeHubNode | AllRecordItem;

const NO_ITEMS: TableItem[] = [];
const EMPTY_ICON = { size: 40, color: 'var(--text-secondary)' };

// Type guard to check if item is KnowledgeHubNode
function isKnowledgeHubNode(item: TableItem): item is KnowledgeHubNode {
  return 'nodeType' in item && 'origin' in item;
}

interface KbDataTableProps {
  items: TableItem[];
  isLoading?: boolean;
  isRefreshing?: boolean;
  /** `items` belong to the listing being loaded again (a search, a sort, the next page), so they stay until it answers. */
  keepRows?: boolean;
  error?: string | null;
  /** False when repeating the request cannot help (the view is too large to list), so no retry button. */
  errorRetryable?: boolean;
  /** The listing answered that its source is still being prepared: nothing to list yet, and the page asks again by itself. */
  preparing?: boolean;
  pagination?: {
    limit: number;
    totalItems: number;
    startIndex?: number;
    endIndex?: number;
    hasNext: boolean;
    hasPrev: boolean;
    nextCursor?: string | null;
    prevCursor?: string | null;
    totalCapped?: boolean;
  };
  permissions?: NodePermissions;
  currentNodeName?: string;
  pageViewMode?: PageViewMode;
  showSourceColumn?: boolean;
  showCheckbox?: boolean;
  hasActiveFilters?: boolean;
  /** An Author filter is set: the empty state says nothing you can access is by them. */
  hasAuthorFilter?: boolean;
  /** A Last modified by filter is set: the empty state says nothing you can access was last changed by them. */
  hasModifierFilter?: boolean;
  hasSearchQuery?: boolean;
  /** Clears the search; shown as a button on the no-results state. */
  onClearSearch?: () => void;
  hasCollections?: boolean;
  extrasRefreshKey?: number;
  onRefresh?: () => void;
  onCursorChange?: (cursor: string | null, direction?: 'next' | 'prev') => void;
  onLimitChange?: (limit: number) => void;
  onItemClick: (item: TableItem) => void;
  onPreview?: (item: TableItem, opts?: KbPreviewOptions) => void;
  onGoToParent?: (item: KnowledgeHubNode) => void;
  onRename?: (item: TableItem, newName: string) => Promise<void>;
  onReindex?: (item: TableItem, statusFilters?: string[]) => void;
  onReplace?: (item: TableItem) => void;
  onMove?: (item: TableItem) => void;
  onDelete?: (item: TableItem) => void;
  onDownload?: (item: TableItem) => void;
  onCreateFolder?: () => void;
  onUpload?: () => void;
  onGoToCollection?: () => void;
  refreshData?: (deletedIds?: string[]) => Promise<void>;
  /** False when no collection is open (a search at the Collections root): see `needsCollectionContext`. */
  hasCollectionContext?: boolean;
}

import type { KbPreviewOptions } from '../utils/kb-table-item-actions';
import { useLingeringValue } from '@/lib/hooks/use-lingering-value';
/**
 * The table, with the extension's panel host kept in a parent that stays mounted: the table swaps itself for a
 * loading table on a refresh and for another view on a view change, and a panel holding a draft must outlive both.
 */
export function KbDataTable(props: KbDataTableProps) {
  const extraColumns = useKbListExtraColumns(props.items, props.extrasRefreshKey ?? 0);
  return (
    <Flex direction="column" style={{ flex: 1, minHeight: 0, overflow: 'hidden' }}>
      {extraColumns?.host ?? null}
      <KbDataTableBody {...props} extraColumns={extraColumns} />
    </Flex>
  );
}

function KbDataTableBody({
  extraColumns,
  items,
  isLoading = false,
  isRefreshing = false,
  keepRows = false,
  error = null,
  errorRetryable = true,
  preparing = false,
  pagination,
  permissions,
  currentNodeName,
  pageViewMode = 'collections',
  showSourceColumn = false,
  showCheckbox = true,
  hasActiveFilters = false,
  hasAuthorFilter = false,
  hasModifierFilter = false,
  hasSearchQuery = false,
  onClearSearch,
  hasCollections = false,
  onRefresh,
  onCursorChange,
  onLimitChange,
  onItemClick,
  onPreview,
  onGoToParent,
  onRename,
  onReindex,
  onReplace,
  onMove,
  onDelete: _onDelete,
  onDownload,
  onCreateFolder,
  onUpload,
  onGoToCollection,
  refreshData,
  hasCollectionContext = true,
}: KbDataTableProps & { extraColumns: KbListExtraColumns | null }) {
  const { t } = useTranslation();
  // Looked up here, not in the list or grid: those unmount behind the loader on
  // every navigation, which would ask for the connectors again on every click.
  useDemoDataActive();
  const { selectedItems, toggleItemSelection, selectItem, clearSelection, selectedRecords, toggleRecordSelection, selectRecord, clearRecordSelection, deleteNode, deletingNodeIds, viewMode, sort, setSort, allRecordsSort, setAllRecordsSort, tableData: storeTableData, allRecordsSidebarSelection, isLoadingFlatCollections, loadingAppIds, appNodes } =
    useKnowledgeBaseStore();

  // Collections in the sidebar are still being fetched (initial load).
  // Used to show a spinner in the center "No collection selected" empty state
  // while the user is waiting for the sidebar to populate.
  const kbApp = appNodes.find((n) => n.connector === 'KB');
  const isLoadingCollections =
    isLoadingFlatCollections || (kbApp ? loadingAppIds.has(kbApp.id) : false);

  const isAllRecords = pageViewMode === 'all-records';
  const activeSelectedItems = isAllRecords ? selectedRecords : selectedItems;
  const activeToggleSelection = isAllRecords ? toggleRecordSelection : toggleItemSelection;

  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [itemToDelete, setItemToDelete] = useState<TableItem | null>(null);
  // Stays a moment after it clears, so the dialog closes with its animation.
  const { value: deleteTarget, open: deleteOpen } = useLingeringValue(itemToDelete);

  const allSelected = items.length > 0 && items.every((item) => activeSelectedItems.has(item.id));
  const _someSelected = items.some((item) => activeSelectedItems.has(item.id));

  const handleSelectAll = () => {
    if (allSelected) {
      if (isAllRecords) {
        clearRecordSelection();
      } else {
        clearSelection();
      }
    } else {
      // Select all current items from the items prop (not from store.items)
      items.forEach((item) => {
        if (isAllRecords) {
          selectRecord(item.id);
        } else {
          selectItem(item.id);
        }
      });
    }
  };

  const handleDeleteClick = (item: TableItem) => {
    setItemToDelete(item);
    setDeleteDialogOpen(true);
  };

  /** Collection, folder or file, and the collection it sits in, as the delete API needs them. */
  const resolveDeleteTarget = (item: TableItem) => {
    const storeState = useKnowledgeBaseStore.getState();
    const kbId = resolveRootKbIdFromContext({
      breadcrumbs: storeState.tableData?.breadcrumbs,
      categorizedNodes: storeState.categorizedNodes,
      parentId:
        isKnowledgeHubNode(item) && 'parentId' in item
          ? item.parentId
          : undefined,
      nodeId: item.id,
    });

    const isRootCollection =
      isKnowledgeHubNode(item) &&
      item.nodeType === 'recordGroup' &&
      kbId === item.id;

    const nodeType: 'app' | 'folder' | 'record' = isKnowledgeHubNode(item)
      ? item.nodeType === 'record'
        ? 'record'
        : item.nodeType === 'app' || item.nodeType === 'kb' || isRootCollection
        ? 'app'
        : ['folder', 'recordGroup'].includes(item.nodeType)
        ? 'folder'
        : 'record'
      : item.type === 'folder'
      ? 'folder'
      : 'record';
    return { kbId, nodeType };
  };

  const handleDeleteConfirm = async () => {
    if (!itemToDelete) return;
    const { kbId, nodeType } = resolveDeleteTarget(itemToDelete);
    keepFocusAt(itemToDelete);

    try {
      await deleteNode(itemToDelete.id, nodeType, kbId || undefined, refreshData);
      setDeleteDialogOpen(false);
      setItemToDelete(null);
    } catch (error: unknown) {
      // Error toast is already handled in the store action.
      // Close the dialog on permission-denied responses so users aren't stuck
      // with an action they cannot perform.
      const status = apiErrorStatus(error);
      const rawMessage = (error as { message?: unknown } | null)?.message;
      const message = typeof rawMessage === 'string' ? rawMessage.toLowerCase() : '';
      const isPermissionDenied = status === 403 || message.includes('permission');
      if (isPermissionDenied) {
        setDeleteDialogOpen(false);
        setItemToDelete(null);
      }
    }
  };

  const getWarningMessage = (_item: TableItem): string | undefined => undefined;
  const isMobile = useIsMobile();

  const busy = isRefreshing || isLoading;
  const showSkeleton = busy && !(keepRows && items.length > 0);
  const reloading = busy && !showSkeleton;

  // A rename or a delete reloads the list, which removes the focused row. The focus then goes to the same row, or to the one
  // that took its place, so the keyboard does not start again at the top of the page.
  const rootRef = useRef<HTMLDivElement>(null);
  const focusTarget = useRef<{ id: string; index: number } | null>(null);
  const keepFocusAt = (item: TableItem) => {
    focusTarget.current = { id: item.id, index: items.findIndex((row) => row.id === item.id) };
  };
  useEffect(() => {
    const target = focusTarget.current;
    const root = rootRef.current;
    if (!target || !root || showSkeleton || deleteTarget) return;
    if (document.activeElement !== document.body) {
      if (!root.contains(document.activeElement)) focusTarget.current = null;
      return;
    }
    const rows = Array.from(root.querySelectorAll<HTMLElement>('[data-kb-item]'));
    const next = rows.find((row) => row.dataset.kbItem === target.id) ?? rows[Math.min(target.index, rows.length - 1)];
    if (next?.dataset.kbItem) target.id = next.dataset.kbItem;
    (next ?? root).focus({ preventScroll: true });
  }, [showSkeleton, deleteTarget, items]);
  const forgetFocusTarget = (e: React.FocusEvent) => {
    const focused = e.target as HTMLElement;
    if (!rootRef.current?.contains(focused) || focused === rootRef.current) return; // the delete dialog, or the list itself
    if (focused.closest<HTMLElement>('[data-kb-item]')?.dataset.kbItem !== focusTarget.current?.id) focusTarget.current = null;
  };
  const renameKeepingFocus = onRename
    ? (item: TableItem, newName: string) => {
        keepFocusAt(item);
        return onRename(item, newName);
      }
    : undefined;

  // The list keeps its header and shimmers its own body; the grid shimmers placeholder cards.
  if (showSkeleton && viewMode === 'grid') {
    return (
      <KbGridSkeleton label={isRefreshing ? t('common.refreshing') : t('common.loading', { defaultValue: 'Loading' })} />
    );
  }

  // Show error state
  if (error && !showSkeleton) {
    return (
      <Flex role="alert" style={{ flex: 1 }}>
        <EmptyState
          icon={<AlertSquareIcon size={40} color="var(--red-11)" />}
          title={error}
          action={
            onRefresh && errorRetryable && (
              <Button intent="secondary" icon="refresh" onClick={onRefresh}>
                {t('action.tryAgain')}
              </Button>
            )
          }
        />
      </Flex>
    );
  }

  // A source still being prepared has rows to come, not none: hold the table's place instead of an empty state.
  if (!showSkeleton && items.length === 0 && preparing) {
    return viewMode === 'grid' ? (
      <KbGridSkeleton label={t('kb.sourcePreparing')} />
    ) : (
      <RecordsLoadingTable
        label={t('kb.sourcePreparing')}
        showSourceColumn={showSourceColumn}
        showAuthorColumn={isAllRecords}
        isMobile={isMobile}
      />
    );
  }

  // Show empty state when no node selected (no breadcrumbs) - Collections mode only
  const hasBreadcrumbs = !!storeTableData?.breadcrumbs?.length;
  if (
    !showSkeleton &&
    items.length === 0 &&
    !hasBreadcrumbs &&
    pageViewMode === 'collections' &&
    !hasActiveFilters &&
    !hasSearchQuery
  ) {
    // While the sidebar's collections list is still being fetched, show a
    // loading spinner rather than the "No collection selected" empty state,
    // so the user doesn't think they have no collections while the API is
    // still responding.
    if (isLoadingCollections) {
      return viewMode === 'grid' ? (
        <KbGridSkeleton label={t('common.loading', { defaultValue: 'Loading' })} />
      ) : (
        <RecordsLoadingTable
          label={t('common.loading', { defaultValue: 'Loading' })}
          showSourceColumn={false}
          showAuthorColumn={false}
          isMobile={isMobile}
        />
      );
    }

    return (
      <Flex style={{ flex: 1, backgroundColor: 'var(--surface-subtle)' }}>
        <EmptyState
          title={hasCollections ? t('sidebar.noCollectionSelected') : t('sidebar.noCollectionsAvailable')}
          description={hasCollections ? t('sidebar.selectCollectionOrCreate') : t('sidebar.noCollectionsCreatePrompt')}
          action={
            onCreateFolder && (
              <Button intent={hasCollections ? 'secondary' : 'primary'} icon="create_new_folder" onClick={onCreateFolder}>
                {t('dialog.createCollection')}
              </Button>
            )
          }
        />
      </Flex>
    );
  }

  // A page can be empty while the listing says more follows (the server stopped looking for the moment): that page is not "no results".
  const emptyPageMore = items.length === 0 && !showSkeleton && pagination?.hasNext === true;
  const narrowed = hasSearchQuery || hasActiveFilters;
  const inCollectionRecords = pageViewMode === 'all-records' && allRecordsSidebarSelection?.type === 'collection';

  const emptyTitle = () => {
    if (emptyPageMore) return t('kb.emptyPageMore');
    if (narrowed) return t('message.noResults');
    if (inCollectionRecords) return t('kb.namedEmpty', { name: allRecordsSidebarSelection.name });
    if (pageViewMode === 'all-records') return t('kb.noRecords');
    return currentNodeName ? t('kb.namedEmpty', { name: currentNodeName }) : t('kb.folderEmpty');
  };

  const emptyHint = () => {
    if (emptyPageMore) return undefined;
    if (hasSearchQuery) return t('kb.searchEmptyHint');
    if (hasActiveFilters && hasAuthorFilter && hasModifierFilter) return t('kb.peopleFilterEmptyHint');
    if (hasActiveFilters && hasModifierFilter) return t('kb.modifierFilterEmptyHint');
    if (hasActiveFilters && hasAuthorFilter) return t('kb.authorFilterEmptyHint');
    if (hasActiveFilters) return t('kb.adjustFiltersHint');
    if (inCollectionRecords) return t('kb.addFromCollectionsHint');
    if (pageViewMode === 'all-records') return t('kb.adjustFiltersHint');
    return permissions?.canCreateFolders ? t('kb.addFilesHint') : undefined;
  };

  const emptyActions = () => {
    if (hasSearchQuery && onClearSearch) {
      return (
        <Button intent="secondary" icon="close" onClick={onClearSearch}>
          {t('kb.clearSearch')}
        </Button>
      );
    }
    if (emptyPageMore || narrowed) return undefined;
    if (inCollectionRecords && onGoToCollection) {
      return <Button onClick={onGoToCollection}>{t('kb.goToCollections')}</Button>;
    }
    if (pageViewMode !== 'collections' || !hasBreadcrumbs) return undefined;
    // Each shows unless its permission is refused outright
    const canCreate = onCreateFolder && permissions?.canCreateFolders !== false;
    const canUpload = onUpload && permissions?.canUpload !== false;
    if (!canCreate && !canUpload) return undefined;
    return (
      <Flex gap="2" align="center" justify="center" wrap="wrap">
        {canCreate && (
          <Button intent="secondary" icon="create_new_folder" onClick={onCreateFolder}>
            {t('kb.createFolder')}
          </Button>
        )}
        {canUpload && (
          <Button icon="upload" onClick={onUpload}>
            {t('action.upload')}
          </Button>
        )}
      </Flex>
    );
  };

  return (
    <Flex
      ref={rootRef}
      tabIndex={-1}
      onFocusCapture={forgetFocusTarget}
      direction="column"
      aria-busy={reloading || undefined}
      style={{
        flex: 1,
        overflow: 'hidden',
        outline: 'none',
        background: 'linear-gradient(to bottom, var(--surface-subtle), var(--surface-raised))',
        // Dimmed only once the reload takes long enough to notice
        opacity: reloading ? 0.6 : 1,
        transition: `opacity var(--motion-micro) var(--motion-ease) ${reloading ? '200ms' : '0ms'}`,
      }}
    >
      {reloading && <VisuallyHidden role="status">{t('common.loading', { defaultValue: 'Loading' })}</VisuallyHidden>}
      {/* Conditional view rendering based on viewMode */}
      {items.length === 0 && !showSkeleton ? (
        <>
          <Flex
            data-testid="kb-empty-state"
            // It shrinks with the viewport (and scrolls) so the pagination footer under it is never clipped by the overflow-hidden parent.
            style={{ flex: 1, minHeight: 0, overflowY: 'auto' }}
          >
            <EmptyState
              icon={emptyPageMore ? null : narrowed ? <NotFoundIcon {...EMPTY_ICON} /> : <EmptyIcon {...EMPTY_ICON} />}
              title={emptyTitle()}
              description={emptyHint()}
              action={emptyActions()}
            />
          </Flex>
          {/* A page can be empty with more beyond it (the server stopped looking for the moment): keep the way on, and back. */}
          {pagination && onCursorChange && (pagination.hasNext || pagination.hasPrev) && (
            <KbPaginationFooter pagination={pagination} onCursorChange={onCursorChange} onLimitChange={onLimitChange} />
          )}
        </>
      ) : viewMode === 'grid' ? (
        <KbGridView
          items={items}
          selectedItems={activeSelectedItems}
          allSelected={allSelected}
          onSelectAll={handleSelectAll}
          showCheckbox={showCheckbox}
          pagination={pagination}
          onCursorChange={onCursorChange}
          onLimitChange={onLimitChange}
          onSelectItem={activeToggleSelection}
          onItemClick={onItemClick}
          onPreview={onPreview}
          onGoToParent={hasSearchQuery || hasActiveFilters ? onGoToParent : undefined}
          onRename={renameKeepingFocus}
          onReindex={onReindex}
          onReplace={onReplace}
          onMove={onMove}
          onDelete={_onDelete ? handleDeleteClick : undefined}
          onDownload={onDownload}
          hasCollectionContext={hasCollectionContext}
          extraColumns={extraColumns}
        />
      ) : (
        <KbListView
          items={showSkeleton ? NO_ITEMS : items}
          loading={showSkeleton}
          selectedItems={activeSelectedItems}
          allSelected={!showSkeleton && allSelected}
          showSourceColumn={showSourceColumn}
          showAuthorColumn={isAllRecords}
          showCheckbox={showCheckbox}
          extraColumns={extraColumns}
          sort={isAllRecords ? allRecordsSort : sort}
          pagination={showSkeleton ? undefined : pagination}
          onCursorChange={onCursorChange}
          onLimitChange={onLimitChange}
          onSelectAll={handleSelectAll}
          onSort={isAllRecords ? setAllRecordsSort : setSort}
          onSelectItem={activeToggleSelection}
          onItemClick={onItemClick}
          onPreview={onPreview}
          onGoToParent={hasSearchQuery || hasActiveFilters ? onGoToParent : undefined}
          onRename={renameKeepingFocus}
          onReindex={onReindex}
          onReplace={onReplace}
          onMove={onMove}
          onDelete={_onDelete ? handleDeleteClick : undefined}
          onDownload={onDownload}
          hasCollectionContext={hasCollectionContext}
        />
      )}

      {/* Delete Confirmation Dialog */}
      {deleteTarget && (
        <DeleteConfirmationDialog
          open={deleteDialogOpen && deleteOpen}
          onOpenChange={setDeleteDialogOpen}
          onConfirm={handleDeleteConfirm}
          itemName={deleteTarget.name}
          itemType={(() => {
            const { nodeType } = resolveDeleteTarget(deleteTarget);
            return nodeType === 'app' ? 'KB' : nodeType;
          })()}
          warningMessage={getWarningMessage(deleteTarget)}
          isDeleting={deletingNodeIds.has(deleteTarget.id)}
        />
      )}
    </Flex>
  );
}

function RecordsLoadingTable({
  label,
  showSourceColumn,
  showAuthorColumn,
  isMobile,
}: {
  label: string;
  showSourceColumn: boolean;
  showAuthorColumn: boolean;
  isMobile: boolean;
}) {
  const { t } = useTranslation();
  const { style: columnWidthStyle } = useKbColumnWidths();
  return (
    <Flex
      direction="column"
      role="status"
      aria-busy="true"
      aria-label={label}
      style={{ flex: 1, minHeight: 0, backgroundColor: 'var(--surface-raised)', ...columnWidthStyle }}
    >
      {/* The table's outline while it loads: the status says what is happening, so the header is only drawn. */}
      <Flex
        aria-hidden
        align="center"
        style={{
          height: 36,
          borderBottom: '1px solid var(--border-subtle)',
          backgroundColor: 'var(--surface-subtle)',
          flexShrink: 0,
        }}
      >
        <Box style={{ width: 36, flexShrink: 0 }} />
        <TableHeaderCell label={t('table.fileName')} flex={1} />
        <TableHeaderCell label={t('table.status')} width={kbCol('status')} minWidth={kbColMin('status')} align="center" />
        {showSourceColumn && <TableHeaderCell label={t('table.source')} width={kbCol('source')} minWidth={kbColMin('source')} align="center" />}
        {!isMobile && showAuthorColumn && <TableHeaderCell label={t('table.author')} width={kbCol('author')} minWidth={kbColMin('author')} />}
        {!isMobile && <TableHeaderCell label={t('table.size')} width={kbCol('size')} minWidth={kbColMin('size')} align="center" />}
        {!isMobile && <TableHeaderCell label={t('table.created')} width={kbCol('created')} minWidth={kbColMin('created')} align="center" />}
        {!isMobile && <TableHeaderCell label={t('table.updated')} width={kbCol('updated')} minWidth={kbColMin('updated')} align="center" />}
        <Box style={{ width: 104, flexShrink: 0 }} />
      </Flex>
      <Box style={{ flex: 1, minHeight: 0, overflow: 'hidden' }}>
        <TableSkeleton
          rows={18}
          rowHeight={60}
          actionsWidth={104}
          columns={[
            { barWidth: 0.62 },
            { width: kbCol('status'), minWidth: kbColMin('status'), barWidth: 0.45, align: 'center' as const },
            ...(showSourceColumn ? [{ width: kbCol('source'), minWidth: kbColMin('source'), barWidth: 0.45, align: 'center' as const }] : []),
            ...(!isMobile && showAuthorColumn ? [{ width: kbCol('author'), minWidth: kbColMin('author'), barWidth: 0.6 }] : []),
            ...(!isMobile
              ? [
                  { width: kbCol('size'), minWidth: kbColMin('size'), barWidth: 0.55, align: 'center' as const },
                  { width: kbCol('created'), minWidth: kbColMin('created'), barWidth: 0.7, align: 'center' as const },
                  { width: kbCol('updated'), minWidth: kbColMin('updated'), barWidth: 0.7, align: 'center' as const },
                ]
              : []),
          ]}
        />
      </Box>
    </Flex>
  );
}
