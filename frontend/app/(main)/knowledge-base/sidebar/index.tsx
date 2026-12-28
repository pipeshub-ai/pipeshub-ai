'use client';

import { GettingStartedCard } from '@/app/(main)/components/getting-started/getting-started-card';
import React, { useState, useMemo, useCallback } from 'react';
import { useRouter } from 'next/navigation';
import { Flex, Box, Text, TextField } from '@radix-ui/themes';
import { SidebarBase, SidebarBackHeader, SecondaryPanel } from '@/app/components/sidebar';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { SidebarHeaderActions } from '@/app/(main)/chat/sidebar/header';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';
import { useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import { useMobileSidebarStore } from '@/lib/store/mobile-sidebar-store';
import { buildConnectorsUrl } from '@/app/(main)/workspace/connectors/utils/build-connectors-url';
import { useKnowledgeBaseStore } from '../store';
import { loadMoreRootAppList, loadMoreAppChildPage } from '../utils/sidebar-paginated-fetch';
import { retryRootAppList } from '../utils/root-app-list';
import { fetchAppDirectChildren } from '../utils/fetch-app-direct-children';
import { useTranslation } from 'react-i18next';
import { CollectionsMode } from './collections-mode';
import { AllRecordsMode } from './all-records-mode';
import { SidebarLoadMoreButton } from './sidebar-load-more-button';
import { convertToTreeNode } from './section';
import { isKbCollectionsHubApp } from '../utils/all-records-transformer';
import { findNodeInCategorized } from '../utils/find-node';
import { FolderTreeItem, CollectionItem } from './section-element';
import { ConnectMoreApps } from './connect-more-apps';
import type {
  PageViewMode,
  KnowledgeBase,
  NodeType,
  EnhancedFolderTreeNode,
  Connector,
  MoreConnectorLink,
  ConnectorType,
  KnowledgeHubNode,
  SidebarReindexHandler,
} from '../types';

// ========================================
// Props
// ========================================

interface KBSidebarProps {
  pageViewMode: PageViewMode;
  onBack: () => void;

  // Collections mode props
  createdByYou?: KnowledgeBase[];
  sharedWithYou?: KnowledgeBase[];
  privateCollections?: KnowledgeBase[];
  selectedKbId?: string | null;
  onSelectKb?: (id: string) => void;
  onAddPrivate?: () => void;
  onNodeExpand?: (nodeId: string, nodeType: NodeType) => Promise<void>;
  onNodeSelect?: (nodeType: string, nodeId: string) => void;
  isLoadingNodes?: boolean;
  loadingNodeIds?: Set<string>;
  sharedTree?: EnhancedFolderTreeNode[];
  privateTree?: EnhancedFolderTreeNode[];

  // All Records mode props
  appNodes?: KnowledgeHubNode[];
  appChildrenCache?: Map<string, KnowledgeHubNode[]>;
  /** Nested trees for non-KB apps in All Records (same role as categorizedNodes for KB) */
  connectorAppTrees?: Map<string, EnhancedFolderTreeNode[]>;
  loadingAppIds?: Set<string>;
  connectors?: Connector[];
  moreConnectors?: MoreConnectorLink[];
  navigationStack?: Array<{ nodeType: string; nodeId: string; nodeName: string }>;
  onNavigate?: (node: { nodeType: string; nodeId: string; nodeName: string }) => void;
  onNavigateBack?: () => void;

  // Sidebar item action handlers
  onSidebarReindex?: SidebarReindexHandler;
  onSidebarRename?: (nodeId: string, newName: string) => Promise<void>;
  onSidebarDelete?: (nodeId: string) => void;

  // All Records navigation handlers
  onAllRecordsSelectAll?: () => void;
  onAllRecordsSelectCollection?: (collectionId: string) => void;
  onAllRecordsSelectApp?: (appId: string) => void;
  onAllRecordsSelectConnectorItem?: (nodeType: string, nodeId: string) => void;
}

// ========================================
// Main Sidebar Component
// ========================================

export default function KnowledgeBaseSidebar(props?: KBSidebarProps) {
  if (!props) {
    return <KBSidebarFromStore />;
  }
  return <KBSidebarContent {...props} />;
}

/**
 * Store-driven sidebar — reads state from Zustand store.
 * Used when rendered via @sidebar parallel route slot.
 */
function KBSidebarFromStore() {
  const { t } = useTranslation();
  const router = useRouter();
  const store = useKnowledgeBaseStore();
  const pageViewMode = store.currentViewMode || 'collections';
  const isMobile = useIsBelowDesktop();
  const isMobileOpen = useMobileSidebarStore((s) => s.isOpen);
  const closeMobileSidebar = useMobileSidebarStore((s) => s.close);

  const handleBack = () => {
    router.push('/chat');
  };

  const title = pageViewMode === 'collections' ? t('nav.collections') : t('nav.allRecords');

  return (
    <SidebarBase
      header={<SidebarBackHeader title={title} onBack={handleBack} actions={<SidebarHeaderActions />} />}
      isMobile={isMobile}
      mobileOpen={isMobileOpen}
      onMobileClose={closeMobileSidebar}
    >
      <ListSkeleton variant="sidebar-row" count={6} statusLabel={t('action.loading')} glyphSize={16} />
    </SidebarBase>
  );
}

/**
 * Props-driven sidebar — receives all data from the page.
 * Delegates to CollectionsMode or AllRecordsMode.
 * Uses SidebarBase's secondaryPanel prop for "More Collections" panel.
 */
function KBSidebarContent({
  pageViewMode,
  onBack,
  createdByYou: _createdByYou = [],
  sharedWithYou = [],
  privateCollections = [],
  selectedKbId,
  onSelectKb,
  onAddPrivate,
  onNodeExpand,
  onNodeSelect,
  isLoadingNodes = false,
  loadingNodeIds = new Set(),
  sharedTree: sharedTreeProp,
  privateTree: privateTreeProp,
  appNodes = [],
  appChildrenCache = new Map(),
  connectorAppTrees = new Map(),
  loadingAppIds = new Set(),
  connectors = [],
  navigationStack: _navigationStack = [],
  onNavigate: _onNavigate,
  onNavigateBack: _onNavigateBack,
  moreConnectors = [],
  onSidebarReindex,
  onSidebarRename,
  onSidebarDelete,
  onAllRecordsSelectAll,
  onAllRecordsSelectCollection,
  onAllRecordsSelectApp,
  onAllRecordsSelectConnectorItem,
}: KBSidebarProps) {
  const router = useRouter();
  const { t } = useTranslation();
  const isAdmin = useUserStore(selectIsAdmin);
  const isMobile = useIsBelowDesktop();
  const isMobileOpen = useMobileSidebarStore((s) => s.isOpen);
  const closeMobileSidebar = useMobileSidebarStore((s) => s.close);
  const {
    currentFolderId,
    expandedFolders,
    toggleFolderExpanded,
    allRecordsSidebarSelection,
    expandedSections,
    setAllRecordsSidebarSelection,
    toggleSection,
    appRootListPagination,
    appRootListFailed,
    appChildrenPagination,
    loadingRootAppListMore,
  } = useKnowledgeBaseStore();

  const handleLoadMoreRootApps = useCallback(() => {
    void loadMoreRootAppList();
  }, []);

  const handleLoadMoreAppChildPage = useCallback((appId: string) => {
    void loadMoreAppChildPage(appId);
  }, []);

  const collectionsRootLoadMoreHasNext = appRootListPagination?.hasNext === true;
  const handleCollectionsRootLoadMore = useCallback(() => {
    void loadMoreRootAppList();
  }, []);

  // Local state for secondary panel (replaces store-based MoreCollections)
  const [isSecondaryPanelOpen, setIsSecondaryPanelOpen] = useState(false);
  const [secondaryPanelSectionType, setSecondaryPanelSectionType] = useState<'shared' | 'private' | null>(null);
  const [secondaryPanelSearchQuery, setSecondaryPanelSearchQuery] = useState('');

  // State for "More Folders" panel in All Records mode (connector overflow)
  const [moreFoldersApp, setMoreFoldersApp] = useState<{
    appId: string;
    appName: string;
    connector: string;
  } | null>(null);

  const isCollectionsMode = pageViewMode === 'collections';
  const headerTitle = isCollectionsMode ? t('nav.collections') : t('nav.allRecords');

  // Build folder tree from knowledge bases (fallback when tree prop is not provided)
  const buildTreeFromKbs = (kbs: KnowledgeBase[]): EnhancedFolderTreeNode[] => {
    return kbs.map((kb) => ({
      id: kb.id,
      name: kb.name,
      children: [],
      isExpanded: false,
      depth: 0,
      parentId: null,
      nodeType: 'kb' as NodeType,
      hasChildren: false,
    }));
  };

  const sharedTree: EnhancedFolderTreeNode[] = sharedTreeProp || buildTreeFromKbs(sharedWithYou ?? []);
  const privateTree: EnhancedFolderTreeNode[] = privateTreeProp || buildTreeFromKbs(privateCollections ?? []);

  // All Records mode helpers
  const isAllSelected = allRecordsSidebarSelection.type === 'all';
  const isCollectionSelected = (id: string) =>
    allRecordsSidebarSelection.type === 'collection' && allRecordsSidebarSelection.id === id;
  const isConnectorItemSelected = (connectorType: string, itemId: string) =>
    allRecordsSidebarSelection.type === 'connector' &&
    allRecordsSidebarSelection.connectorType === connectorType &&
    allRecordsSidebarSelection.itemId === itemId;

  // Precompute flat collection list for the All Records secondary panel once,
  // rather than recreating it on every render inside buildSecondaryPanel.
  const allSecondaryPanelCollections = useMemo(
    () =>
      appNodes
        .flatMap((app) => appChildrenCache?.get(app.id) ?? [])
        .map((n) => ({ id: n.id, name: n.name })),
    [appNodes, appChildrenCache]
  );

  const handleSelectAll = () => {
    setAllRecordsSidebarSelection({ type: 'all' });
    onAllRecordsSelectAll?.();
  };

  const handleSelectCollection = (collection: { id: string; name: string }) => {
    setAllRecordsSidebarSelection({
      type: 'collection',
      id: collection.id,
      name: collection.name,
    });
    onAllRecordsSelectCollection?.(collection.id);
  };

  const handleSelectConnectorItem = (connectorType: string, item: { id: string; name: string }) => {
    setAllRecordsSidebarSelection({
      type: 'connector',
      connectorType: connectorType as ConnectorType,
      itemId: item.id,
      itemName: item.name,
    });
    onAllRecordsSelectConnectorItem?.('folder', item.id);
  };

  const handleExpandApp = useCallback((appId: string) => {
    // Errors are logged inside fetchAppDirectChildren; avoid unhandled rejection on chevron expand.
    void fetchAppDirectChildren(appId).catch(() => {});
  }, []);

  // Handler for opening "More Folders" panel from connector sections
  const handleOpenMoreFolders = useCallback(
    async (appId: string, appName: string, connector: string) => {
      if (!appChildrenCache.has(appId)) {
        try {
          await fetchAppDirectChildren(appId);
        } catch {
          return;
        }
      }
      setMoreFoldersApp({ appId, appName, connector });
      setIsSecondaryPanelOpen(true);
      setSecondaryPanelSectionType(null);
    },
    [appChildrenCache]
  );

  // Secondary panel dismiss handler
  const handleDismissSecondaryPanel = () => {
    setIsSecondaryPanelOpen(false);
    setSecondaryPanelSearchQuery('');
    setSecondaryPanelSectionType(null);
    setMoreFoldersApp(null);
  };

  // Build secondary panel content (More Collections or More Folders)
  const buildSecondaryPanel = () => {
    if (!isSecondaryPanelOpen) return undefined;

    // "More Folders" panel for All Records connector overflow
    if (moreFoldersApp) {
      const { appId, appName } = moreFoldersApp;
      const appNode = appNodes.find((a) => a.id === appId);
      const isKbApp = appNode ? isKbCollectionsHubApp(appNode) : false;
      const appChildren = appChildrenCache.get(appId) || [];
      // connectorAppTrees is populated for BOTH KB and connector apps.
      const connectorTreePanel = connectorAppTrees.get(appId);
      // Find the app's own node within the categorized tree and use its
      // children — NOT the whole forest, which would include the app's own
      // root node and render it as a duplicate child of itself.
      const categorizedTree = isKbApp
        ? (findNodeInCategorized(
            { shared: sharedTree || [], private: privateTree || [] },
            appId
          ).node?.children as EnhancedFolderTreeNode[] | undefined)
        : undefined;
      const hierarchicalPanelTree = categorizedTree ?? connectorTreePanel;

      return (
        <SecondaryPanel
          header={
            <SidebarBackHeader
              title={appName}
              onBack={handleDismissSecondaryPanel}
            />
          }
        >
          <Flex direction="column" gap="0">
            {hierarchicalPanelTree ? (
              hierarchicalPanelTree.length > 0 ? (
                hierarchicalPanelTree.map((node) => (
                  <FolderTreeItem
                    key={node.id}
                    node={node}
                    isSelected={currentFolderId === node.id}
                    currentFolderId={currentFolderId}
                    onSelect={(id) => onAllRecordsSelectConnectorItem?.(node.nodeType, id)}
                    onToggle={toggleFolderExpanded}
                    expandedFolders={expandedFolders}
                    loadingNodeIds={loadingNodeIds}
                    onNodeExpand={onNodeExpand}
                    onNodeSelect={onAllRecordsSelectConnectorItem}
                    showRootLines={false}
                    onReindex={onSidebarReindex}
                    onRename={onSidebarRename}
                    onDelete={onSidebarDelete}
                  />
                ))
              ) : (
                <Text size="1" style={{ color: 'var(--slate-11)', padding: 'var(--space-2) var(--space-6)' }}>
                  No items
                </Text>
              )
            ) : appChildren.length > 0 ? (
              appChildren.map((child) => (
                <FolderTreeItem
                  key={child.id}
                  node={convertToTreeNode(child, 0)}
                  isSelected={currentFolderId === child.id}
                  currentFolderId={currentFolderId}
                  onSelect={(id) => {
                    const childNode = appChildren.find((c) => c.id === id);
                    if (childNode) {
                      onAllRecordsSelectConnectorItem?.(childNode.nodeType, id);
                    }
                  }}
                  onToggle={toggleFolderExpanded}
                  expandedFolders={expandedFolders}
                  loadingNodeIds={loadingNodeIds}
                  onNodeExpand={onNodeExpand}
                  onNodeSelect={onAllRecordsSelectConnectorItem}
                  showRootLines={false}
                  onReindex={onSidebarReindex}
                  onRename={onSidebarRename}
                  onDelete={onSidebarDelete}
                />
              ))
            ) : (
              <Text size="1" style={{ color: 'var(--slate-11)', padding: 'var(--space-2) var(--space-6)' }}>
                No items
              </Text>
            )}
            {appChildrenPagination.get(appId)?.hasNext ? (
              <SidebarLoadMoreButton
                onClick={() => handleLoadMoreAppChildPage(appId)}
                disabled={loadingAppIds.has(appId)}
                loading={loadingAppIds.has(appId)}
                flexStyle={{
                  paddingLeft: 'var(--space-6)',
                  paddingTop: 'var(--space-2)',
                }}
              />
            ) : null}
          </Flex>
        </SecondaryPanel>
      );
    }

    // Filter by search query
    const filterByName = <T extends { name: string }>(items: T[]): T[] => {
      if (!secondaryPanelSearchQuery.trim()) return items;
      const query = secondaryPanelSearchQuery.toLowerCase().trim();
      return items.filter((item) => item.name.toLowerCase().includes(query));
    };

    // Select items and handlers based on mode
    const handleSelectKb = (id: string) => {
      onSelectKb?.(id);
      handleDismissSecondaryPanel();
    };

    const handleNodeSelect = (nodeType: string, nodeId: string) => {
      onNodeSelect?.(nodeType, nodeId);
      handleDismissSecondaryPanel();
    };

    const handlePanelSelectCollection = (collection: { id: string; name: string }) => {
      handleSelectCollection(collection);
      handleDismissSecondaryPanel();
    };

    return (
      <SecondaryPanel
        header={
          <SidebarBackHeader
            title={t('sidebar.moreCollections')}
            onBack={handleDismissSecondaryPanel}
          />
        }
      >
        {/* Search */}
        <Box style={{ padding: '0 0 8px', flexShrink: 0 }}>
          <TextField.Root
            size="2"
            placeholder={t('sidebar.searchCollections')}
            value={secondaryPanelSearchQuery}
            onChange={(e) => setSecondaryPanelSearchQuery(e.target.value)}
          >
            <TextField.Slot>
              <MaterialIcon name="search" size={16} color="var(--slate-11)" />
            </TextField.Slot>
          </TextField.Root>
        </Box>

        {/* Collection list */}
        {isCollectionsMode ? (
          <Flex direction="column" gap="0">
            {(() => {
              const nodes = secondaryPanelSectionType === 'private' ? privateTree : sharedTree;
              const filtered = nodes.filter(
                (node) => !('nodeType' in node) || node.nodeType !== 'app'
              );
              return filterByName(filtered).map((node) => (
                <FolderTreeItem
                  key={node.id}
                  node={node}
                  isSelected={currentFolderId === node.id || selectedKbId === node.id}
                  currentFolderId={currentFolderId}
                  onSelect={handleSelectKb}
                  onToggle={toggleFolderExpanded}
                  expandedFolders={expandedFolders}
                  loadingNodeIds={loadingNodeIds}
                  onNodeExpand={onNodeExpand}
                  onNodeSelect={handleNodeSelect}
                  sectionType={secondaryPanelSectionType === 'private' ? 'private' : 'shared'}
                  onReindex={onSidebarReindex}
                  onRename={onSidebarRename}
                  onDelete={onSidebarDelete}
                />
              ));
            })()}
          </Flex>
        ) : (
          <Flex direction="column" gap="0">
            {filterByName(allSecondaryPanelCollections).map((collection) => (
              <CollectionItem
                key={collection.id}
                collection={collection}
                isSelected={isCollectionSelected(collection.id)}
                onSelect={() => handlePanelSelectCollection(collection)}
              />
            ))}
          </Flex>
        )}
      </SecondaryPanel>
    );
  };

  return (
    <SidebarBase
      header={<SidebarBackHeader title={headerTitle} onBack={onBack} actions={<SidebarHeaderActions />} />}
      footer={
        <>
        <GettingStartedCard />
        {!isCollectionsMode && !isMobile && moreConnectors.length > 0 ? (
          <ConnectMoreApps
            connectors={moreConnectors}
            connectorsHref={buildConnectorsUrl(isAdmin)}
            buildConnectorHref={(param) => buildConnectorsUrl(isAdmin, param)}
            onNavigateToConnectors={() => router.push(buildConnectorsUrl(isAdmin))}
            onNavigateToConnector={(connectorTypeParam) =>
              router.push(buildConnectorsUrl(isAdmin, connectorTypeParam))
            }
          />
        ) : null}
        </>
      }
      footerHeight="auto"
      secondaryPanel={buildSecondaryPanel()}
      onDismissSecondaryPanel={isSecondaryPanelOpen ? handleDismissSecondaryPanel : undefined}
      isMobile={isMobile}
      mobileOpen={isMobileOpen}
      onMobileClose={closeMobileSidebar}
    >
      {isCollectionsMode ? (
        <CollectionsMode
          sharedTree={sharedTree}
          privateTree={privateTree}
          currentFolderId={currentFolderId}
          selectedKbId={selectedKbId}
          onSelectKb={onSelectKb}
          onAddPrivate={onAddPrivate}
          expandedFolders={expandedFolders}
          onToggle={toggleFolderExpanded}
          loadingNodeIds={loadingNodeIds}
          isLoading={isLoadingNodes}
          onNodeExpand={onNodeExpand}
          onNodeSelect={onNodeSelect}
          onReindex={onSidebarReindex}
          onRename={onSidebarRename}
          onDelete={onSidebarDelete}
          collectionsRootLoadMoreHasNext={collectionsRootLoadMoreHasNext}
          onCollectionsRootLoadMore={handleCollectionsRootLoadMore}
          collectionsRootLoadMoreLoading={loadingRootAppListMore}
          loadFailed={appRootListFailed}
          onRetryLoad={() => void retryRootAppList()}
        />
      ) : (
        <AllRecordsMode
          isAllSelected={isAllSelected}
          isConnectorItemSelected={isConnectorItemSelected}
          onSelectAll={handleSelectAll}
          onSelectCollection={handleSelectCollection}
          onSelectConnectorItem={handleSelectConnectorItem}
          appNodes={appNodes}
          appChildrenCache={appChildrenCache}
          connectorAppTrees={connectorAppTrees}
          loadingAppIds={loadingAppIds}
          connectors={connectors}
          expandedSections={expandedSections}
          onToggleSection={toggleSection}
          expandedFolders={expandedFolders}
          onToggleFolderExpanded={toggleFolderExpanded}
          loadingNodeIds={loadingNodeIds}
          currentFolderId={currentFolderId}
          onFolderSelect={onAllRecordsSelectConnectorItem}
          onNodeExpand={onNodeExpand}
          kbSharedTree={sharedTree}
          kbPrivateTree={privateTree}
          onReindex={onSidebarReindex}
          onRename={onSidebarRename}
          onDelete={onSidebarDelete}
          onOpenMoreFolders={handleOpenMoreFolders}
          onAppSelect={onAllRecordsSelectApp}
          onExpandApp={handleExpandApp}
          onLoadMoreRootApps={handleLoadMoreRootApps}
          rootAppListHasNext={appRootListPagination?.hasNext === true}
          isLoadingRootAppListMore={loadingRootAppListMore}
          appChildrenPagination={appChildrenPagination}
          onLoadMoreAppChildPage={handleLoadMoreAppChildPage}
        />
      )}
    </SidebarBase>
  );
}
