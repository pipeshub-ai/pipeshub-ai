'use client';

import React, { useState, useMemo } from 'react';
import { Flex, Box, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { FolderIcon } from '@/app/components/ui';
import { EmptyState } from '@/app/components/ui/empty-state';
import { Fold } from '@/app/components/ui/fold';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { pressable } from '@/app/components/ui/pressable';
import { SearchField } from '@/app/components/ui/search-field';
import { WorkspaceRightPanel } from '@/app/(main)/workspace/components/workspace-right-panel';
import { renderTreeLines } from '@/app/(main)/knowledge-base/sidebar/section-element';
import { TreeChevron } from '@/app/(main)/knowledge-base/sidebar/section-element/tree-chevron';
import { TREE_INDENT_PER_LEVEL, TREE_BASE_PADDING } from '@/app/components/sidebar';
import type { FolderTreeNode } from '../../types';

/** Collect all descendant IDs from a tree node */
function collectDescendantIds(node: FolderTreeNode): Set<string> {
  const ids = new Set<string>();
  for (const child of node.children) {
    ids.add(child.id);
    collectDescendantIds(child).forEach((id) => ids.add(id));
  }
  return ids;
}

interface FolderRowProps {
  name: string;
  icon: React.ReactNode;
  depth: number;
  isSelected: boolean;
  /** Where the item is now: said on the row, which cannot be picked. */
  isCurrent: boolean;
  isDisabled?: boolean;
  isExpanded: boolean;
  isLoading?: boolean;
  onSelect: () => void;
  onToggle?: () => void;
}

function FolderRow({ name, icon, depth, isSelected, isCurrent, isDisabled, isExpanded, isLoading, onSelect, onToggle }: FolderRowProps) {
  const { t } = useTranslation();
  const canPick = !isCurrent && !isDisabled;
  const color = isCurrent ? 'var(--accent-11)' : 'var(--text-primary)';

  return (
    // position: relative for renderTreeLines' absolute lines; startDepth 1 skips the root's own line.
    <Box style={{ position: 'relative', height: 'var(--control-md)' }}>
      {renderTreeLines(depth, 1)}
      <Flex
        align="center"
        gap="2"
        className={canPick ? 'sidebar-row-hoverable' : undefined}
        onClick={canPick ? onSelect : undefined}
        style={{
          height: '100%',
          paddingLeft: TREE_BASE_PADDING + depth * TREE_INDENT_PER_LEVEL,
          paddingRight: 'var(--space-3)',
          cursor: canPick ? 'pointer' : 'default',
          borderRadius: 'var(--radius-2)',
          backgroundColor: isSelected ? 'var(--fill-muted)' : undefined,
          opacity: isDisabled ? 0.5 : undefined,
        }}
      >
        <TreeChevron name={name} open={isExpanded} loading={isLoading} onToggle={onToggle} color={isCurrent ? color : undefined} />
        {icon}
        <Text
          size="2"
          truncate
          title={name}
          // The row takes the click; the name is what the keyboard reaches.
          {...(canPick && { ...pressable(onSelect), 'aria-pressed': isSelected })}
          style={{ flex: '0 1 auto', color, fontWeight: isCurrent ? 500 : 400 }}
        >
          {name}
        </Text>
        {isCurrent && (
          <Text size="1" style={{ marginLeft: 'auto', flexShrink: 0, color: 'var(--accent-11)' }}>
            {t('common.current')}
          </Text>
        )}
      </Flex>
    </Box>
  );
}

interface FolderTreeItemProps {
  node: FolderTreeNode;
  depth: number;
  selectedFolderId: string | null;
  currentFolderId: string | null;
  disabledIds: Set<string>;
  onSelect: (id: string) => void;
  onToggle: (id: string) => void;
  expandedFolders: Record<string, boolean>;
  onExpand?: (nodeId: string) => Promise<void>;
  loadingNodeIds?: Set<string>;
}

function FolderTreeItem({ node, depth, ...tree }: FolderTreeItemProps) {
  const { selectedFolderId, currentFolderId, disabledIds, onSelect, onToggle, expandedFolders, onExpand, loadingNodeIds } = tree;
  const isExpanded = !!expandedFolders[node.id];
  const hasChildren = node.children.length > 0 || !!node.hasChildren;
  const isDisabled = disabledIds.has(node.id);

  const handleToggle = () => {
    // If children not yet loaded, trigger lazy load first, then toggle
    if (node.children.length === 0 && onExpand) {
      onExpand(node.id).then(() => {
        onToggle(node.id);
      });
    } else {
      // Children already loaded, just toggle
      onToggle(node.id);
    }
  };

  return (
    <>
      <FolderRow
        name={node.name}
        icon={<FolderIcon variant="default" size={16} color={isDisabled ? 'var(--slate-8)' : 'var(--emerald-11)'} />}
        depth={depth}
        isSelected={selectedFolderId === node.id}
        isCurrent={currentFolderId === node.id}
        isDisabled={isDisabled}
        isExpanded={isExpanded}
        isLoading={loadingNodeIds?.has(node.id)}
        onSelect={() => onSelect(node.id)}
        onToggle={hasChildren ? handleToggle : undefined}
      />
      <Fold open={isExpanded}>
        {node.children.map((child) => (
          <FolderTreeItem key={child.id} node={child} depth={depth + 1} {...tree} />
        ))}
      </Fold>
    </>
  );
}

export interface MoveFolderSidebarProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The folder the item currently resides in (marked as "Current", not selectable) */
  currentFolderId: string | null;
  /** The collection tree — collection as root node with folder children */
  collectionTree: FolderTreeNode | null;
  /** ID of the item being moved — used to disable it and its descendants as destinations */
  itemToMoveId?: string;
  onMove: (newParentId: string) => void;
  isMoving?: boolean;
  /** Callback to lazily load folder children when expanded */
  onExpand?: (nodeId: string) => Promise<void>;
  /** Set of node IDs currently loading their children */
  loadingNodeIds?: Set<string>;
}

