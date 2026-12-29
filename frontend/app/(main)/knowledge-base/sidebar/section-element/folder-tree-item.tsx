'use client';

import React, { useState, useRef, useEffect } from 'react';
import { Box, Text, Tooltip, Flex } from '@radix-ui/themes';
import { pressable } from '@/app/components/ui/pressable';
import { Fold } from '@/app/components/ui/fold';
import { KbNodeNameIcon } from '../../utils/kb-node-name-icon';
import {
  ELEMENT_HEIGHT,
  treeIndentOffset,
} from '@/app/components/sidebar';
import { useTranslation } from 'react-i18next';
import { useCanHover } from '@/lib/hooks/use-can-hover';
import {
  getReindexMenuState,
  getReindexNodeFromHubItem,
  mapReindexOptionsToMenuActions,
} from '../../utils/reindex-label';
import { getTreeNodeDescendantsFlag } from '../../utils/tree-builder';
import {
  useCollectionGroupPermissions,
  isReindexPermissionLocked,
} from '../../hooks/use-collection-group-permissions';
import { renderTreeLines } from './tree-lines';
import { TreeChevron } from './tree-chevron';
import { RenameField } from '../../components/rename-field';
import { ItemActionMenu } from '../../components/item-action-menu';
import type { MenuAction } from '../../components/item-action-menu';
import { useKnowledgeBaseStore } from '../../store';
import { loadMoreNodeChildrenPage } from '../../utils/sidebar-paginated-fetch';
import { SidebarLoadMoreButton } from '../sidebar-load-more-button';
import type {
  FolderTreeNode,
  NodeType,
  EnhancedFolderTreeNode,
  SidebarReindexHandler,
} from '../../types';

// ========================================
// Types
// ========================================

export interface FolderTreeItemProps {
  node: FolderTreeNode;
  isSelected: boolean;
  currentFolderId?: string | null;
  onSelect: (id: string) => void;
  onToggle: (id: string) => void;
  expandedFolders: Record<string, boolean>;
  loadingNodeIds?: Set<string>;
  onNodeExpand?: (nodeId: string, nodeType: NodeType) => Promise<void>;
  onNodeSelect?: (nodeType: string, nodeId: string) => void;
  sectionType?: 'shared' | 'private';
  onReindex?: SidebarReindexHandler;
  onRename?: (nodeId: string, newName: string) => Promise<void>;
  onDelete?: (nodeId: string) => void;
  showRootLines?: boolean;
}

// ========================================
// Component
// ========================================

/**
 * Recursive folder tree item — handles expand/collapse, inline rename,
 * tree lines, context menu, and child rendering.
 */
