'use client';

import React, { useEffect, useRef, useState } from 'react';
import { Flex, Box, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { SECTION_PADDING_BOTTOM, SECTION_HEADER_PADDING } from '@/app/components/sidebar';
import { FolderTreeItem } from './section-element';
import { useTranslation } from 'react-i18next';
import type {
  FolderTreeNode,
  NodeType,
  EnhancedFolderTreeNode,
  SidebarReindexHandler,
} from '../types';
import { KB_SECTION_HEADER_MARGIN_BOTTOM } from '@/app/components/sidebar/constants';
import { SidebarListShimmerRows } from './sidebar-list-shimmer';
import { SidebarLoadMoreButton } from './sidebar-load-more-button';
import { SidebarLoadError } from './sidebar-load-error';
import { useFittedTreeIndent } from './use-fitted-tree-indent';

/**
 * The collections list comes in pages ordered by last update, mixing shared and own collections. When a section is
 * still empty and more pages exist, the sidebar loads them by itself, up to this many pages, instead of saying the
 * section is empty while its collections sit on a later page.
 */
const EMPTY_SECTION_AUTO_LOAD_PAGES = 10;

// ========================================
// Types
// ========================================

interface CollectionsModeProps {
  sharedTree: (FolderTreeNode | EnhancedFolderTreeNode)[];
  privateTree: (FolderTreeNode | EnhancedFolderTreeNode)[];
  currentFolderId: string | null;
  selectedKbId?: string | null;
  onSelectKb?: (id: string) => void;
  onAddPrivate?: () => void;
  expandedFolders: Record<string, boolean>;
  onToggle: (id: string) => void;
  loadingNodeIds: Set<string>;
  isLoading?: boolean;
  onNodeExpand?: (nodeId: string, nodeType: NodeType) => Promise<void>;
  onNodeSelect?: (nodeType: string, nodeId: string) => void;
  onReindex?: SidebarReindexHandler;
  onRename?: (nodeId: string, newName: string) => Promise<void>;
  onDelete?: (nodeId: string) => void;
  /** KB hub root: more direct children exist (same pagination as All Records app sections). */
  collectionsRootLoadMoreHasNext?: boolean;
  onCollectionsRootLoadMore?: () => void;
  collectionsRootLoadMoreLoading?: boolean;
  /** The list could not be read: said with a way to retry, never as empty sections. */
  loadFailed?: boolean;
  onRetryLoad?: () => void;
}

// ========================================
// Add Button Component with Hover State
// ========================================

interface AddButtonProps {
  onClick: () => void;
}

function AddButton({ onClick }: AddButtonProps) {
  const [isHovered, setIsHovered] = useState(false);

  return (
    <Box
      data-tour="kb-add"
      onClick={onClick}
      onMouseEnter={() => setIsHovered(true)}
      onMouseLeave={() => setIsHovered(false)}
      style={{
        cursor: 'pointer',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        width: '20px',
        height: '20px',
        borderRadius: 'var(--radius-2)',
        backgroundColor: isHovered ? 'var(--slate-a3)' : 'transparent',
        transition: 'background-color 0.15s ease',
      }}
    >
      <MaterialIcon
        name="add"
        size={16}
        color={isHovered ? 'var(--slate-12)' : 'var(--slate-11)'}
      />
    </Box>
  );
}

// ========================================
// Internal: reusable collection tree section
// ========================================

interface CollectionTreeSectionProps {
  title: string;
  nodes: (FolderTreeNode | EnhancedFolderTreeNode)[];
  /** Null while more pages may still hold this section's collections: no empty-state text then. */
  emptyMessage: string | null;
  sectionType: 'shared' | 'private';
  actionButton?: React.ReactNode;
  // tree props
  currentFolderId: string | null;
  selectedKbId?: string | null;
  onSelectKb?: (id: string) => void;
  expandedFolders: Record<string, boolean>;
  onToggle: (id: string) => void;
  loadingNodeIds: Set<string>;
  onNodeExpand?: (nodeId: string, nodeType: NodeType) => Promise<void>;
  onNodeSelect?: (nodeType: string, nodeId: string) => void;
  onReindex?: SidebarReindexHandler;
  onRename?: (nodeId: string, newName: string) => Promise<void>;
  onDelete?: (nodeId: string) => void;
}

/**
 * A single collection tree section (Shared or Private).
 * Consolidates the duplicated header + tree + empty-state pattern.
 */
function CollectionTreeSection({
  title,
  nodes,
  emptyMessage,
  sectionType,
  actionButton,
  currentFolderId,
  selectedKbId,
  onSelectKb,
  expandedFolders,
  onToggle,
  loadingNodeIds,
  onNodeExpand,
  onNodeSelect,
  onReindex,
  onRename,
  onDelete,
}: CollectionTreeSectionProps) {
  const { ref: treeRef, style: treeIndentStyle } = useFittedTreeIndent(nodes, expandedFolders);

  return (
    <Box style={{ marginBottom: `${SECTION_PADDING_BOTTOM}px` }}>
      {/* Section header */}
      <Flex align="center" justify="between" style={{ padding: SECTION_HEADER_PADDING, marginBottom: KB_SECTION_HEADER_MARGIN_BOTTOM }}>
        <Text
          size="1"
          style={{
            color: 'var(--slate-11)',
            letterSpacing: '0.04px',
          }}
        >
          {title}
        </Text>
        {actionButton}
      </Flex>

      {/* Tree items or empty state */}
      {nodes.length > 0 ? (
        <Box ref={treeRef} className="no-scrollbar" style={{ overflow: 'hidden', ...treeIndentStyle }}>
          <Flex data-tour={sectionType === 'private' ? 'kb-private' : undefined} direction="column" gap="0">
            {nodes.map((node) => (
              <FolderTreeItem
                key={node.id}
                node={node}
                isSelected={currentFolderId === node.id || selectedKbId === node.id}
                currentFolderId={currentFolderId}
                onSelect={(id) => onSelectKb?.(id)}
                onToggle={onToggle}
                expandedFolders={expandedFolders}
                loadingNodeIds={loadingNodeIds}
                onNodeExpand={onNodeExpand}
                onNodeSelect={onNodeSelect}
                sectionType={sectionType}
                onReindex={onReindex}
                onRename={onRename}
                onDelete={onDelete}
              />
            ))}
          </Flex>
        </Box>
      ) : emptyMessage === null ? null : (
        <Text
          size="1"
          weight="medium"
          style={{
            color: 'var(--slate-11)',
            display: 'block',
            padding: '0 var(--space-2)',
            lineHeight: '16px',
          }}
        >
          {emptyMessage}
        </Text>
      )}
    </Box>
  );
}

// ========================================
// Collections Mode
// ========================================

/**
 * Collections mode sidebar content — renders back header,
 * then Shared and Private collection tree sections.
 */
export function CollectionsMode({
  sharedTree,
  privateTree,
  currentFolderId,
  selectedKbId,
  onSelectKb,
  onAddPrivate,
  expandedFolders,
  onToggle,
  loadingNodeIds,
  isLoading = false,
  onNodeExpand,
  onNodeSelect,
  onReindex,
  onRename,
  onDelete,
  collectionsRootLoadMoreHasNext = false,
  onCollectionsRootLoadMore,
  collectionsRootLoadMoreLoading = false,
  loadFailed = false,
  onRetryLoad,
}: CollectionsModeProps) {
  const { t } = useTranslation();

  const filteredSharedTree = sharedTree;
  const filteredPrivateTree = privateTree;

  const autoLoadedPages = useRef(0);
  const aSectionIsEmpty = filteredSharedTree.length === 0 || filteredPrivateTree.length === 0;
  useEffect(() => {
    if (!collectionsRootLoadMoreHasNext) {
      autoLoadedPages.current = 0;
      return;
    }
    if (isLoading || collectionsRootLoadMoreLoading || !onCollectionsRootLoadMore) return;
    if (!aSectionIsEmpty || autoLoadedPages.current >= EMPTY_SECTION_AUTO_LOAD_PAGES) return;
    autoLoadedPages.current += 1;
    onCollectionsRootLoadMore();
  }, [isLoading, collectionsRootLoadMoreLoading, collectionsRootLoadMoreHasNext, onCollectionsRootLoadMore, aSectionIsEmpty]);
  // A later page, or a list that could not be read, may still hold an empty section's collections.
  const emptyMessageFor = (message: string) => (collectionsRootLoadMoreHasNext || loadFailed ? null : message);

  // Show a full-sidebar spinner only on the initial fetch (before any tree
  // data exists). Once trees are populated, subsequent loads (e.g. auto-expand)
  // should not blank out the sidebar.
  const hasAnyData = filteredSharedTree.length > 0 || filteredPrivateTree.length > 0;
  if (isLoading && !hasAnyData && !loadFailed) {
    return <SidebarListShimmerRows count={6} />;
  }

  // Shared tree props passed to both sections
  const treeProps = {
    currentFolderId,
    selectedKbId,
    onSelectKb,
    expandedFolders,
    onToggle,
    loadingNodeIds,
    onNodeExpand,
    onNodeSelect,
    onReindex,
    onRename,
    onDelete,
  };

  return (
    <>
      {/* It stays while the list is read again, so keyboard focus stays on its button if that fails too. */}
      {loadFailed && onRetryLoad ? <SidebarLoadError onRetry={() => !isLoading && onRetryLoad()} /> : null}
      {loadFailed && isLoading && !hasAnyData ? <SidebarListShimmerRows count={6} /> : null}

      {/* Shared section */}
      <CollectionTreeSection
        title={t('nav.shared')}
        nodes={filteredSharedTree}
        emptyMessage={emptyMessageFor(t('sidebar.sharedWithYou'))}
        sectionType="shared"
        {...treeProps}
      />

      {/* Private section */}
      <CollectionTreeSection
        title={t('nav.private')}
        nodes={filteredPrivateTree}
        emptyMessage={emptyMessageFor(t('sidebar.noPrivateYet'))}
        sectionType="private"
        actionButton={onAddPrivate ? <AddButton onClick={onAddPrivate} /> : undefined}
        {...treeProps}
      />

      {collectionsRootLoadMoreHasNext && onCollectionsRootLoadMore ? (
        <SidebarLoadMoreButton
          onClick={onCollectionsRootLoadMore}
          disabled={collectionsRootLoadMoreLoading}
          loading={collectionsRootLoadMoreLoading}
          flexStyle={{
            marginBottom: `${SECTION_PADDING_BOTTOM}px`,
            paddingLeft: 'var(--space-2)',
            paddingTop: 'var(--space-1)',
          }}
        />
      ) : null}
    </>
  );
}