export function MoveFolderSidebar({
  open,
  onOpenChange,
  currentFolderId,
  collectionTree,
  itemToMoveId,
  onMove,
  isMoving = false,
  onExpand,
  loadingNodeIds,
}: MoveFolderSidebarProps) {
  const { t } = useTranslation();
  const [searchQuery, setSearchQuery] = useState('');
  const [selectedFolderId, setSelectedFolderId] = useState<string | null>(null);
  // Auto-expand root collection node by default so children are visible on open
  const [expandedFolders, setExpandedFolders] = useState<Record<string, boolean>>({ __collection_root__: true });

  // Collect IDs that should be disabled (the item being moved + its descendants)
  const disabledIds = useMemo(() => {
    if (!itemToMoveId || !collectionTree) return new Set<string>();

    const findNode = (node: FolderTreeNode): FolderTreeNode | null => {
      if (node.id === itemToMoveId) return node;
      for (const child of node.children) {
        const found = findNode(child);
        if (found) return found;
      }
      return null;
    };

    const itemNode = findNode(collectionTree);
    if (!itemNode) return new Set<string>();

    const ids = collectDescendantIds(itemNode);
    ids.add(itemToMoveId);
    return ids;
  }, [itemToMoveId, collectionTree]);

  // Toggle folder expansion
  const handleToggle = (folderId: string) => {
    setExpandedFolders((prev) => {
      const next = { ...prev };
      if (next[folderId]) {
        delete next[folderId];
      } else {
        next[folderId] = true;
      }
      return next;
    });
  };

  // Handle folder selection
  const handleSelect = (folderId: string) => {
    if (folderId !== currentFolderId && !disabledIds.has(folderId)) {
      setSelectedFolderId(folderId);
    }
  };

  // Handle collection root selection (move to root)
  const handleSelectRoot = () => {
    if (!collectionTree) return;
    // Selecting collection root — only allowed if currentFolderId is not null
    // (i.e., the item is not already at root)
    setSelectedFolderId('__collection_root__');
  };

  // Handle move action
  const handleMove = () => {
    if (selectedFolderId === '__collection_root__') {
      onMove('');
    } else if (selectedFolderId) {
      onMove(selectedFolderId);
    }
  };

  // Filter folders by search query
  const filterFolders = (folders: FolderTreeNode[], query: string): FolderTreeNode[] => {
    if (!query.trim()) return folders;

    const lowerQuery = query.toLowerCase();

    const filterNode = (node: FolderTreeNode): FolderTreeNode | null => {
      const matchesName = node.name.toLowerCase().includes(lowerQuery);
      const filteredChildren = node.children
        .map(filterNode)
        .filter((child): child is FolderTreeNode => child !== null);

      if (matchesName || filteredChildren.length > 0) {
        return {
          ...node,
          children: filteredChildren,
        };
      }
      return null;
    };

    return folders
      .map(filterNode)
      .filter((node): node is FolderTreeNode => node !== null);
  };

  const filteredChildren = useMemo(
    () => (collectionTree ? filterFolders(collectionTree.children, searchQuery) : []),
    [collectionTree, searchQuery]
  );

  // Check if collection root name matches search
  const rootMatchesSearch = useMemo(() => {
    if (!searchQuery.trim() || !collectionTree) return true;
    return collectionTree.name.toLowerCase().includes(searchQuery.toLowerCase());
  }, [collectionTree, searchQuery]);

  const showRoot = rootMatchesSearch || filteredChildren.length > 0;
  const isRootSelected = selectedFolderId === '__collection_root__';
  // At the top of a collection the page's current folder is the collection itself
  const isRootCurrent = currentFolderId === null || currentFolderId === collectionTree?.id;
  const isRootExpanded = !!expandedFolders['__collection_root__'];

  // Reset state when dialog closes
  const handleOpenChange = (isOpen: boolean) => {
    if (!isOpen) {
      setSearchQuery('');
      setSelectedFolderId(null);
      setExpandedFolders({ __collection_root__: true });
    }
    onOpenChange(isOpen);
  };

  return (
    <WorkspaceRightPanel
      open={open}
      onOpenChange={handleOpenChange}
      title={t('dialog.moveFolderLocation')}
      icon="drive_file_move"
      secondaryLabel={t('action.cancel')}
      primaryLabel={isMoving ? t('moveFolder.moving') : t('action.move')}
      primaryDisabled={!selectedFolderId}
      primaryLoading={isMoving}
      onPrimaryClick={handleMove}
    >
      <Flex direction="column" gap="3">
        <SearchField value={searchQuery} onChange={setSearchQuery} placeholder={t('form.search')} />
        {collectionTree && showRoot ? (
          <div>
            <FolderRow
              name={collectionTree.name}
              icon={
                <MaterialIcon
                  name="folder_special"
                  size={16}
                  color={isRootCurrent ? 'var(--accent-11)' : 'var(--emerald-11)'}
                />
              }
              depth={0}
              isSelected={isRootSelected}
              isCurrent={isRootCurrent}
              isExpanded={isRootExpanded}
              onSelect={handleSelectRoot}
              onToggle={filteredChildren.length > 0 ? () => handleToggle('__collection_root__') : undefined}
            />
            <Fold open={isRootExpanded}>
              {filteredChildren.map((folder) => (
                <FolderTreeItem
                  key={folder.id}
                  node={folder}
                  depth={1}
                  selectedFolderId={selectedFolderId}
                  currentFolderId={currentFolderId}
                  disabledIds={disabledIds}
                  onSelect={handleSelect}
                  onToggle={handleToggle}
                  expandedFolders={expandedFolders}
                  onExpand={onExpand}
                  loadingNodeIds={loadingNodeIds}
                />
              ))}
            </Fold>
          </div>
        ) : (
          <EmptyState title={searchQuery ? t('moveFolder.noFolders') : t('sidebar.noCollectionSelected')} />
        )}
      </Flex>
    </WorkspaceRightPanel>
  );
}