export function FolderTreeItem({
  node,
  isSelected,
  currentFolderId,
  onSelect,
  onToggle,
  expandedFolders,
  loadingNodeIds,
  onNodeExpand,
  onNodeSelect,
  sectionType,
  onReindex,
  onRename,
  onDelete,
  showRootLines = true,
}: FolderTreeItemProps) {
  const { t } = useTranslation();
  const groupPermissions = useCollectionGroupPermissions();
  const [isHovered, setIsHovered] = useState(false);
  const [isMenuOpen, setIsMenuOpen] = useState(false);
  const [isEditing, setIsEditing] = useState(false);
  const [isNameTruncated, setIsNameTruncated] = useState(false);
  const nameRef = useRef<HTMLSpanElement>(null);

  const isExpanded = !!expandedFolders[node.id];
  const enhancedNode = node as EnhancedFolderTreeNode;
  const { expandFolderExclusive } = useKnowledgeBaseStore();
  const nestedChildrenPageMeta = useKnowledgeBaseStore((s) => s.nodeChildrenPagination.get(node.id));
  const loadingNestedChildrenMore = useKnowledgeBaseStore((s) =>
    s.loadingNodeChildrenMoreIds.has(node.id)
  );
  const hasChildren = enhancedNode.hasChildren || node.children.length > 0;
  const hasDescendants = getTreeNodeDescendantsFlag(enhancedNode);
  const isLoading = loadingNodeIds?.has(node.id);

  const canHover = useCanHover();
  const showMeatballMenu = (isHovered || isMenuOpen || !canHover) && !isEditing;

  const canEdit = enhancedNode.permission?.canEdit ?? false;
  const canDelete = enhancedNode.permission?.canDelete ?? false;

  // Detect whether the name is actually overflowing so we only show a tooltip
  // when the text is truncated (avoids redundant tooltips for short names).
  useEffect(() => {
    const el = nameRef.current;
    if (!el) return;
    const check = () => setIsNameTruncated(el.scrollWidth > el.clientWidth + 1);
    check();
    const observer = new ResizeObserver(check);
    observer.observe(el);
    return () => observer.disconnect();
  }, [node.name, showMeatballMenu]);

  // ---- Rename handlers ----

  const handleRenameStart = () => {
    setIsEditing(true);
    setIsMenuOpen(false);
  };

  // ---- Toggle handler ----

  const handleToggle = async () => {
    const willExpand = !isExpanded;

    if (
      willExpand &&
      enhancedNode.hasChildren &&
      node.children.length === 0 &&
      onNodeExpand
    ) {
      await onNodeExpand(node.id, enhancedNode.nodeType);
    }

    if (willExpand) {
      // Exclusive expand: collapse siblings + their descendants
      expandFolderExclusive(node.id);
    } else {
      // Collapsing: just toggle off
      onToggle(node.id);
    }
  };

  // ---- Build meatball menu actions ----

  const hideLeafRecordReindex =
    enhancedNode.nodeType === 'record' && !hasDescendants;

  const {
    reindexNode,
    options: reindexMenuOptions,
    showMenu: showReindexMenu,
  } = getReindexMenuState(
    getReindexNodeFromHubItem({
      nodeType: enhancedNode.nodeType,
      hasChildren: hasDescendants,
      indexingStatus: enhancedNode.indexingStatus,
      connector: enhancedNode.connector,
      subType: enhancedNode.subType,
    }),
    !!onReindex && !!enhancedNode.nodeType && !hideLeafRecordReindex,
  );

  const menuActions: (MenuAction | false)[] = [
    ...(showReindexMenu
      ? mapReindexOptionsToMenuActions(reindexMenuOptions, t, (statusFilters) =>
          onReindex!(
            node.id,
            enhancedNode.nodeType,
            node.name,
            statusFilters,
            enhancedNode.indexingStatus,
            hasDescendants,
          ),
        ).map((action) => ({
          ...action,
          permissionLocked: isReindexPermissionLocked(reindexNode, groupPermissions),
        }))
      : []),
    canEdit && !!onRename && {
      icon: 'drive_file_rename_outline',
      label: t('menu.rename'),
      onClick: handleRenameStart,
      permissionLocked: !groupPermissions.canEdit,
    },
    // Collections can only be deleted by OWNER
    canDelete && !!onDelete && !(enhancedNode.nodeType === 'app' && enhancedNode.permission?.role !== 'OWNER') && {
      icon: 'delete',
      label: t('menu.delete'),
      onClick: () => onDelete!(node.id),
      color: 'red' as const,
      permissionLocked: !groupPermissions.canDelete,
    },
  ];
  const hasRenameAction = canEdit && !!onRename;
  const hasDeleteAction = canDelete && !!onDelete;
  const shouldShowActionMenu = hasRenameAction || hasDeleteAction || showReindexMenu;

  // A collection in the Collections tree pages its children like any folder;
  // All Records apps keep their cursor elsewhere, so this stays off for them.
  const showNestedChildrenLoadMore = isExpanded && nestedChildrenPageMeta?.hasNext === true;

  const nodeIcon = (
    <Flex align="center" style={{ flexShrink: 0 }}>
      <KbNodeNameIcon
        isKnowledgeHub
        nodeType={enhancedNode.nodeType}
        connector={enhancedNode.connector}
        subType={enhancedNode.subType}
        extension={enhancedNode.extension}
        mimeType={enhancedNode.mimeType}
        name={node.name}
        isSelected={isSelected}
        size={16}
      />
    </Flex>
  );

  return (
    <>
      <Box
        style={{
          position: 'relative',
          width: '100%',
          minWidth: 0,
          paddingLeft: 'var(--space-2)',
          height: `${ELEMENT_HEIGHT}px`,
          boxSizing: 'border-box',
          flexShrink: 0,
        }}
        onMouseEnter={() => setIsHovered(true)}
        onMouseLeave={() => setIsHovered(false)}
      >
        {renderTreeLines(node.depth, showRootLines ? 0 : 1)}
        <Flex
          align="center"
          gap="1"
          className="sidebar-row-hoverable"
          style={{
            width: '100%',
            minWidth: 0,
            height: ELEMENT_HEIGHT,
            paddingLeft: treeIndentOffset(node.depth),
            paddingRight: 'var(--space-1)',
            boxSizing: 'border-box',
            borderRadius: 'var(--radius-2)',
            backgroundColor: isSelected ? 'var(--fill-muted)' : undefined,
          }}
        >
        <TreeChevron name={node.name} open={isExpanded} loading={isLoading} onToggle={hasChildren ? () => void handleToggle() : undefined} />
        {isEditing ? (
          <>
            {nodeIcon}
            <RenameField name={node.name} onSave={(name) => onRename?.(node.id, name)} onClose={() => setIsEditing(false)} />
          </>
        ) : (
          <Flex
            align="center"
            gap="1"
            className="focus-ring-inset"
            {...pressable(() => {
              onSelect(node.id);
              if (onNodeSelect && enhancedNode.nodeType) {
                onNodeSelect(enhancedNode.nodeType, node.id);
              }
            })}
            aria-current={isSelected || undefined}
            style={{ flex: 1, minWidth: 0, height: '100%', borderRadius: 'var(--radius-1)', cursor: 'pointer' }}
          >
            {nodeIcon}
            <Tooltip
              content={node.name}
              delayDuration={200}
              open={isNameTruncated ? undefined : false}
            >
              <Text
                ref={nameRef}
                size="2"
                weight={isSelected ? 'medium' : 'regular'}
                truncate
                style={{ flex: 1, minWidth: 0, color: isSelected ? 'var(--text-primary)' : 'var(--text-secondary)' }}
              >
                {node.name}
              </Text>
            </Tooltip>
          </Flex>
        )}
        {showMeatballMenu && shouldShowActionMenu && (
          <ItemActionMenu
            actions={menuActions}
            open={isMenuOpen}
            onOpenChange={setIsMenuOpen}
            triggerLabel={t('kb.rowActions.moreFor', { name: node.name })}
          />
        )}
        </Flex>
      </Box>

      <Fold open={isExpanded}>
        {node.children.map((child) => (
          <FolderTreeItem
            key={child.id}
            node={child}
            isSelected={currentFolderId === child.id}
            currentFolderId={currentFolderId}
            onSelect={onSelect}
            onToggle={onToggle}
            expandedFolders={expandedFolders}
            loadingNodeIds={loadingNodeIds}
            onNodeExpand={onNodeExpand}
            onNodeSelect={onNodeSelect}
            sectionType={sectionType}
            onReindex={onReindex}
            onRename={onRename}
            onDelete={onDelete}
            showRootLines={showRootLines}
          />
        ))}
      </Fold>
      {showNestedChildrenLoadMore ? (
        <SidebarLoadMoreButton
          onClick={() => void loadMoreNodeChildrenPage(node.id)}
          disabled={loadingNestedChildrenMore}
          loading={loadingNestedChildrenMore}
          flexStyle={{
            paddingLeft: treeIndentOffset(node.depth + 1),
            paddingTop: 'var(--space-1)',
          }}
        />
      ) : null}
    </>
  );
}
