'use client';

import { useState, useRef } from 'react';
import { Flex, Box, Text, Checkbox, Tooltip } from '@radix-ui/themes';
import { IconButton } from '@/app/components/ui/icon-button';
import { Card } from '@/app/components/ui/card';
import { KbNodeNameIcon } from '../utils/kb-node-name-icon';
import { EmptyBadge } from './empty-badge';
import { RenameField, useFocusAfterRename } from './rename-field';
import { KbPaginationFooter } from './kb-pagination';
import { ItemActionMenu, type ItemActionMenuProps } from './item-action-menu';
import { useKbItemMenuExtras } from '@/config';
import {
  getKbItemMenuActions,
  getKbItemStatusIcon,
  getKbItemStatusLabel,
  isAllRecordDisplayRow,
  type KbListExtraColumns,
} from './kb-list-view';

type MenuActionList = ItemActionMenuProps['actions'];
import { ProgressiveBlur } from '@/app/components/ui/progressive-blur';
import { useIndexingReasonReader } from '../hooks/use-indexing-reason-reader';
import { formatDate, formatSize } from '@/lib/utils/formatters';
import {
  needsCollectionContext,
  runItemMenuOpenFromMenu,
  type KbPreviewOptions,
  shouldHideIndexingStatusForHubRecord,
} from '../utils/kb-table-item-actions';
import { useTranslation } from 'react-i18next';
import { useCanHover } from '@/lib/hooks/use-can-hover';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { useCollectionGroupPermissions } from '../hooks/use-collection-group-permissions';
import { DemoSourceBadge } from '@/app/(main)/workspace/connectors/demo-data/components';
import type {
  KnowledgeBaseItem,
  KnowledgeHubNode,
  AllRecordItem
} from '../types';

// Union type for items that can be displayed
type TableItem = KnowledgeBaseItem | KnowledgeHubNode | AllRecordItem;

// Type guard to check if item is KnowledgeHubNode
function isKnowledgeHubNode(item: TableItem): item is KnowledgeHubNode {
  return 'nodeType' in item && 'origin' in item;
}

interface GridCardProps {
  item: TableItem;
  isSelected: boolean;
  showCheckbox?: boolean;
  /** Something is selected: every card shows its checkbox, as in a selection mode. */
  selectionActive?: boolean;
  isMobile: boolean;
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
  /** Extra entries a build adds to the card's ⋯ menu. */
  extraActions?: MenuActionList;
}

