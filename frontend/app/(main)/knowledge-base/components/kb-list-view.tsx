'use client';

import { indexingReasonFor, type IndexingReasonReader } from '../utils/indexing-reason';
import { useIndexingReasonReader } from '../hooks/use-indexing-reason-reader';
import React, { useState, useRef, useEffect, useLayoutEffect, type ReactNode } from 'react';
import { Flex, Box, Text, Checkbox, Button, DropdownMenu, IconButton, Tooltip, VisuallyHidden } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ConnectorIcon } from '@/app/components/ui/ConnectorIcon';
import { formatSize, formatDate } from '@/lib/utils/formatters';
import { useIsMobile, useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import { useCanHover } from '@/lib/hooks/use-can-hover';
import { ItemActionMenu, type ItemActionMenuProps } from './item-action-menu';
import { useKbItemMenuExtras } from '@/config';

type MenuActionList = ItemActionMenuProps['actions'];
import { KbPaginationFooter } from './kb-pagination';
import type {
  KnowledgeBaseItem,
  KnowledgeHubNode,
  SortField,
  SortOrder,
  SortConfig,
  AllRecordItem,
  AllRecordsSortConfig,
} from '../types';
import { FolderIcon } from '@/app/components/ui';
import { KbNodeNameIcon } from '../utils/kb-node-name-icon';
import { EmptyBadge } from './empty-badge';
import { TableSkeleton } from '@/app/components/data-display/table-skeleton';
import { idsInRange, isPlainRowClick } from '@/app/components/data-display/table-selection';
import { ProgressiveBlur } from '@/app/components/ui/progressive-blur';
import { rowRevealDelay, rowRevealEndMs } from '../utils/row-reveal';
import { getIndexStatusIcon } from '@/lib/utils/index-status-icon';
import { isRateLimitPause } from '@/lib/utils/rate-limit-pause';
import { isWaitReasonShown, isWaitReasonText } from '@/lib/utils/wait-reason';
import { LapTimerIcon } from '@/app/components/ui/lap-timer-icon';
import {
  canDeleteKbTableItem,
  needsCollectionContext,
  runItemMenuOpenFromMenu,
  type KbPreviewOptions,
  shouldHideIndexingStatusForHubRecord,
  shouldShowDownloadForTableItem,
} from '../utils/kb-table-item-actions';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { DemoSourceBadge } from '@/app/(main)/workspace/connectors/demo-data/components';
import {
  getReindexMenuState,
  getReindexNodeForTableItem,
  mapReindexOptionsToMenuActions,
} from '../utils/reindex-label';
import { useCollectionGroupPermissions, isReindexPermissionLocked, type CollectionGroupPermissions } from '../hooks/use-collection-group-permissions';
import { ColumnResizeHandle, KB_FILL_FLEX, KB_NAME_FLEX, KB_NAME_MIN, KB_NAME_MIN_PX, kbCol, kbColMin, kbColVar, useKbColumnWidths, type KbColumn, type KbExtraColumnWidth } from './kb-column-widths';
import { AuthorName } from './author-name';

/** "SOME_STATUS" → "Some Status", for statuses without a dedicated label. */
function humanizeStatus(status: string): string {
  return status
    .toLowerCase()
    .split('_')
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
    .join(' ');
}

// Union type for items that can be displayed
export type TableItem = KnowledgeBaseItem | KnowledgeHubNode | AllRecordItem;

/**
 * Extra columns an edition overlay can add after "Updated" (desktop only). The table draws their
 * headers, resize handles and loading rows, and drops them when they cannot fit.
 */
export interface KbListExtraColumns {
  /** The added columns in order: header label, id, default and minimum widths in px. */
  columns: (KbExtraColumnWidth & { label: string })[];
  /** A row's cells for those columns, one per column, each `kbColVar(id, width)` wide with its minimum width. */
  cell: (item: TableItem) => ReactNode;
  /** Rendered once next to the table, at every width (a panel the row menu or a cell opens). */
  host?: ReactNode;
  /** Extra entries for a row's ⋯ menu, placed before Delete. */
  menuActions?: (item: TableItem) => MenuActionList;
}

// Type guard to check if item is KnowledgeHubNode
function isKnowledgeHubNode(item: TableItem): item is KnowledgeHubNode {
  return 'nodeType' in item && 'origin' in item;
}

/** Embedding progress of a record, or null when the API sent none (older backend) or nothing usable. */
function embedProgressOf(item: KnowledgeHubNode): { done: number; total: number } | null {
  const { embedDone, embedTotal } = item;
  if (typeof embedDone !== 'number' || typeof embedTotal !== 'number') return null;
  if (!Number.isFinite(embedDone) || !Number.isFinite(embedTotal) || embedTotal < 1 || embedDone < 0) return null;
  return { done: Math.min(Math.floor(embedDone), Math.floor(embedTotal)), total: Math.floor(embedTotal) };
}

/**
 * Indexing status in words, with the reason when it explains something (failures, pauses). Empty when there is none to
 * show. `reader` says who reads a reason written for the uploader; without it, the reason reads for anyone.
 */
export function getKbItemStatusLabel(
  item: TableItem,
  t: TFunction,
  withReason = true,
  reader?: IndexingReasonReader,
): string {
  if (shouldHideIndexingStatusForHubRecord(item)) {
    return '';
  }
  // The wait text says the record is waiting, so it is never shown for a record that is not (a stale one is not a promise).
  const stale = (reason?: string | null): boolean =>
    isWaitReasonText(reason) && !(isKnowledgeHubNode(item) && isWaitReasonShown(item.indexingStatus, reason));
  const appendReason = (base: string, reason?: string | null, showReason = true): string =>
    withReason && showReason && reason?.trim() && !stale(reason)
      ? `${base} - ${indexingReasonFor(reason, t, reader).trim()}`
      : base;

  if (isKnowledgeHubNode(item)) {
    // No status from API — do not imply "Queued"
    if (item.indexingStatus == null) {
      return '';
    }
    let baseLabel: string;
    let showReason = true;
    switch (item.indexingStatus) {
      case 'COMPLETED': baseLabel = t('kb.indexingStatus.completed'); showReason = false; break;
      case 'IN_PROGRESS': {
        const progress = withReason ? embedProgressOf(item) : null;
        baseLabel = progress
          ? t('kb.indexingStatus.embeddingProgress', { count: progress.total, done: progress.done, total: progress.total })
          : t('kb.indexingStatus.inProgress');
        // Embedding progress is the better answer; the wait reason only fills in when there is none.
        showReason = !progress && isWaitReasonShown(item.indexingStatus, item.reason);
        break;
      }
      case 'FAILED': baseLabel = t('kb.indexingStatus.failed'); break;
      case 'FILE_TYPE_NOT_SUPPORTED': baseLabel = t('kb.indexingStatus.fileTypeNotSupported'); break;
      case 'NOT_STARTED': baseLabel = t('kb.indexingStatus.notStarted'); break;
      case 'QUEUED': baseLabel = t('kb.indexingStatus.queued'); showReason = isRateLimitPause(item.indexingStatus, item.reason) || isWaitReasonShown(item.indexingStatus, item.reason); break;
      case 'AUTO_INDEX_OFF': baseLabel = t('kb.indexingStatus.manualIndexing'); break;
      case 'EMPTY':
        // The bare word "Empty" did not say why nothing was indexed.
        baseLabel = !withReason
          ? t('kb.indexingStatus.empty')
          : item.sizeInBytes === 0
            ? t('kb.indexingStatus.emptyFileZeroBytes', 'Empty file — nothing to index (0 bytes)')
            : t('kb.indexingStatus.emptyNoContent', 'Empty — no text was found to index');
        break;
      case 'PAUSED': baseLabel = t('kb.indexingStatus.paused'); break;
      case 'ENABLE_MULTIMODAL_MODELS': baseLabel = t('kb.indexingStatus.needsMultimodalModel'); break;
      case 'SKIPPED': baseLabel = t('kb.indexingStatus.skipped'); break;
      case 'PASSWORD_PROTECTED': baseLabel = t('kb.indexingStatus.passwordProtected'); break;
      // Show an unrecognised status as itself: labelling it "Queued" hid real states.
      // It has no translation, since the UI does not know it.
      default: baseLabel = humanizeStatus(item.indexingStatus);
    }
    return appendReason(baseLabel, item.reason, showReason);
  }
  let baseLabel: string;
  let showReason = true;
  switch (item.status) {
    case 'indexed': baseLabel = t('kb.indexingStatus.completed'); showReason = false; break;
    case 'processing': baseLabel = t('kb.indexingStatus.inProgress'); showReason = false; break;
    case 'pending': baseLabel = t('kb.indexingStatus.pending'); showReason = false; break;
    case 'failed': baseLabel = t('kb.indexingStatus.failed'); break;
    default: baseLabel = t('kb.indexingStatus.queued'); showReason = false;
  }
  return appendReason(baseLabel, item.reason, showReason);
}

/** Indexing status icon for a record; null for folders and records without a status. */
export function getKbItemStatusIcon(item: TableItem, isFolder: boolean): ReactNode {
  if (isFolder) return null;
  if (shouldHideIndexingStatusForHubRecord(item)) {
    return null;
  }

  // For KnowledgeHubNode, use indexingStatus
  if (isKnowledgeHubNode(item)) {
    // Missing status — no icon (avoid looking like "queued" via default branch)
    if (item.indexingStatus == null) {
      return null;
    }
    switch (item.indexingStatus) {
      case 'COMPLETED':
        return <MaterialIcon name={getIndexStatusIcon(item.indexingStatus)} size={16} color="var(--emerald-11)" />;
      case 'IN_PROGRESS':
        return <LapTimerIcon size={20} color="var(--amber-11)" />;
      case 'FAILED':
        return <MaterialIcon name={getIndexStatusIcon(item.indexingStatus)} size={16} color="var(--red-11)" />;
      case 'FILE_TYPE_NOT_SUPPORTED':
        return <MaterialIcon name={getIndexStatusIcon(item.indexingStatus)} size={16} color="var(--red-11)" />;
      case 'NOT_STARTED':
        return (
          <MaterialIcon name={getIndexStatusIcon('NOT_STARTED')} size={16} color="var(--slate-11)" />
        );
      case 'QUEUED':
        return (
          <MaterialIcon name={getIndexStatusIcon('QUEUED')} size={16} color="var(--blue-11)" />
        );
      case 'AUTO_INDEX_OFF':
        return (
          <MaterialIcon name={getIndexStatusIcon('AUTO_INDEX_OFF')} size={16} color="var(--olive-11)" />
        );
      case 'EMPTY':
        return (
          <MaterialIcon name={getIndexStatusIcon('EMPTY')} size={16} color="var(--slate-11)" />
        );
      case 'PAUSED':
        return <MaterialIcon name="pause_circle" size={16} color="var(--slate-11)" />;
      case 'ENABLE_MULTIMODAL_MODELS':
        return <MaterialIcon name="image_not_supported" size={16} color="var(--amber-11)" />;
      case 'SKIPPED':
        return <MaterialIcon name="skip_next" size={16} color="var(--slate-11)" />;
      case 'PASSWORD_PROTECTED':
        return <MaterialIcon name={getIndexStatusIcon(item.indexingStatus)} size={16} color="var(--amber-11)" />;
      default:
        // Neutral, not the "Queued" clock: an unknown status is not a queued one.
        return <MaterialIcon name="help_outline" size={16} color="var(--slate-11)" />;
    }
  }

  // For KnowledgeBaseItem, use status
  switch (item.status) {
    case 'indexed':
      return <MaterialIcon name="check" size={16} color="var(--accent-11)" />;
    case 'processing':
      return <MaterialIcon name="sync" size={16} color="var(--amber-11)" />;
    case 'pending':
      return <MaterialIcon name="schedule" size={16} color="var(--blue-11)" />;
    case 'failed':
      return <MaterialIcon name="error" size={16} color="var(--red-11)" />;
    default:
      return <MaterialIcon name="schedule" size={16} color="var(--blue-11)" />;
  }
}


export interface KbItemMenuHandlers {
  onOpen: () => void;
  /** Opens the record's details (file details tab); only set for records. */
  onDetails?: () => void;
  /** Starts the inline rename in the row or card that owns the menu. */
  onStartRename: () => void;
  onDownload?: (item: TableItem) => void;
  onRename?: (item: TableItem, newName: string) => Promise<void>;
  onReindex?: (item: TableItem, statusFilters?: string[]) => void;
  onReplace?: (item: TableItem) => void;
  onMove?: (item: TableItem) => void;
  onDelete?: (item: TableItem) => void;
  /** Group permissions: an action the caller may not take stays listed, locked. */
  groupPermissions?: CollectionGroupPermissions;
  /** Actions added by an edition, listed before Delete. */
  extraActions?: MenuActionList;
}

/** What an edition adds to an item's menu: the actions, and anything they open (a dialog). */
export interface KbItemMenuExtras {
  actions: MenuActionList;
  node: ReactNode;
}

/** The "…" menu of one item, shared by the list rows and the grid cards so both offer the same actions. */
export function getKbItemMenuActions(item: TableItem, t: TFunction, h: KbItemMenuHandlers): MenuActionList {
  const isHubNode = isKnowledgeHubNode(item);
  const isFolder = isHubNode
    ? ['kb', 'app', 'folder', 'recordGroup'].includes(item.nodeType)
    : item.type === 'folder';
  // Per-item permission (Knowledge Hub nodes only): a shared item can have a lower
  // role than the folder it is listed in.
  const canEditItem = isHubNode ? (item.permission?.canEdit ?? false) : true;
  const reindexNode = getReindexNodeForTableItem(item, isHubNode);
  const { options: reindexMenuOptions, showMenu: showReindexMenu } = getReindexMenuState(
    reindexNode,
    !!h.onReindex,
  );
  const gp = h.groupPermissions;
  const editLocked = gp ? !gp.canEdit : false;
  const reindexLocked = isReindexPermissionLocked(reindexNode, gp);
  return [
    { icon: 'folder_open', label: t('kb.rowActions.open'), onClick: h.onOpen },
    h.onDetails && { icon: 'info', label: t('kb.rowActions.details'), onClick: h.onDetails },
    !isFolder && h.onDownload && shouldShowDownloadForTableItem(item) && { icon: 'download', label: t('action.download'), onClick: () => h.onDownload!(item) },
    h.onRename && canEditItem && { icon: 'drive_file_rename_outline', label: t('menu.rename'), onClick: h.onStartRename, permissionLocked: editLocked },
    ...(showReindexMenu
      ? mapReindexOptionsToMenuActions(reindexMenuOptions, t, (statusFilters) => h.onReindex!(item, statusFilters)).map(
          (action) => ({ ...action, permissionLocked: reindexLocked }),
        )
      : []),
    !isFolder && h.onReplace && canEditItem && { icon: 'drive_folder_upload', label: t('action.replace'), onClick: () => h.onReplace!(item), permissionLocked: editLocked },
    // Move relocates an item within its collection — a collection itself has nothing to move into.
    h.onMove && canEditItem && !(isHubNode && item.nodeType === 'app') && { icon: 'drive_file_move', label: t('action.move'), onClick: () => h.onMove!(item), permissionLocked: editLocked },
    ...(h.extraActions ?? []),
    // Includes "a collection only by its OWNER", the same rule the bulk bar applies.
    h.onDelete && canDeleteKbTableItem(item) && { icon: 'delete', label: t('action.delete'), onClick: () => h.onDelete!(item), color: 'red' as const, permissionLocked: gp ? !gp.canDelete : false },
  ];
}

/** All Records rows extended with sourceName/sourceType from getSourceDisplay */
export function isAllRecordDisplayRow(item: TableItem): item is AllRecordItem {
  return 'sourceName' in item && 'sourceType' in item;
}

// Room for the preview, go-to-parent and more buttons.
const ACTIONS_WIDTH = '104px';
/** Phones keep only the 40px menu button (Open in the menu previews), plus go-to-parent on search results. */
const actionsWidth = (isMobile: boolean, hasGoToParent: boolean): string =>
  !isMobile ? ACTIONS_WIDTH : hasGoToParent ? '88px' : '56px';
/** Width of the slim table scrollbar (`--table-scrollbar` in globals.css; 0 on touch screens), kept beside the rows. */
const KB_SCROLLBAR_GUTTER = 'var(--table-scrollbar)';
/** Size and date values stay on one line; a column narrower than its value ends in an ellipsis. */
const ONE_LINE: React.CSSProperties = { whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis', minWidth: 0 };

const ACTION_SLOT: React.CSSProperties = { width: 24, display: 'flex', justifyContent: 'center', flexShrink: 0 };
export const ROW_ACTION_BUTTON: React.CSSProperties = {
  cursor: 'pointer',
  width: 24,
  height: 24,
  minWidth: 24,
  padding: 0,
  borderRadius: 'var(--radius-1)',
};

// Phones get the 44px touch target; the header row grows with it so the button is not clipped
const headerHeight = (isMobile: boolean) => (isMobile ? 44 : 36);

interface TableHeaderCellProps {
  label: string;
  field?: SortField;
  sortable?: boolean;
  width?: string;
  /** Floor when the table is narrower than the columns' widths (they shrink together). */
  minWidth?: string;
  flex?: number | string;
  /** 'center' for every column except File name. */
  align?: 'start' | 'center';
  sort?: SortConfig | AllRecordsSortConfig;
  onSort?: (config: SortConfig | AllRecordsSortConfig) => void;
}

export function TableHeaderCell({
  label,
  field,
  sortable,
  width,
  minWidth,
  flex,
  align = 'start',
  sort,
  onSort,
}: TableHeaderCellProps) {
  const isMobile = useIsMobile();
  const isActive = sortable && field && sort?.field === field;

  const handleClick = () => {
    if (sortable && field && sort && onSort) {
      const newOrder: SortOrder =
        sort?.field === field && sort?.order === 'asc' ? 'desc' : 'asc';
      onSort?.({ field, order: newOrder } as SortConfig | AllRecordsSortConfig);
    }
  };

  if (sortable) {
    const ariaSort = isActive ? (sort?.order === 'asc' ? 'ascending' : 'descending') : 'none';
    return (
      // The cell carries the column semantics and sort state; the button inside only acts.
      <Flex
        role="columnheader"
        aria-sort={ariaSort}
        style={{
          width,
          flex,
          // File name has its own floor so the fixed columns give way first
          minWidth: flex ? minWidth ?? 0 : minWidth,
          overflow: flex ? 'hidden' : undefined,
          height: headerHeight(isMobile),
        }}
      >
        <Button
          variant="ghost"
          size="1"
          color="gray"
          className="table-sort-button"
          onClick={handleClick}
          style={{
            width: '100%',
            minWidth: 0,
            justifyContent: align === 'center' ? 'center' : 'flex-start',
            height: headerHeight(isMobile),
            // Radix ghost buttons pull out by their padding, which made neighbouring labels touch
            margin: 0,
            // Radix buttons are content-box; the padding must sit inside the column width
            boxSizing: 'border-box',
            padding: '0 var(--space-2)',
            cursor: 'pointer',
            backgroundColor: 'transparent',
          }}
        >
          {/* A label longer than the column (some translations) ends in an ellipsis; the sort icon stays */}
          <Text size="1" style={{ color: 'var(--neutral-11)', fontWeight: 400, ...ONE_LINE }}>
            {label}
          </Text>
          {/* The ligature name is text; hidden, the button's name is the column label alone.
              One arrow that rotates for descending; unsorted columns show it faintly on hover. */}
          <span
            aria-hidden="true"
            className="table-sort-arrow"
            data-dir={isActive ? sort?.order : 'none'}
          >
            <MaterialIcon name="arrow_upward" size={14} color={isActive ? 'var(--neutral-12)' : 'var(--neutral-11)'} />
          </span>
        </Button>
      </Flex>
    );
  }

  return (
    <Flex
      role="columnheader"
      align="center"
      justify={align === 'center' ? 'center' : 'start'}
      gap="1"
      style={{
        width,
        // File name has its own floor so the fixed columns give way first
        minWidth: flex ? minWidth ?? 0 : minWidth,
        overflow: flex ? 'hidden' : undefined,
        flex,
        height: 36,
        padding: '0 var(--space-2)',
      }}
    >
      <Text size="1" style={{ color: 'var(--neutral-11)', fontWeight: 400, ...ONE_LINE }}>
        {label}
      </Text>
    </Flex>
  );
}

interface TableRowProps {
  item: TableItem;
  isSelected: boolean;
  showSourceColumn?: boolean;
  showCheckbox?: boolean;
  isMobile: boolean;
  /** Author, Size and Created are left out (small screen, or no room in the table). */
  hideDetails: boolean;
  /** The Author cell; off in Collections, whose uploads carry no author. */
  showAuthor: boolean;
  hideExtras: boolean;
  extraColumns?: KbListExtraColumns | null;
  onSelect: () => void;
  onClick: () => void;
  onOpen: () => void;
  onPreview?: (item: TableItem, opts?: KbPreviewOptions) => void;
  onGoToParent?: (item: KnowledgeHubNode) => void;
  onRename?: (item: TableItem, newName: string) => Promise<void>;
  onReindex?: (item: TableItem, statusFilters?: string[]) => void;
  onReplace?: (item: TableItem) => void;
  onMove?: (item: TableItem) => void;
  onDelete?: (item: TableItem) => void;
  onDownload?: (item: TableItem) => void;
  revealIndex?: number;
}

function TableRow({
  item,
  isSelected,
  showSourceColumn,
  showCheckbox = true,
  isMobile,
  hideDetails,
  showAuthor,
  hideExtras,
  extraColumns = null,
  onSelect,
  onClick,
  onOpen,
  onPreview,
  onGoToParent,
  onRename,
  onReindex,
  onReplace,
  onMove,
  onDelete,
  onDownload,
  revealIndex = 0,
}: TableRowProps) {
  const { t } = useTranslation();
  const hubItem = isKnowledgeHubNode(item) ? item : null;
  const reasonReader = useIndexingReasonReader(hubItem?.uploadedBy, hubItem?.reason);
  const reader = hubItem ? reasonReader : undefined;
  const canHover = useCanHover();
  const [isHovered, setIsHovered] = useState(false);
  const pointerDownRef = useRef<{ x: number; y: number } | null>(null);
  const [isMenuOpen, setIsMenuOpen] = useState(false);
  const [isEditing, setIsEditing] = useState(false);
  const menuExtras = useKbItemMenuExtras(item);
  const [editValue, setEditValue] = useState('');
  const [isNameTruncated, setIsNameTruncated] = useState(false);
  const editInputRef = useRef<HTMLInputElement>(null);
  const nameRef = useRef<HTMLSpanElement>(null);
  const [inputWidth, setInputWidth] = useState<number | undefined>(undefined);
  const measureRef = useRef<HTMLSpanElement>(null);
  const rowRef = useRef<HTMLDivElement>(null);

  // Determine if item is a file (record) for extension preservation
  const isFile = isKnowledgeHubNode(item)
    ? item.nodeType === 'record'
    : item.type === 'file';

  // Per-item permission (Knowledge Hub nodes only) — a shared item can have a
  // lower role than the folder it's listed in, so gate actions on the item's
  // own permission rather than just whether the parent passed a callback.
  const canEditItem = isKnowledgeHubNode(item)
    ? (item.permission?.canEdit ?? false)
    : true;
  const groupPermissions = useCollectionGroupPermissions();

  // Split name into base and extension for files
  const getNameParts = (name: string) => {
    if (!isFile) return { baseName: name, extension: '' };
    const lastDot = name.lastIndexOf('.');
    if (lastDot <= 0) return { baseName: name, extension: '' };
    return { baseName: name.substring(0, lastDot), extension: name.substring(lastDot) };
  };

  // Measure text width using a hidden span
  const measureTextWidth = (text: string) => {
    if (measureRef.current) {
      measureRef.current.textContent = text || ' ';
      return measureRef.current.offsetWidth;
    }
    return undefined;
  };

  useEffect(() => {
    if (isEditing && editInputRef.current) {
      editInputRef.current.focus();
      editInputRef.current.select();
      // Measure initial text width
      const width = measureTextWidth(editValue);
      if (width !== undefined) {
        setInputWidth(width + 24); // 12px padding + border buffer
      }
    }
  }, [isEditing]);

  // The rename field is gone once the edit ends: the row takes the focus back, unless it moved elsewhere.
  const wasEditing = useRef(false);
  useEffect(() => {
    if (wasEditing.current && !isEditing && document.activeElement === document.body) {
      rowRef.current?.focus({ preventScroll: true });
    }
    wasEditing.current = isEditing;
  }, [isEditing]);

  // Tooltip only when the name is actually cut off.
  useEffect(() => {
    if (isEditing) return;
    const el = nameRef.current;
    if (!el) return;
    const check = () => setIsNameTruncated(el.scrollWidth > el.clientWidth + 1);
    check();
    const observer = new ResizeObserver(check);
    observer.observe(el);
    return () => observer.disconnect();
  }, [item.name, isEditing]);

  const startEditing = () => {
    const { baseName } = getNameParts(item.name);
    setEditValue(baseName);
    setIsEditing(true);
    setIsMenuOpen(false);
  };

  const handleRenameSave = async () => {
    const trimmed = editValue.trim();
    const { baseName, extension } = getNameParts(item.name);
    if (!trimmed || trimmed === baseName) {
      setIsEditing(false);
      return;
    }
    const newName = trimmed + extension;
    try {
      await onRename!(item, newName);
    } catch {
      // Error toast handled by parent; revert
    }
    setIsEditing(false);
  };

  const handleRenameKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      e.stopPropagation();
      handleRenameSave();
    } else if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      setIsEditing(false);
    }
  };

  // Determine if item is a folder/container (all navigable container types)
  const isHubNode = isKnowledgeHubNode(item);
  const isFolder = isHubNode
    ? ['kb', 'app', 'folder', 'recordGroup'].includes(item.nodeType)
    : item.type === 'folder';

  const canPreview =
    !!onPreview && isHubNode && item.nodeType === 'record' && item.previewRenderable !== false;
  // The address of a parent needs its type, which only `parent` carries; an App has none.
  const parentTarget =
    onGoToParent && isHubNode && item.nodeType !== 'app' && item.parent?.id ? item : null;

  // Phones show the status and source as text under the name instead of in their own columns.
  const mobileSubtitle = isMobile
    ? [
        getKbItemStatusLabel(item, t, true, reader),
        showSourceColumn && isAllRecordDisplayRow(item) ? item.sourceName : '',
      ]
        .filter(Boolean)
        .join(' · ')
    : '';

  // Keyboard event handler
  const handleKeyDown = (e: React.KeyboardEvent) => {
    // A key on a button inside the row presses that button only.
    if (isEditing || e.target !== e.currentTarget) return;
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      onSelect();
    }
  };

  return (
    <Flex
      ref={rowRef}
      data-kb-item={item.id}
      // kb-table-row: background eases on hover and the focus ring shows for the keyboard only
      className="kb-row-in kb-table-row table-row"
      align="center"
      tabIndex={0}
      role="row"
      aria-selected={isSelected}
      aria-label={item.name}
      style={{
        height: '60px',
        animationDelay: rowRevealDelay(revealIndex),
        backgroundColor: isSelected
          ? 'var(--accent-a3)'
          : isHovered
          ? 'var(--olive-2)'
          : 'var(--olive-1)',
        borderBottom: '1px solid var(--olive-3)',
        cursor: 'pointer',
        backdropFilter: 'var(--frost-filter-subtle)',
      }}
      onMouseEnter={() => setIsHovered(true)}
      onMouseLeave={() => setIsHovered(false)}
      onKeyDown={handleKeyDown}
      onPointerDown={(e) => {
        pointerDownRef.current = { x: e.clientX, y: e.clientY };
      }}
      onClick={(e) => {
        const down = pointerDownRef.current;
        pointerDownRef.current = null;
        // Selecting a name to copy it, or a drag, does not open the row.
        const selection = typeof window === 'undefined' ? '' : window.getSelection()?.toString() ?? '';
        if (isPlainRowClick(down, e, selection)) onClick();
      }}
    >
      {/* Checkbox column — kept as a spacer when hidden so the file name doesn't shift left */}
      <Flex
        role={showCheckbox ? 'cell' : undefined}
        data-table-select={showCheckbox ? '' : undefined}
        aria-hidden={showCheckbox ? undefined : true}
        align="center"
        justify="center"
        style={{ width: '36px', flexShrink: 0, padding: '0 8px', cursor: showCheckbox ? 'pointer' : 'default' }}
        onClick={(e: React.MouseEvent) => {
          e.stopPropagation();
          if (showCheckbox) onSelect();
        }}
      >
        {showCheckbox && (
          <Checkbox
            size="1"
            checked={isSelected}
            aria-label={t('kb.rowActions.select', { name: item.name })}
            onCheckedChange={() => onSelect()}
            onClick={(e: React.MouseEvent) => e.stopPropagation()}
            style={{cursor: 'pointer'}}
          />
        )}
      </Flex>

      {/* File Name */}
      <Flex
        role="cell"
        align="center"
        gap="2"
        style={{ flex: KB_NAME_FLEX, padding: '0 var(--space-2)', minWidth: KB_NAME_MIN }}
      >
        <KbNodeNameIcon
          isKnowledgeHub={isKnowledgeHubNode(item)}
          nodeType={isKnowledgeHubNode(item) ? item.nodeType : undefined}
          connector={isKnowledgeHubNode(item) ? item.connector : undefined}
          subType={isKnowledgeHubNode(item) ? item.subType : undefined}
          extension={isKnowledgeHubNode(item) ? item.extension : undefined}
          mimeType={isKnowledgeHubNode(item) ? item.mimeType ?? undefined : undefined}
          legacyType={!isKnowledgeHubNode(item) ? item.type : undefined}
          legacyFileType={!isKnowledgeHubNode(item) ? item.fileType : undefined}
          name={item.name}
          size={20}
          isPlaceholder={isKnowledgeHubNode(item) ? item.isPlaceholder : undefined}
        />
        {isEditing ? (
          <>
            {/* Hidden span to measure text width */}
            <span
              ref={measureRef}
              style={{
                position: 'absolute',
                visibility: 'hidden',
                whiteSpace: 'pre',
                font: 'inherit',
                fontSize: '14px',
                padding: 'var(--space-1) var(--space-2)',
              }}
            />
            <input
              ref={editInputRef}
              value={editValue}
              onChange={(e) => {
                setEditValue(e.target.value);
                const width = measureTextWidth(e.target.value);
                if (width !== undefined) {
                  setInputWidth(width + 24);
                }
              }}
              onBlur={handleRenameSave}
              onKeyDown={handleRenameKeyDown}
              onClick={(e) => e.stopPropagation()}
              onDoubleClick={(e) => e.stopPropagation()}
              style={{
                font: 'inherit',
                fontSize: '14px',
                color: 'var(--slate-12)',
                backgroundColor: 'var(--slate-1)',
                border: '1px solid var(--accent-8)',
                borderRadius: 'var(--radius-1)',
                padding: 'var(--space-1) var(--space-2)',
                outline: 'none',
                width: inputWidth ? `${inputWidth}px` : 'auto',
                minWidth: '60px',
                maxWidth: '100%',
              }}
            />
          </>
        ) : (
          <Flex direction="column" style={{ minWidth: 0, flex: '0 1 auto' }}>
          <Tooltip
            content={item.name}
            delayDuration={200}
            open={isNameTruncated ? undefined : false}
          >
            <Text
              ref={nameRef}
              size="2"
              onClick={onRename && canEditItem && groupPermissions.canEdit && canHover ? (e: React.MouseEvent) => {
                e.stopPropagation();
                startEditing();
              } : undefined}
              style={{
                // Shrinks to fit so the badges that follow sit right after the name.
                flex: '0 1 auto',
                minWidth: 0,
                color: 'var(--neutral-12)',
                fontWeight: 500,
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
                cursor: onRename && canEditItem && groupPermissions.canEdit && canHover ? 'text' : 'default',
              }}
            >
              {item.name}
            </Text>
          </Tooltip>
          {/* Phones drop the Status and Source columns; their text moves under the name. */}
          {isMobile && mobileSubtitle && (
            <Text size="1" style={{ color: 'var(--neutral-11)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
              {mobileSubtitle}
            </Text>
          )}
          </Flex>
        )}
        {!isEditing && isKnowledgeHubNode(item) && (
          <DemoSourceBadge connectorId={item.connectorId} />
        )}
        {isFolder && !item.hasChildren && <EmptyBadge />}
      </Flex>

      {/* Status — tooltip only when an icon exists (avoid empty tooltip when status is null) */}
      {!isMobile && (
      <Flex role="cell" align="center" justify="center" style={{ width: kbCol('status'), minWidth: kbColMin('status'), padding: '0 var(--space-2)' }}>
        {(() => {
          if (shouldHideIndexingStatusForHubRecord(item)) {
            return (
              <Text size="1" style={{ color: 'var(--slate-11)' }}>
                —
              </Text>
            );
          }
          const statusIcon = getKbItemStatusIcon(item, isFolder);
          const statusLabel = getKbItemStatusLabel(item, t, true, reader);
          if (!statusIcon) {
            return <Box style={{ display: 'inline-flex', minHeight: '20px' }} />;
          }
          return (
            <Tooltip content={statusLabel} side="top" delayDuration={200}>
              <Box style={{ display: 'inline-flex' }}>{statusIcon}</Box>
            </Tooltip>
          );
        })()}
      </Flex>
      )}

      {/* Source — All Records rows only; icon + source name on hover */}
      {!isMobile && showSourceColumn && isAllRecordDisplayRow(item) && (
        <Flex role="cell" align="center" justify="center" gap="2" style={{ width: kbCol('source'), minWidth: kbColMin('source'), padding: '0 var(--space-2)' }}>
          <Tooltip content={item.sourceName} side="top" delayDuration={200}>
            <Box style={{ display: 'inline-flex', alignItems: 'center', justifyContent: 'center' }}>
              {item.sourceType === 'collection' ? (
                <FolderIcon variant="default" size={20} color="var(--accent-11)" />
              ) : (
                <ConnectorIcon type={item.sourceType} size={16} />
              )}
            </Box>
          </Tooltip>
        </Flex>
      )}

      {/* Author — hidden below desktop like Size and Created; a dash when the source records none */}
      {showAuthor && (
        <Flex role="cell" align="center" justify="center" style={{ width: kbCol('author'), minWidth: kbColMin('author'), padding: '0 var(--space-2)', overflow: 'hidden' }}>
          {isKnowledgeHubNode(item) && item.nodeType === 'record' && item.author?.name ? (
            <AuthorName name={item.author.name} />
          ) : (
            <Text size="2" style={{ color: 'var(--neutral-11)', fontWeight: 500 }}>—</Text>
          )}
        </Flex>
      )}

      {/* Size — hidden on mobile to keep the row readable */}
      {!hideDetails && (
        <Flex role="cell" align="center" justify="center" style={{ width: kbCol('size'), minWidth: kbColMin('size'), padding: '0 var(--space-2)', overflow: 'hidden' }}>
          <Text size="2" style={{ color: 'var(--neutral-11)', fontWeight: 500, ...ONE_LINE }}>
            {isKnowledgeHubNode(item)
              ? formatSize(item.sizeInBytes ?? undefined)
              : formatSize(item.size)
            }
          </Text>
        </Flex>
      )}

      {/* Created — hidden on mobile. Skip when timestamp is 0 (source has no real value). */}
      {!hideDetails && (
        <Flex role="cell" align="center" justify="center" style={{ width: kbCol('created'), minWidth: kbColMin('created'), padding: '0 var(--space-2)', overflow: 'hidden' }}>
          <Text size="2" style={{ color: 'var(--neutral-11)', fontWeight: 500, ...ONE_LINE }}>
            {isKnowledgeHubNode(item)
              ? (item.createdAt ? formatDate(item.createdAt) : '—')
              : (item.createdAt ? formatDate(item.createdAt) : '—')
            }
          </Text>
        </Flex>
      )}

      {/* Updated — hidden on mobile. Skip when timestamp is 0. */}
      {!isMobile && (
        <Flex role="cell" align="center" justify="center" style={{ width: kbCol('updated'), minWidth: kbColMin('updated'), padding: '0 var(--space-2)', overflow: 'hidden' }}>
          {(() => {
            const updated = (
              <Text size="2" style={{ color: 'var(--neutral-11)', fontWeight: 500, ...ONE_LINE }}>
                {item.updatedAt ? formatDate(item.updatedAt) : '—'}
              </Text>
            );
            const modifier = isKnowledgeHubNode(item) && item.nodeType === 'record' ? item.lastModifiedBy?.name : undefined;
            return modifier ? (
              <Tooltip content={t('table.lastModifiedBy', { name: modifier })} side="top" delayDuration={200}>
                {updated}
              </Tooltip>
            ) : updated;
          })()}
        </Flex>
      )}

      {/* display: contents keeps the extension's own layout; the wrapper only gives it the cell role */}
      {!hideExtras && extraColumns ? <Box role="cell" style={{ display: 'contents' }}>{extraColumns.cell(item)}</Box> : null}

      {/* Actions */}
      {/* A slot per action the list offers, filled or not, so the icons line up from row to row. */}
      {/* Never shrinks: the row menu stays reachable however the columns are sized */}
      <Box aria-hidden data-kb-fill style={{ flex: KB_FILL_FLEX }} />
      <Flex role="cell" align="center" justify="center" gap="2" style={{ width: actionsWidth(isMobile, !!onGoToParent), flexShrink: 0, padding: '0 var(--space-2)' }}>
        {onPreview && !isMobile && (
          <Box style={ACTION_SLOT}>
            {canPreview && (
              <Tooltip content={t('kb.rowActions.preview')} side="top" delayDuration={200}>
                <IconButton
                  variant="ghost"
                  size="1"
                  color="gray"
                  aria-label={t('kb.rowActions.preview')}
                  onClick={(e) => {
                    e.stopPropagation();
                    onPreview!(item);
                  }}
                  style={ROW_ACTION_BUTTON}
                >
                  <MaterialIcon name="visibility" size={16} color="var(--neutral-11)" />
                </IconButton>
              </Tooltip>
            )}
          </Box>
        )}
        {onGoToParent && (
          <Box style={ACTION_SLOT}>
            {parentTarget && (
              <Tooltip
                content={parentTarget.parent?.name ? t('kb.rowActions.goToNamed', { name: parentTarget.parent.name }) : t('kb.rowActions.goToParent')}
                side="top"
                delayDuration={200}
              >
                <IconButton
                  variant="ghost"
                  size="1"
                  color="gray"
                  aria-label={t('kb.rowActions.goToParent')}
                  onClick={(e) => {
                    e.stopPropagation();
                    onGoToParent!(parentTarget);
                  }}
                  style={ROW_ACTION_BUTTON}
                >
                  <MaterialIcon name="north_west" size={16} color="var(--neutral-11)" />
                </IconButton>
              </Tooltip>
            )}
          </Box>
        )}
        <Box style={isMobile ? { ...ACTION_SLOT, width: 40 } : ACTION_SLOT}>
          <ItemActionMenu
            triggerSize={isMobile ? '3' : '1'}
            open={isMenuOpen}
            onOpenChange={setIsMenuOpen}
            triggerLabel={t('kb.rowActions.moreFor', { name: item.name })}
            actions={getKbItemMenuActions(item, t, {
              onOpen,
              onDetails:
                onPreview && isHubNode
                  ? () => onPreview(item, { tab: 'file-details' })
                  : undefined,
              onStartRename: startEditing,
              onDownload,
              onRename,
              onReindex,
              onReplace,
              onMove,
              onDelete,
              groupPermissions,
              extraActions: [...(extraColumns?.menuActions?.(item) ?? []), ...menuExtras.actions],
            })}
          />
          {menuExtras.node}
        </Box>
      </Flex>
    </Flex>
  );
}

interface KbListViewProps {
  items: TableItem[];
  selectedItems: Set<string>;
  allSelected: boolean;
  showSourceColumn?: boolean;
  /** The Author column. Collections leave it out: an uploaded file has no author edge, only its uploader as creator. */
  showAuthorColumn?: boolean;
  showCheckbox?: boolean;
  extraColumns?: KbListExtraColumns | null;
  sort: SortConfig | AllRecordsSortConfig;
  pagination?: {
    limit: number;
    totalItems: number;
    startIndex?: number;
    endIndex?: number;
    hasNext: boolean;
    hasPrev: boolean;
    nextCursor?: string | null;
    prevCursor?: string | null;
  };
  onSelectAll: () => void;
  onSelectItem: (id: string) => void;
  onItemClick: (item: TableItem) => void;
  onSort: (config: SortConfig | AllRecordsSortConfig) => void;
  onCursorChange?: (cursor: string | null, direction?: 'next' | 'prev') => void;
  onLimitChange?: (limit: number) => void;
  onPreview?: (item: TableItem, opts?: KbPreviewOptions) => void;
  /** Set while the rows are search or filter results: each row then offers its parent. */
  onGoToParent?: (item: KnowledgeHubNode) => void;
  onRename?: (item: TableItem, newName: string) => Promise<void>;
  onReindex?: (item: TableItem, statusFilters?: string[]) => void;
  onReplace?: (item: TableItem) => void;
  onMove?: (item: TableItem) => void;
  onDelete?: (item: TableItem) => void;
  onDownload?: (item: TableItem) => void;
  /** Rows are on their way: hold the header and shimmer the body until they land. */
  loading?: boolean;
  /** False when no collection is open (a search at the Collections root): see `needsCollectionContext`. */
  hasCollectionContext?: boolean;
}

const SKELETON_ROWS = 18;
const SKELETON_FADE_MS = 180;

export function KbListView({
  items,
  selectedItems,
  allSelected,
  showSourceColumn,
  showAuthorColumn = true,
  showCheckbox = true,
  extraColumns = null,
  sort,
  pagination,
  onSelectAll,
  onSelectItem,
  onItemClick,
  onSort,
  onCursorChange,
  onLimitChange,
  onPreview,
  onGoToParent,
  onRename,
  onReindex,
  onReplace,
  onMove,
  onDelete,
  onDownload,
  loading = false,
  hasCollectionContext = true,
}: KbListViewProps) {
  const allows = (item: TableItem, action: 'rename' | 'move' | 'delete') =>
    hasCollectionContext || !needsCollectionContext(item, action);
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const belowDesktop = useIsBelowDesktop();
  // After a load the skeleton stays under the rows while they land one by one,
  // so each placeholder is replaced in place instead of the body going blank.
  const [revealing, setRevealing] = useState(false);
  const [wasLoading, setWasLoading] = useState(loading);
  if (wasLoading !== loading) {
    setWasLoading(loading);
    setRevealing(wasLoading && !loading);
  }

  // Select-all reads "some" when part of the page is selected; clicking it then selects the whole page.
  const someSelected = !allSelected && items.some((item) => selectedItems.has(item.id));
  // Shift-click on a row's box sets every row from the last clicked box to the clicked row's new state.
  const anchorIdRef = useRef<string | null>(null);
  const shiftKeyRef = useRef(false);
  const selectRow = (id: string) => {
    if (shiftKeyRef.current && anchorIdRef.current) {
      const select = !selectedItems.has(id);
      const range = idsInRange(items.map((item) => item.id), anchorIdRef.current, id);
      for (const rangeId of range) {
        if (selectedItems.has(rangeId) !== select) onSelectItem(rangeId);
      }
    } else {
      onSelectItem(id);
    }
    anchorIdRef.current = id;
    shiftKeyRef.current = false;
  };
  // The header casts a shadow once rows scroll under it.
  const [headStuck, setHeadStuck] = useState(false);

  // Columns in screen order; each header boundary can be dragged (not on phones).
  const { style: columnWidthStyle, startResize, reset: resetColumns, widths: columnWidths } = useKbColumnWidths(extraColumns?.columns);
  const fitSum = (columns: string[]) => columns.reduce((n, c) => n + (columnWidths[c] ?? 0), 0);

  // Rather than run past the table's edge, columns drop when they cannot fit at their minimum
  // widths: Author, Size and Created first, then an extension's columns.
  const rowsRef = useRef<HTMLDivElement>(null);
  const [tableWidth, setTableWidth] = useState<number | null>(null);
  useLayoutEffect(() => {
    const el = rowsRef.current;
    if (!el) return;
    setTableWidth(el.clientWidth || null);
    const observer = new ResizeObserver(() => setTableWidth(el.clientWidth || null));
    observer.observe(el);
    return () => observer.disconnect();
  }, []);
  const fits = (px: number) => tableWidth === null || tableWidth >= px;
  // File name's floor as rendered: min(160px, 15%) of the table
  const nameMin = Math.min(KB_NAME_MIN_PX, (tableWidth ?? Infinity) * 0.15);
  const coreMin =
    36 + nameMin + parseInt(actionsWidth(isMobile, !!onGoToParent), 10) +
    fitSum(showSourceColumn ? ['status', 'source', 'updated'] : ['status', 'updated']) +
    fitSum((extraColumns?.columns ?? []).map((c) => c.id));
  const hideExtras = belowDesktop || !fits(coreMin);
  const detailColumns: KbColumn[] = showAuthorColumn ? ['author', 'size', 'created'] : ['size', 'created'];
  const hideDetails = hideExtras || !fits(coreMin + fitSum(detailColumns));
  const showAuthor = showAuthorColumn && !hideDetails;
  const shownExtras = !hideExtras ? (extraColumns?.columns ?? []) : [];
  const resizeHandle = (column: string) => {
    if (isMobile) return null;
    const label = column === 'name' ? t('table.fileName') : headerLabel(column);
    return (
      <ColumnResizeHandle
        label={t('table.resizeColumn', { column: label })}
        column={column}
        onPointerDown={(e) => startResize(e, column)}
        onReset={resetColumns}
      />
    );
  };
  function headerLabel(c: string) {
    const builtIn: Record<string, string> = { status: t('table.status'), source: t('table.source'), author: t('table.author'), size: t('table.size'), created: t('table.created'), updated: t('table.updated') };
    return builtIn[c] ?? shownExtras.find((x) => x.id === c)?.label ?? c;
  }

  return (
    // display: contents keeps the header and body as the parent's flex children while the
    // column-width variables reach every cell inside.
    <div style={{ display: 'contents', ...columnWidthStyle }}>
      {/* The table holds only its rows; the loading status and the pager sit outside it. */}
      <div role="table" style={{ display: 'contents' }}>
      {/* Table Header */}
      <Box
        className="table-head"
        data-stuck={headStuck}
        style={{
          position: 'relative',
          zIndex: 1,
          // Over the rows' scrollbar gutter, so the header's columns line up with theirs
          paddingRight: KB_SCROLLBAR_GUTTER,
          borderBottom: '1px solid var(--olive-3)',
          backgroundColor: 'var(--olive-2)',
          backdropFilter: 'var(--frost-filter-subtle)',
          flexShrink: 0,
        }}
      >
      <Flex
        role="row"
        align="center"
        style={{ height: headerHeight(isMobile) }}
      >
        {/* Checkbox column — kept as a spacer when hidden so the File Name column doesn't shift left */}
        <Flex
          role={showCheckbox ? 'columnheader' : undefined}
          aria-hidden={showCheckbox ? undefined : true}
          align="center"
          justify="center"
          style={{ width: '36px', flexShrink: 0, padding: '0 var(--space-2)', cursor: showCheckbox ? 'pointer' : 'default' }}
          onClick={(e: React.MouseEvent) => e.stopPropagation()}
        >
          {showCheckbox && (
            <Checkbox
              size="1"
              checked={allSelected ? true : someSelected ? 'indeterminate' : false}
              aria-label={t('table.selectAll')}
              onCheckedChange={() => {
                anchorIdRef.current = null;
                onSelectAll();
              }}
              style={{cursor: 'pointer'}}
            />
          )}
        </Flex>

        {/* File Name */}
        <TableHeaderCell label={t('table.fileName')} field="name" sortable flex={KB_NAME_FLEX} minWidth={KB_NAME_MIN} sort={sort} onSort={onSort} />
        {resizeHandle('name')}

        {/* Status — on phones it moves under the name */}
        {!isMobile && <TableHeaderCell label={t('table.status')} width={kbCol('status')} minWidth={kbColMin('status')} align="center" sort={sort} onSort={onSort} />}
        {!isMobile && resizeHandle('status')}

        {/* Source - Only shown in All Records mode, under the name on phones */}
        {showSourceColumn && !isMobile && (
          <TableHeaderCell label={t('table.source')} width={kbCol('source')} minWidth={kbColMin('source')} align="center" sort={sort} onSort={onSort} />
        )}
        {showSourceColumn && !isMobile && resizeHandle('source')}

        {showAuthor && (
          <TableHeaderCell label={t('table.author')} width={kbCol('author')} minWidth={kbColMin('author')} align="center" sort={sort} onSort={onSort} />
        )}
        {showAuthor && resizeHandle('author')}

        {/* Size — hidden below desktop */}
        {!hideDetails && (
          <TableHeaderCell label={t('table.size')} field="size" sortable width={kbCol('size')} minWidth={kbColMin('size')} align="center" sort={sort} onSort={onSort} />
        )}
        {!hideDetails && resizeHandle('size')}

        {/* Created — hidden below desktop */}
        {!hideDetails && (
          <TableHeaderCell label={t('table.created')} field="createdAt" sortable width={kbCol('created')} minWidth={kbColMin('created')} align="center" sort={sort} onSort={onSort} />
        )}
        {!hideDetails && resizeHandle('created')}

        {/* Updated — hidden on mobile */}
        {!isMobile && (
          <TableHeaderCell label={t('table.updated')} field="updatedAt" sortable width={kbCol('updated')} minWidth={kbColMin('updated')} align="center" sort={sort} onSort={onSort} />
        )}
        {!isMobile && resizeHandle('updated')}

        {shownExtras.map((c) => (
          <React.Fragment key={c.id}>
            <TableHeaderCell label={c.label} width={kbColVar(c.id, c.width)} minWidth={kbColVar(c.id, c.width)} align="center" />
            {resizeHandle(c.id)}
          </React.Fragment>
        ))}

        <Box aria-hidden data-kb-fill style={{ flex: KB_FILL_FLEX }} />
        {/* Actions */}
        <Flex
          role="columnheader"
          align="center"
          justify="center"
          style={{ width: actionsWidth(isMobile, !!onGoToParent), flexShrink: 0, height: headerHeight(isMobile) }}
        >
          {/* Phones have no room for the label; it stays for screen readers */}
          {isMobile ? (
            <VisuallyHidden>{t('table.actions')}</VisuallyHidden>
          ) : (
            <Text size="1" style={{ color: 'var(--neutral-11)', fontWeight: 400 }}>
              {t('table.actions')}
            </Text>
          )}
        </Flex>
      </Flex>
      </Box>

      {/* Table Body */}
      <Box style={{ position: 'relative', flex: 1, minHeight: 0, display: 'flex', flexDirection: 'column' }}>
      {(loading || revealing) && (
        // Only a picture of rows: the loading state is announced outside the table.
        <Box
          aria-hidden
          onAnimationEnd={(e) => {
            if (e.target === e.currentTarget) setRevealing(false);
          }}
          style={{
            position: 'absolute',
            inset: 0,
            // Clear of the rows' scrollbar gutter, so the bars sit under their headers
            right: KB_SCROLLBAR_GUTTER,
            overflow: 'hidden',
            pointerEvents: 'none',
            animation: loading
              ? undefined
              : `kbSkeletonOut ${SKELETON_FADE_MS}ms ease-out ${rowRevealEndMs(items.length)}ms forwards`,
          }}
        >
          <TableSkeleton
            rows={SKELETON_ROWS}
            rowHeight={60}
            hasCheckbox={showCheckbox}
            checkboxWidth={36}
            actionsWidth={parseInt(actionsWidth(isMobile, !!onGoToParent), 10)}
            columns={[
              // The rows keep the checkbox's room when it is hidden
              ...(showCheckbox ? [] : [{ width: '36px', barWidth: 0 }]),
              { flex: KB_NAME_FLEX, minWidth: KB_NAME_MIN, barWidth: 0.62 },
              ...(!isMobile ? [{ width: kbCol('status'), minWidth: kbColMin('status'), barWidth: 0.45, align: 'center' as const }] : []),
              ...(showSourceColumn && !isMobile ? [{ width: kbCol('source'), minWidth: kbColMin('source'), barWidth: 0.45, align: 'center' as const }] : []),
              ...(showAuthor ? [{ width: kbCol('author'), minWidth: kbColMin('author'), barWidth: 0.6 }] : []),
              ...(!hideDetails ? [{ width: kbCol('size'), minWidth: kbColMin('size'), barWidth: 0.55, align: 'center' as const }, { width: kbCol('created'), minWidth: kbColMin('created'), barWidth: 0.7, align: 'center' as const }] : []),
              ...(!isMobile ? [{ width: kbCol('updated'), minWidth: kbColMin('updated'), barWidth: 0.7, align: 'center' as const }] : []),
              ...shownExtras.map((c) => ({ width: kbColVar(c.id, c.width), minWidth: kbColVar(c.id, c.width), barWidth: 0.6, align: 'center' as const })),
              // The rows' blank gap before Actions, so every bar sits under its header
              { flex: KB_FILL_FLEX, barWidth: 0 },
            ]}
          />
        </Box>
      )}
      <Box
        ref={rowsRef}
        role="rowgroup"
        // The slim table scrollbar shows where you are in a long list; its room is kept even when it is not needed
        data-table-scroll-area="list"
        style={{ position: 'relative', flex: 1, minHeight: 0, overflowY: 'auto', scrollbarGutter: 'stable' }}
        onScroll={(e) => {
          const stuck = e.currentTarget.scrollTop > 0;
          if (stuck !== headStuck) setHeadStuck(stuck);
        }}
        // Capture runs before a checkbox's own handler, which gets no event; the bubble resets it.
        onClickCapture={(e) => {
          shiftKeyRef.current = e.shiftKey;
        }}
        onClick={() => {
          shiftKeyRef.current = false;
        }}
        // A shift-click on a box must not also select the text between the two rows.
        onMouseDownCapture={(e) => {
          if (e.shiftKey && (e.target as HTMLElement).closest('[data-table-select]')) e.preventDefault();
        }}
      >
        {items.map((item, index) => (
          <TableRow
            key={item.id}
            revealIndex={index}
            item={item}
            isSelected={selectedItems.has(item.id)}
            showSourceColumn={showSourceColumn}
            showCheckbox={showCheckbox}
            isMobile={isMobile}
            hideDetails={hideDetails}
            showAuthor={showAuthor}
            hideExtras={hideExtras}
            extraColumns={extraColumns}
            onSelect={() => selectRow(item.id)}
            onClick={() => onItemClick(item)}
            onOpen={() => runItemMenuOpenFromMenu(item, onItemClick, onPreview)}
            onPreview={onPreview}
            onGoToParent={onGoToParent}
            onRename={allows(item, 'rename') ? onRename : undefined}
            onReindex={onReindex}
            onReplace={onReplace}
            onMove={allows(item, 'move') ? onMove : undefined}
            onDelete={allows(item, 'delete') ? onDelete : undefined}
            onDownload={onDownload}
          />
        ))}
        <Box aria-hidden style={{ height: 96 }} />
      </Box>
      {/* Rows dissolve under the floating composer dock instead of meeting it at a hard edge. */}
      <ProgressiveBlur height={104} />
      </Box>
      </div>

      {loading && (
        <VisuallyHidden role="status">{t('common.loading', { defaultValue: 'Loading' })}</VisuallyHidden>
      )}

      {/* Pagination */}
      {pagination && (
        <KbPaginationFooter pagination={pagination} onCursorChange={onCursorChange} onLimitChange={onLimitChange} />
      )}
    </div>
  );
}
