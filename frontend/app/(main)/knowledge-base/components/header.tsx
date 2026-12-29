'use client';

import React, { useMemo, useState } from 'react';
import { Flex, Text, DropdownMenu } from '@radix-ui/themes';
import { IconButton } from '@/app/components/ui/icon-button';
import { Button } from '@/app/components/ui/button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { IconMenuItem } from '@/app/components/ui/icon-menu-item';
import { useIsMobile, useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import { SidebarExpandButton } from '@/app/components/sidebar/sidebar-expand-button';
import { useKnowledgeBaseStore } from '../store';
import type { PageViewMode, Breadcrumb, NodeType } from '../types';
import { KbNodeNameIcon } from '../utils/kb-node-name-icon';
import { FolderIcon } from '@/app/components/ui';
import { useTranslation } from 'react-i18next';
import { ShareHeaderGroup } from '@/app/components/share';
import type { SharedAvatarMember } from '@/app/components/share';
import { PermissionLockIcon } from '@/config';
import { HeaderOverflowMenu } from '@/app/(main)/workspace/components/header-overflow-menu';
import { ViewToggle } from '@/app/components/data-display/view-toggle';
import { RenameField } from './rename-field';

interface KBHeaderProps {
  pageViewMode: PageViewMode;
  breadcrumbs?: Breadcrumb[];
  currentTitle?: string;
  onBreadcrumbClick?: (breadcrumb: Breadcrumb) => void;
  onInfoClick?: () => void;

  // Common actions (always shown)
  onFind: () => void;
  onRefresh: () => void;
  /** Shown when browsing inside a KB collection */
  showIndexingStatus?: boolean;
  onIndexingStatusClick?: () => void;

  // Collections mode only actions (hidden in all-records mode)
  onCreateFolder?: () => void;
  onUpload?: () => void;
  onShare?: () => void;
  /** Knowledge publications (P2.13): only passed while the org's Labs flag is on. */
  onPublish?: () => void;
  createPermissionDenied?: boolean;
  folderPermissionDenied?: boolean;
  uploadPermissionDenied?: boolean;
  sharePermissionDenied?: boolean;
  sharedMembers?: SharedAvatarMember[];
  onRename?: (nodeId: string, nodeType: string, newName: string) => Promise<void>;
  isSearchActive?: boolean;
}

/** Same mark the node's row carries; crumbs below an app inherit its connector. */
function CrumbIcon({ crumb, connector, size }: { crumb: Breadcrumb; connector?: string; size: number }) {
  if (crumb.nodeType === 'all-records') {
    return <FolderIcon variant="default" size={size} color="var(--emerald-11)" />;
  }
  return (
    <KbNodeNameIcon
      isKnowledgeHub
      nodeType={crumb.nodeType as NodeType}
      connector={crumb.nodeType === 'app' ? crumb.subType : connector}
      subType={crumb.subType}
      name={crumb.name}
      size={size}
    />
  );
}

function BreadcrumbItem({
  crumb,
  connector,
  isLast,
  onClick,
  onInfoClick,
  onRename,
}: {
  crumb: Breadcrumb;
  connector?: string;
  isLast: boolean;
  onClick?: () => void;
  onInfoClick?: () => void;
  onRename?: (nodeId: string, nodeType: string, newName: string) => Promise<void>;
}) {
  const { t } = useTranslation();
  const isClickable = !isLast && !!onClick;
  const canRename = isLast && !!onRename && crumb.nodeType !== 'kb' && crumb.nodeType !== 'all-records';

  const [isEditing, setIsEditing] = useState(false);
  return (
    // A long name ends in "…": an ancestor's past 192px, the current one's when the row runs out of room. Icons and
    // the info button never shrink, so they always show.
    <Flex align="center" gap="2" style={{ flex: '0 1 auto', minWidth: 0 }}>
      <Flex style={{ flexShrink: 0 }}>
        <CrumbIcon crumb={crumb} connector={connector} size={18} />
      </Flex>
      {isEditing ? (
        <RenameField
          name={crumb.name}
          onSave={(name) => onRename!(crumb.id, crumb.nodeType, name)}
          onClose={() => setIsEditing(false)}
        />
      ) : (
        <Text
          asChild
          size="2"
          weight="medium"
          truncate
          title={crumb.name}
          onClick={canRename ? () => setIsEditing(true) : (isClickable ? onClick : undefined)}
          style={{
            color: isLast ? 'var(--text-primary)' : 'var(--text-secondary)',
            cursor: canRename ? 'text' : (isClickable ? 'pointer' : 'default'),
            minWidth: 0,
            maxWidth: isLast ? undefined : 'calc(var(--space-9) * 3)',
          }}
        >
          {/* The open place is the page's heading; the ones above it are the way back. */}
          {isLast ? (
            <h1>{crumb.name}</h1>
          ) : isClickable ? (
            <button type="button" className="rt-reset crumb-link">{crumb.name}</button>
          ) : (
            <span>{crumb.name}</span>
          )}
        </Text>
      )}
      {isLast && !isEditing && crumb.nodeType !== 'all-records' && (
        <IconButton
          aria-label={t('common.showDetails')}
          title={t('common.showDetails')}
          onClick={onInfoClick}
        >
          <MaterialIcon name="info" size={16} color="var(--emerald-11)" />
        </IconButton>
      )}
    </Flex>
  );
}

function BreadcrumbSeparator() {
  return <MaterialIcon name="chevron_right" size={16} color="var(--text-secondary)" style={{ flexShrink: 0 }} />;
}

export function Header({
  pageViewMode,
  breadcrumbs,
  currentTitle: _currentTitle,
  onBreadcrumbClick,
  onInfoClick,
  onFind,
  onRefresh,
  showIndexingStatus,
  onIndexingStatusClick,
  onCreateFolder,
  onUpload,
  onShare,
  onPublish,
  createPermissionDenied,
  folderPermissionDenied,
  uploadPermissionDenied,
  sharePermissionDenied,
  sharedMembers = [],
  onRename,
  isSearchActive,
}: KBHeaderProps) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const isDrawerLayout = useIsBelowDesktop();
  // Tablets fold the secondary actions too, so the collection name keeps room.
  const foldActions = useIsBelowDesktop();
  const { viewMode, setViewMode, tableData } = useKnowledgeBaseStore();
  const isCollectionsMode = pageViewMode === 'collections';

  // Compute visible and hidden breadcrumbs for truncation
  const { visibleBefore, hiddenCrumbs, visibleAfter } = useMemo(() => {
    if (!breadcrumbs || breadcrumbs.length === 0) {
      return { visibleBefore: [], hiddenCrumbs: [], visibleAfter: [] };
    }
    if (breadcrumbs.length <= 4) {
      return { visibleBefore: breadcrumbs, hiddenCrumbs: [], visibleAfter: [] };
    }
    // > 4: show first + ... + last 3
    return {
      visibleBefore: [breadcrumbs[0]],
      hiddenCrumbs: breadcrumbs.slice(1, breadcrumbs.length - 3),
      visibleAfter: breadcrumbs.slice(breadcrumbs.length - 3),
    };
  }, [breadcrumbs]);


  const trailConnector = breadcrumbs?.find((c) => c.nodeType === 'app')?.subType;

  const renderBreadcrumbs = () => {
    // The root has no trail; name the page so the toolbar is not blank.
    if (!breadcrumbs || breadcrumbs.length === 0) {
      return (
        <Text size="2" weight="medium" style={{ color: 'var(--text-primary)', whiteSpace: 'nowrap' }}>
          {isCollectionsMode ? t('nav.collections') : t('nav.allRecords')}
        </Text>
      );
    }

    const items: React.ReactNode[] = [];

    // Render visible before (first item, or all items if <= 4)
    visibleBefore.forEach((crumb, index) => {
      const isLast = hiddenCrumbs.length === 0 && visibleAfter.length === 0 && index === visibleBefore.length - 1;
      items.push(
        <BreadcrumbItem
          key={crumb.id}
          crumb={crumb}
          connector={trailConnector}
          isLast={isLast}
          onClick={() => onBreadcrumbClick?.(crumb)}
          onInfoClick={onInfoClick}
          onRename={onRename}
        />
      );
      // Add separator after unless it's the very last breadcrumb
      if (!isLast) {
        items.push(<BreadcrumbSeparator key={`sep-${crumb.id}`} />);
      }
    });

    // Render "..." dropdown for hidden crumbs
    if (hiddenCrumbs.length > 0) {
      items.push(
        <DropdownMenu.Root key="hidden-crumbs">
          <DropdownMenu.Trigger>
            <IconButton icon="more_horiz" aria-label={t('common.more')} />
          </DropdownMenu.Trigger>
          <DropdownMenu.Content align="start">
            {hiddenCrumbs.map((crumb) => (
              <DropdownMenu.Item
                key={crumb.id}
                onClick={() => onBreadcrumbClick?.(crumb)}
              >
                <CrumbIcon crumb={crumb} connector={trailConnector} size={16} />
                {crumb.name}
              </DropdownMenu.Item>
            ))}
          </DropdownMenu.Content>
        </DropdownMenu.Root>
      );
      items.push(<BreadcrumbSeparator key="sep-hidden" />);
    }

    // Render visible after (last 3 items when truncated)
    visibleAfter.forEach((crumb, index) => {
      const isLast = index === visibleAfter.length - 1;
      items.push(
        <BreadcrumbItem
          key={crumb.id}
          crumb={crumb}
          connector={trailConnector}
          isLast={isLast}
          onClick={() => onBreadcrumbClick?.(crumb)}
          onInfoClick={onInfoClick}
          onRename={onRename}
        />
      );
      if (!isLast) {
        items.push(<BreadcrumbSeparator key={`sep-${crumb.id}`} />);
      }
    });

    return items;
  };

  return (
    <Flex
      align="center"
      justify="between"
      gap={isMobile ? '2' : '3'}
      style={{
        height: '40px',
        padding: isDrawerLayout ? '0 var(--space-2) 0 var(--space-3)' : '0 var(--space-3)',
        borderBottom: '1px solid var(--border-subtle)',
        backdropFilter: 'var(--frost-filter-subtle)',
        backgroundColor: 'var(--effects-translucent)',
        flexShrink: 0,
      }}
    >
      {/* Left: the sidebar toggle leads the row, 8px before the trail and outside its scroll. */}
      <Flex align="center" gap="2" style={{ minWidth: 0, flex: 1 }}>
        <SidebarExpandButton placement="inline" />
        {/* Breadcrumbs — on mobile, scroll horizontally so every ancestor
            stays tappable instead of getting clipped by overflow: hidden. */}
        <Flex
          align="center"
          gap="2"
          wrap="nowrap"
          className={isMobile ? 'no-scrollbar' : undefined}
          style={{
            overflowX: isMobile ? 'auto' : 'hidden',
            overflowY: 'hidden',
            minWidth: isMobile ? 0 : 160,
            flex: 1,
          }}
        >
          {isSearchActive ? (
            <Flex align="center" gap="2">
              <Text asChild size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
                <h1>{t('kb.searchResults')}</h1>
              </Text>
            </Flex>
          ) : (
            renderBreadcrumbs()
          )}
        </Flex>
      </Flex>

      {/* Right: Actions */}
      <Flex align="center" gap={isMobile ? '1' : '2'} style={{ flexShrink: 0 }}>
        {isMobile ? (
          <IconButton size="md" icon="search" onClick={onFind} aria-label={t('action.find')} />
        ) : (
          <Button intent="quiet" size="sm" icon="search" onClick={onFind}>
            {t('action.find')}
          </Button>
        )}
        {!foldActions && (
          <Button intent="quiet" size="sm" icon="refresh" onClick={onRefresh}>
            {t('action.refresh')}
          </Button>
        )}
        {!foldActions && showIndexingStatus && onIndexingStatusClick && (
          <Button intent="quiet" size="sm" icon="analytics" onClick={onIndexingStatusClick}>
            {t('collections.stats.menuLabel', { defaultValue: 'Analytics' })}
          </Button>
        )}

        {/* Collections mode only actions */}
        {isCollectionsMode && (
          <>
            {/* New button with dropdown — icon-only on mobile */}
            {tableData?.permissions?.canCreateFolders !== false &&
              (onCreateFolder || onUpload) && (
              <DropdownMenu.Root>
                <DropdownMenu.Trigger>
                  {isMobile ? (
                    <IconButton
                      intent="primary"
                      size="md"
                      aria-label={t('action.new')}
                      data-testid="new-dropdown-trigger"
                      data-tour={onUpload ? 'kb-new' : undefined}
                      disabled={createPermissionDenied}
                    >
                      <MaterialIcon name="add" size={18} />
                      {createPermissionDenied && <PermissionLockIcon />}
                    </IconButton>
                  ) : (
                    <Button
                      size="sm"
                      icon="add"
                      data-testid="new-dropdown-trigger"
                      data-tour={onUpload ? 'kb-new' : undefined}
                      disabled={createPermissionDenied}
                    >
                      {t('action.new')}
                      {createPermissionDenied && <PermissionLockIcon />}
                    </Button>
                  )}
                </DropdownMenu.Trigger>
                <DropdownMenu.Content align="end">
                  {onCreateFolder && (
                    <IconMenuItem
                      icon="create_new_folder"
                      textValue={t('kb.newFolder')}
                      disabled={folderPermissionDenied}
                      onClick={() => {
                        if (folderPermissionDenied) return;
                        onCreateFolder();
                      }}
                    >
                      {t('kb.newFolder')}
                      {folderPermissionDenied && <PermissionLockIcon />}
                    </IconMenuItem>
                  )}
                  {onUpload && (
                    <IconMenuItem
                      icon="file_upload"
                      textValue={t('dialog.uploadData')}
                      disabled={uploadPermissionDenied}
                      onClick={() => {
                        if (uploadPermissionDenied) return;
                        onUpload();
                      }}
                    >
                      {t('dialog.uploadData')}
                      {uploadPermissionDenied && <PermissionLockIcon />}
                    </IconMenuItem>
                  )}
                </DropdownMenu.Content>
              </DropdownMenu.Root>
            )}

            {onPublish && (isMobile ? (
              <IconButton intent="accent" size="md" icon="campaign" type="button" onClick={onPublish} aria-label={t('publications.open')} />
            ) : (
              <Button intent="accent" size="sm" icon="campaign" type="button" onClick={onPublish}>
                {t('publications.open')}
              </Button>
            ))}

            {/* Share: the full avatar group on desktop, a single icon button on phones */}
            {onShare && (isMobile ? (
              <Flex align="center" gap="1">
                <IconButton
                  size="md"
                  icon="person_add"
                  onClick={sharePermissionDenied ? () => undefined : onShare}
                  aria-disabled={sharePermissionDenied || undefined}
                  aria-label={t('dialog.shareCollection')}
                />
                {sharePermissionDenied && <PermissionLockIcon />}
              </Flex>
            ) : (
              <Flex align="center" gap="1">
                <ShareHeaderGroup
                  members={sharedMembers}
                  onShareClick={sharePermissionDenied ? () => undefined : onShare}
                />
                {sharePermissionDenied && <PermissionLockIcon />}
              </Flex>
            ))}
          </>
        )}

        {/* Below desktop: secondary actions and the view toggle live in one overflow menu so the title keeps room */}
        {foldActions ? (
          <HeaderOverflowMenu
            items={[
              { label: t('action.refresh'), icon: 'refresh', onSelect: onRefresh },
              ...(showIndexingStatus && onIndexingStatusClick
                ? [{ label: t('collections.stats.menuLabel', { defaultValue: 'Analytics' }), icon: 'analytics', onSelect: onIndexingStatusClick }]
                : []),
              viewMode === 'grid'
                ? { label: t('artifacts.listView'), icon: 'view_list', onSelect: () => setViewMode('list') }
                : { label: t('artifacts.gridView'), icon: 'grid_on', onSelect: () => setViewMode('grid') },
            ]}
          />
        ) : (
          <ViewToggle value={viewMode} onChange={setViewMode} />
        )}
      </Flex>
    </Flex>
  );
}