function GridCard({
  item,
  isSelected,
  showCheckbox = true,
  selectionActive = false,
  isMobile,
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
  extraActions,
}: GridCardProps) {
  const { t } = useTranslation();
  const hubItem = isKnowledgeHubNode(item) ? item : null;
  const reasonReader = useIndexingReasonReader(hubItem?.uploadedBy, hubItem?.reason);
  const canHover = useCanHover();
  const [isMenuOpen, setIsMenuOpen] = useState(false);
  const [isEditing, setIsEditing] = useState(false);
  const menuExtras = useKbItemMenuExtras(item);
  const cardRef = useRef<HTMLDivElement>(null);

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

  useFocusAfterRename(cardRef, isEditing);

  const isHubNode = isKnowledgeHubNode(item);
  const isFolder = isHubNode
    ? ['kb', 'app', 'folder', 'recordGroup'].includes(item.nodeType)
    : item.type === 'folder';
  const canPreview =
    !!onPreview && !isMobile && isHubNode && item.nodeType === 'record' && item.previewRenderable !== false;
  // The address of a parent needs its type, which only `parent` carries; an App has none.
  const parentTarget =
    onGoToParent && isHubNode && item.nodeType !== 'app' && item.parent?.id ? item : null;

  const hideStatus = shouldHideIndexingStatusForHubRecord(item);
  const statusIcon = getKbItemStatusIcon(item, isFolder);
  // The card shows the short label; the reason (often a long sentence) is in the tooltip.
  const statusLabel = statusIcon ? getKbItemStatusLabel(item, t, true, hubItem ? reasonReader : undefined) : '';
  const statusShort = statusIcon ? getKbItemStatusLabel(item, t, false) : '';
  const size = isHubNode ? item.sizeInBytes : item.size;
  // One line of facts: where it comes from (All Records), how big, when it last changed.
  const meta = [
    isAllRecordDisplayRow(item) ? item.sourceName : '',
    !isFolder && size ? formatSize(size) : '',
    item.updatedAt ? formatDate(item.updatedAt) : '',
  ]
    .filter(Boolean)
    .join(' · ');

  // Else the checkbox takes the icon's place under the pointer or with the focus in the card (.hover-show).
  const checkboxStays = showCheckbox && (isSelected || selectionActive || !canHover);

  // Keyboard event handler
  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (isEditing || e.target !== e.currentTarget) return;
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      onSelect();
    }
  };

  return (
    <Card
      ref={cardRef}
      data-kb-item={item.id}
      padding="sm"
      selected={isSelected}
      className="hover-host"
      tabIndex={0}
      role="gridcell"
      aria-selected={isSelected}
      aria-label={item.name}
      style={{
        display: 'flex',
        flexDirection: 'column',
        gap: 'var(--space-2)',
        backgroundColor: isSelected ? 'var(--row-selected)' : undefined,
        userSelect: 'none',
      }}
      onPress={onClick}
      onKeyDown={handleKeyDown}
    >
      {/* Top row: selection, type, then the same actions a list row offers */}
      <Flex align="center" gap="2" style={{ height: isMobile ? 'var(--control-md)' : 'var(--control-sm)' }}>
        {/* Touch screens show the checkbox beside the icon. With a pointer it takes the icon's
            place on hover, so the icon never sits shifted behind an empty gap. */}
        <Box
          style={{
            position: 'relative',
            flexShrink: 0,
            display: 'flex',
            alignItems: 'center',
            gap: 'var(--space-2)',
            ...(canHover ? { width: 20, height: 20 } : {}),
          }}
        >
          <Flex
            align="center"
            className={canHover && !checkboxStays ? 'hover-show' : undefined}
            style={
              canHover
                ? {
                    position: 'absolute',
                    inset: 0,
                    justifyContent: 'center',
                    zIndex: 1,
                  }
                : { flexShrink: 0 }
            }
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
                style={{ cursor: 'pointer' }}
              />
            )}
          </Flex>
          <Box
            className={showCheckbox && canHover && !checkboxStays ? 'hover-hide' : undefined}
            style={{
              width: 20,
              height: 20,
              flexShrink: 0,
              display: 'flex',
              alignItems: 'center',
              opacity: canHover && checkboxStays ? 0 : undefined,
            }}
          >
            <KbNodeNameIcon
              isKnowledgeHub={isHubNode}
              nodeType={isHubNode ? item.nodeType : undefined}
              connector={isHubNode ? item.connector : undefined}
              subType={isHubNode ? item.subType : undefined}
              extension={isHubNode ? item.extension : undefined}
              mimeType={isHubNode ? item.mimeType ?? undefined : undefined}
              legacyType={!isHubNode ? item.type : undefined}
              legacyFileType={!isHubNode ? item.fileType : undefined}
              name={item.name}
              size={20}
              isPlaceholder={isHubNode ? item.isPlaceholder : undefined}
            />
          </Box>
        </Box>
        {isHubNode && <DemoSourceBadge connectorId={item.connectorId} />}
        <Box style={{ flex: 1 }} />
        {canPreview && (
          <IconButton
            icon="visibility"
            tooltip
            aria-label={t('kb.rowActions.preview')}
            onClick={(e) => {
              e.stopPropagation();
              onPreview!(item);
            }}
          />
        )}
        {parentTarget && (
          <IconButton
            size={isMobile ? 'md' : 'sm'}
            icon="north_west"
            tooltip={parentTarget.parent?.name ? t('kb.rowActions.goToNamed', { name: parentTarget.parent.name }) : true}
            aria-label={t('kb.rowActions.goToParent')}
            onClick={(e) => {
              e.stopPropagation();
              onGoToParent!(parentTarget);
            }}
          />
        )}
        <ItemActionMenu
          triggerSize={isMobile ? 'md' : 'sm'}
          triggerLabel={t('kb.rowActions.moreFor', { name: item.name })}
          open={isMenuOpen}
          onOpenChange={setIsMenuOpen}
          actions={getKbItemMenuActions(item, t, {
            onOpen,
            onDetails:
              onPreview && isHubNode
                ? () => onPreview(item, { tab: 'file-details' })
                : undefined,
            onStartRename: () => setIsEditing(true),
            onDownload,
            onRename,
            onReindex,
            onReplace,
            onMove,
            onDelete,
            groupPermissions,
            extraActions: [...(extraActions ?? []), ...menuExtras.actions],
          })}
        />
        {menuExtras.node}
      </Flex>

      {/* Name: two lines are always reserved, so every card in the grid has the same height */}
      <Box style={{ minHeight: 'calc(2 * var(--line-height-2))' }}>
        {isEditing ? (
          <RenameField
            name={item.name}
            keepExtension={isFile}
            onSave={(name) => onRename!(item, name)}
            onClose={() => setIsEditing(false)}
          />
        ) : (
          <Text
            as="p"
            size="2"
            weight="medium"
            title={item.name}
            onClick={onRename && canEditItem && groupPermissions.canEdit && canHover ? (e: React.MouseEvent) => {
              e.stopPropagation();
              setIsEditing(true);
            } : undefined}
            style={{
              color: 'var(--text-primary)',
              display: '-webkit-box',
              WebkitLineClamp: 2,
              WebkitBoxOrient: 'vertical',
              overflow: 'hidden',
              wordBreak: 'break-word',
              lineHeight: 'var(--line-height-2)',
              cursor: onRename && canEditItem && groupPermissions.canEdit && canHover ? 'text' : 'default',
            }}
          >
            {item.name}
          </Text>
        )}
      </Box>

      {/* Indexing status in words (an icon alone did not say what it meant); folders show Empty instead */}
      <Flex align="center" gap="1" style={{ minHeight: 20, minWidth: 0 }}>
        {isFolder ? (
          !item.hasChildren && <EmptyBadge />
        ) : hideStatus ? (
          <Text size="1" style={{ color: 'var(--text-secondary)' }}>—</Text>
        ) : statusIcon ? (
          <Tooltip content={statusLabel} side="top" delayDuration={200}>
            <Flex align="center" gap="1" style={{ minWidth: 0 }}>
              <Box style={{ display: 'inline-flex', flexShrink: 0 }}>{statusIcon}</Box>
              <Text size="1" truncate style={{ color: 'var(--text-secondary)' }}>
                {statusShort}
              </Text>
            </Flex>
          </Tooltip>
        ) : null}
      </Flex>

      <Text size="1" truncate title={meta} style={{ color: 'var(--text-secondary)', minHeight: 16 }}>
        {meta}
      </Text>
    </Card>
  );
}

interface KbGridViewProps {
  items: TableItem[];
  selectedItems: Set<string>;
  /** With `onSelectAll`, a "Select all" checkbox sits above the cards, as the list has in its header. */
  allSelected?: boolean;
  onSelectAll?: () => void;
  showCheckbox?: boolean;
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
  onSelectItem: (id: string) => void;
  onItemClick: (item: TableItem) => void;
  onCursorChange?: (cursor: string | null, direction?: 'next' | 'prev') => void;
  onLimitChange?: (limit: number) => void;
  onPreview?: (item: TableItem, opts?: KbPreviewOptions) => void;
  /** Set while the cards are search or filter results: each card then offers its parent. */
  onGoToParent?: (item: KnowledgeHubNode) => void;
  onRename?: (item: TableItem, newName: string) => Promise<void>;
  onReindex?: (item: TableItem, statusFilters?: string[]) => void;
  onReplace?: (item: TableItem) => void;
  onMove?: (item: TableItem) => void;
  onDelete?: (item: TableItem) => void;
  onDownload?: (item: TableItem) => void;
  /** False when no collection is open (a search at the Collections root): see `needsCollectionContext`. */
  hasCollectionContext?: boolean;
  /** A build's extras: its ⋯ menu entries per card, and its host (a panel those entries open). */
  extraColumns?: KbListExtraColumns | null;
}

export function KbGridView({
  items,
  selectedItems,
  allSelected = false,
  onSelectAll,
  showCheckbox = true,
  pagination,
  onSelectItem,
  onItemClick,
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
  hasCollectionContext = true,
  extraColumns = null,
}: KbGridViewProps) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  // The cards follow one another in once; the next page, a sort or a poll changes them in place.
  const [firstItems] = useState(items);
  const allows = (item: TableItem, action: 'rename' | 'move' | 'delete') =>
    hasCollectionContext || !needsCollectionContext(item, action);
  return (
    <Flex direction="column" style={{ flex: 1, minHeight: 0 }}>
      {/* Grid content area */}
      <Box style={{ position: 'relative', flex: 1, minHeight: 0, display: 'flex', flexDirection: 'column' }}>
      <Box
        className="no-scrollbar"
        style={{
          flex: 1,
          overflowY: 'auto',
          padding: 'var(--space-4)',
        }}
      >
        {showCheckbox && onSelectAll && (
          <Text as="label" size="1" style={{ display: 'inline-flex', alignItems: 'center', gap: 'var(--space-2)', marginBottom: 'var(--space-3)', color: 'var(--text-secondary)', cursor: 'pointer' }}>
            <Checkbox
              size="1"
              // "Some" when part of the page is selected; clicking it then selects the whole page
              checked={allSelected ? true : items.some((item) => selectedItems.has(item.id)) ? 'indeterminate' : false}
              onCheckedChange={onSelectAll}
              style={{ cursor: 'pointer' }}
            />
            {t('table.selectAll')}
          </Text>
        )}
        {/* As many columns as fit; narrower on phones so two cards share a row */}
        <Box
          className={items === firstItems ? 'stagger' : undefined}
          style={{
            display: 'grid',
            gridTemplateColumns: `repeat(auto-fill, minmax(${isMobile ? 150 : 200}px, 1fr))`,
            gap: 'var(--space-3)',
          }}
        >
          {items.map((item) => (
            <GridCard
              key={item.id}
              item={item}
              isSelected={selectedItems.has(item.id)}
              showCheckbox={showCheckbox}
              selectionActive={selectedItems.size > 0}
              isMobile={isMobile}
              onSelect={() => onSelectItem(item.id)}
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
              extraActions={extraColumns?.menuActions?.(item)}
            />
          ))}
        </Box>
        <Box style={{ height: 96 }} />
      </Box>
      {/* Cards dissolve under the floating composer dock instead of meeting it at a hard edge. */}
      <ProgressiveBlur height={104} />
      </Box>

      {/* Pagination */}
      {pagination && (
        <KbPaginationFooter pagination={pagination} onCursorChange={onCursorChange} onLimitChange={onLimitChange} />
      )}
    </Flex>
  );
}
