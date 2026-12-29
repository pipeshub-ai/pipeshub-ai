'use client';

import React, { useCallback, useEffect, useRef, useState } from 'react';
import { useRouter } from 'next/navigation';
import { Box, DropdownMenu, Flex, Heading, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { EmptyState, NoResults } from '@/app/components/ui/empty-state';
import { IconButton } from '@/app/components/ui/icon-button';
import { IconTile } from '@/app/components/ui/icon-tile';
import { Notice } from '@/app/components/ui/notice';
import { pressable } from '@/app/components/ui/pressable';
import { SearchField } from '@/app/components/ui/search-field';
import { SegmentedTabs } from '@/app/components/ui/segmented-tabs';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { IconMenuItem } from '@/app/components/ui/icon-menu-item';
import { ProjectApi } from '@/chat/project-api';
import type { ProjectSummary } from '@/chat/project-types';
import { useChatStore } from '@/chat/store';
import { CreateProjectDialog, DeleteProjectDialog, LeaveProjectDialog } from '@/chat/sidebar/dialogs';
import { useUserStore } from '@/lib/store/user-store';
import { toast } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { formatRelativeTime } from '@/lib/utils/formatters';
import { SidebarExpandButton } from '@/app/components/sidebar/sidebar-expand-button';
import { PAGE_INSET } from '@/app/components/ui/responsive';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';

const PROJECT_LIST_PAGE_SIZE = 30;
type ProjectListTab = 'active' | 'archived';

export type ProjectCardAction = 'pin' | 'unpin' | 'archive' | 'unarchive' | 'delete' | 'leave';

/** What the caller may do to a project from its card: pin is per user, the rest follow the role. */
export function projectCardActions(project: Pick<ProjectSummary, 'role' | 'isPinned' | 'isArchived'>): ProjectCardAction[] {
  const actions: ProjectCardAction[] = [];
  if (!project.isArchived) actions.push(project.isPinned ? 'unpin' : 'pin');
  if (project.role === 'owner') {
    actions.push(project.isArchived ? 'unarchive' : 'archive', 'delete');
  } else if (project.role === 'editor' || project.role === 'viewer') {
    actions.push('leave');
  }
  return actions;
}

const ACTION_ICON: Record<ProjectCardAction, string> = {
  pin: 'keep',
  unpin: 'keep_off',
  archive: 'archive',
  unarchive: 'unarchive',
  delete: 'delete',
  leave: 'logout',
};

const ACTION_LABEL_KEY: Record<ProjectCardAction, string> = {
  pin: 'chat.projects.pinProject',
  unpin: 'chat.projects.unpinProject',
  archive: 'chat.projects.archiveProject',
  unarchive: 'chat.projects.unarchiveProject',
  delete: 'chat.projects.deleteProject',
  leave: 'chat.projects.leaveProject',
};

interface ProjectCardProps {
  project: ProjectSummary;
  onOpen: () => void;
  onAction: (action: ProjectCardAction) => void;
  isBusy?: boolean;
}

function ProjectCard({ project, onOpen, onAction, isBusy = false }: ProjectCardProps) {
  const { t } = useTranslation();
  const actions = projectCardActions(project);

  // The opener and the restore menu are siblings: a button nested inside a
  // `role="button"` element is exposed inconsistently by assistive tech.
  return (
    <Card
      padding="none"
      surface="subtle"
      interactive
      style={{ position: 'relative', display: 'flex', minHeight: 130 }}
    >
      <Box
        {...pressable(onOpen)}
        style={{
          flex: 1,
          minWidth: 0,
          borderRadius: 'inherit',
          padding: 'var(--space-4)',
          display: 'flex',
          flexDirection: 'column',
          gap: 'var(--space-2)',
        }}
      >
        <Flex align="center" justify="between">
          <IconTile tone="accent">
            <MaterialIcon name="folder" size={18} color={project.color || 'var(--accent-11)'} />
          </IconTile>
          <Flex align="center" gap="2">
            {project.isPinned && <MaterialIcon name="keep" variant="filled" size={16} color="var(--text-secondary)" />}
            <Text size="1" style={{ color: 'var(--text-secondary)' }}>
              {t(`chat.projects.roles.${project.role === 'none' ? 'viewer' : project.role}`)}
            </Text>
            {/* Reserves the slot the absolutely-positioned menu trigger sits over. */}
            {actions.length > 0 && <Box style={{ width: 'var(--space-5)', flexShrink: 0 }} />}
          </Flex>
        </Flex>
        <Text
          size="3"
          weight="medium"
          truncate
          style={{ color: 'var(--text-primary)' }}
        >
          {project.name}
        </Text>
        <Text
          size="2"
          style={{
            color: 'var(--text-secondary)',
            overflow: 'hidden',
            textOverflow: 'ellipsis',
            display: '-webkit-box',
            WebkitLineClamp: 2,
            WebkitBoxOrient: 'vertical',
            flex: 1,
          }}
        >
          {project.description?.trim() || t('chat.projects.workspace.noDescription')}
        </Text>
        <Flex align="center" justify="between" style={{ marginTop: 'auto' }}>
          <Text size="1" style={{ color: 'var(--text-secondary)' }}>
            {t(
              project.conversationCount === 1 ? 'projects.chatCount_one' : 'projects.chatCount_other',
              { count: project.conversationCount },
            )}
          </Text>
          <Text size="1" style={{ color: 'var(--text-secondary)' }}>
            {t('projects.lastActive', { date: formatRelativeTime(project.lastActivityAt) })}
          </Text>
        </Flex>
      </Box>
      {actions.length > 0 && (
        // Centred on the 32px header row; the glyph lines up with the card's text edge.
        <Box style={{ position: 'absolute', top: 'calc(var(--space-4) + 2px)', right: 'var(--space-3)' }}>
          <DropdownMenu.Root modal={false}>
            <DropdownMenu.Trigger>
              <IconButton icon="more_horiz" aria-label={t('projects.cardActionsLabel', { name: project.name })} />
            </DropdownMenu.Trigger>
            <DropdownMenu.Content side="bottom" align="end" sideOffset={4} style={{ minWidth: 170 }}>
              {actions.map((action) => (
                <IconMenuItem
                  key={action}
                  icon={ACTION_ICON[action]}
                  color={action === 'delete' || action === 'leave' ? 'red' : undefined}
                  disabled={isBusy}
                  onSelect={() => onAction(action)}
                >
                  {t(ACTION_LABEL_KEY[action])}
                </IconMenuItem>
              ))}
            </DropdownMenu.Content>
          </DropdownMenu.Root>
        </Box>
      )}
    </Card>
  );
}

/**
 * `/projects` (no `projectId`) — grid of the user's projects (owned + shared),
 * with search and create. Clicking a card navigates to `/projects?projectId=…`.
 */

export function ProjectList() {
  const router = useRouter();
  const { t } = useTranslation();

  const upsertProjectInList = useChatStore((s) => s.upsertProjectInList);
  const bumpProjectsVersion = useChatStore((s) => s.bumpProjectsVersion);

  const [projects, setProjects] = useState<ProjectSummary[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [isLoadingMore, setIsLoadingMore] = useState(false);
  const [hasError, setHasError] = useState(false);
  const [search, setSearch] = useState('');
  const [createOpen, setCreateOpen] = useState(false);
  const [page, setPage] = useState(1);
  const [hasMore, setHasMore] = useState(false);
  const [activeTab, setActiveTab] = useState<ProjectListTab>('active');
  const [busyId, setBusyId] = useState<string | null>(null);
  const [pendingDelete, setPendingDelete] = useState<ProjectSummary | null>(null);
  const [pendingLeave, setPendingLeave] = useState<ProjectSummary | null>(null);
  const myUserId = useUserStore((s) => s.profile?.userId);
  const removeProjectFromList = useChatStore((s) => s.removeProjectFromList);

  // Guards against an in-flight request for a stale query/page overwriting
  // the result of a newer one that resolves first.
  const requestIdRef = useRef(0);

  const load = useCallback(async (
    query: string,
    targetPage: number,
    tab: ProjectListTab,
  ) => {
    const requestId = ++requestIdRef.current;
    if (targetPage === 1) setIsLoading(true);
    else setIsLoadingMore(true);
    setHasError(false);
    try {
      const { projects: rows, pagination } = await ProjectApi.list({
        scope: 'all',
        page: targetPage,
        limit: PROJECT_LIST_PAGE_SIZE,
        isArchived: tab === 'archived',
        ...(query.trim() ? { search: query.trim() } : {}),
      });
      if (requestId !== requestIdRef.current) return;
      setProjects((prev) => (targetPage === 1 ? rows : [...prev, ...rows]));
      setPage(targetPage);
      setHasMore(targetPage < pagination.totalPages);
    } catch {
      if (requestId !== requestIdRef.current) return;
      setHasError(true);
      if (targetPage === 1) setProjects([]);
    } finally {
      if (requestId === requestIdRef.current) {
        setIsLoading(false);
        setIsLoadingMore(false);
      }
    }
  }, []);

  useEffect(() => {
    const handle = setTimeout(
      () => void load(search, 1, activeTab),
      search ? 250 : 0,
    );
    return () => clearTimeout(handle);
  }, [search, activeTab, load]);

  const loadMore = () => {
    if (isLoadingMore || !hasMore) return;
    void load(search, page + 1, activeTab);
  };

  const openProject = (projectId: string) => {
    router.push(`/projects/?projectId=${encodeURIComponent(projectId)}`);
  };

  const dropFromView = (projectId: string) => {
    setProjects((prev) => prev.filter((project) => project._id !== projectId));
  };

  const runCardAction = async (project: ProjectSummary, action: ProjectCardAction) => {
    if (action === 'delete') {
      setPendingDelete(project);
      return;
    }
    if (action === 'leave') {
      setPendingLeave(project);
      return;
    }
    if (busyId) return;
    setBusyId(project._id);
    try {
      if (action === 'pin' || action === 'unpin') {
        const updated = action === 'pin' ? await ProjectApi.pin(project._id) : await ProjectApi.unpin(project._id);
        setProjects((prev) =>
          prev.map((row) => (row._id === project._id ? { ...row, isPinned: updated.isPinned } : row)),
        );
        upsertProjectInList({ ...project, isPinned: updated.isPinned });
      } else {
        await (action === 'archive' ? ProjectApi.archive(project._id) : ProjectApi.unarchive(project._id));
        dropFromView(project._id);
        bumpProjectsVersion();
        toast.success(t(action === 'archive' ? 'chat.projects.archiveSuccess' : 'chat.projects.restoreSuccess'));
      }
    } catch (error) {
      toastApiFailure(
        error,
        t(
          action === 'pin' || action === 'unpin'
            ? 'chat.projects.workspace.updatePinFailed'
            : 'chat.projects.workspace.updateArchiveFailed',
        ),
      );
    } finally {
      setBusyId(null);
    }
  };

  const confirmDelete = async () => {
    if (!pendingDelete) return;
    setBusyId(pendingDelete._id);
    try {
      await ProjectApi.remove(pendingDelete._id);
      dropFromView(pendingDelete._id);
      removeProjectFromList(pendingDelete._id);
      setPendingDelete(null);
    } catch (error) {
      toastApiFailure(error, t('chat.projects.deleteDialog.failed'));
    } finally {
      setBusyId(null);
    }
  };

  const confirmLeave = async () => {
    if (!pendingLeave) return;
    if (!myUserId) {
      toast.error(t('chat.projects.leaveDialog.failed'));
      return;
    }
    setBusyId(pendingLeave._id);
    try {
      const { removed } = await ProjectApi.leave(pendingLeave._id, myUserId);
      if (!removed) {
        setPendingLeave(null);
        toast.error(t('chat.projects.leaveDialog.inherited'));
        return;
      }
      dropFromView(pendingLeave._id);
      removeProjectFromList(pendingLeave._id);
      setPendingLeave(null);
      toast.success(t('chat.projects.leaveDialog.left'));
    } catch (error) {
      toastApiFailure(error, t('chat.projects.leaveDialog.failed'));
    } finally {
      setBusyId(null);
    }
  };

  const sorted = [...projects].sort((a, b) => {
    if (a.isPinned !== b.isPinned) return a.isPinned ? -1 : 1;
    return b.lastActivityAt - a.lastActivityAt;
  });

  return (
    <Flex
      direction="column"
      gap="5"
      style={{
        width: '100%',
        paddingTop: 'var(--space-6)',
        paddingBottom: 'var(--space-6)',
        paddingInline: PAGE_INSET,
      }}
    >
      <Flex align="center" justify="between" wrap="wrap" gap="3">
        <Flex align="center" gap="3" style={{ minWidth: 0 }}>
          <SidebarExpandButton placement="inline" />
          <Heading as="h1" size="5" weight="medium" style={{ color: 'var(--text-primary)' }}>
            {t('projects.pageTitle')}
          </Heading>
        </Flex>
        <Button data-tour="new-project" icon="add" onClick={() => setCreateOpen(true)}>
          {t('chat.projects.newProject')}
        </Button>
      </Flex>

      <Flex align="center" justify="between" wrap="wrap" gap="3">
        <SegmentedTabs<ProjectListTab>
          size="2"
          aria-label={t('projects.pageTitle')}
          value={activeTab}
          onValueChange={setActiveTab}
          items={[
            { value: 'active', label: t('projects.tabYourProjects') },
            { value: 'archived', label: t('projects.tabArchived') },
          ]}
        />
        <Box style={{ flex: '0 1 320px', minWidth: 220 }}>
          <SearchField placeholder={t('projects.searchPlaceholder')} value={search} onChange={setSearch} />
        </Box>
      </Flex>

      {isLoading ? (
        <ListSkeleton
          variant="card"
          count={6}
          cardMinWidth={260}
          cardHeight={168}
          cardGap="var(--space-4)"
        />
      ) : hasError ? (
        <Notice
          tone="danger"
          role="alert"
          action={
            <Button intent="secondary" size="sm" onClick={() => void load(search, 1, activeTab)}>
              {t('common.retry')}
            </Button>
          }
        >
          {t('projects.failedToLoad')}
        </Notice>
      ) : sorted.length === 0 && search.trim() ? (
        <Flex role="status">
          <NoResults
            title={t('projects.noSearchResults', { query: search.trim() })}
            description={t('projects.noSearchResultsHint')}
            style={{ overflowWrap: 'anywhere' }}
          />
        </Flex>
      ) : sorted.length === 0 ? (
        <EmptyState
          icon={<MaterialIcon name="folder_open" size={40} color="var(--text-secondary)" />}
          title={t(activeTab === 'archived' ? 'projects.archivedEmptyState' : 'projects.emptyState')}
          description={t(activeTab === 'archived' ? 'projects.archivedEmptyStateHint' : 'projects.emptyStateHint')}
        />
      ) : (
        <Flex direction="column" gap="4">
          <Box
            data-tour="project-list"
            className="stagger"
            style={{
              display: 'grid',
              gridTemplateColumns: 'repeat(auto-fill, minmax(260px, 1fr))',
              gap: 'var(--space-4)',
            }}
          >
            {sorted.map((project) => (
              <ProjectCard
                key={project._id}
                project={project}
                isBusy={busyId === project._id}
                onOpen={() => openProject(project._id)}
                onAction={(action) => void runCardAction(project, action)}
              />
            ))}
          </Box>
          {hasMore && (
            <Flex justify="center">
              <Button intent="secondary" loading={isLoadingMore} onClick={loadMore}>
                {t('projects.loadMore')}
              </Button>
            </Flex>
          )}
        </Flex>
      )}

      <DeleteProjectDialog
        open={pendingDelete !== null}
        onOpenChange={(open) => !open && setPendingDelete(null)}
        onConfirm={confirmDelete}
        isDeleting={pendingDelete !== null && busyId === pendingDelete._id}
        projectName={pendingDelete?.name}
      />

      <LeaveProjectDialog
        open={pendingLeave !== null}
        onOpenChange={(open) => !open && setPendingLeave(null)}
        projectName={pendingLeave?.name ?? ''}
        onConfirm={confirmLeave}
        isLeaving={pendingLeave !== null && busyId === pendingLeave._id}
      />

      <CreateProjectDialog
        open={createOpen}
        onOpenChange={setCreateOpen}
        onCreated={(project) => {
          upsertProjectInList({ ...project, conversationCount: 0 });
          openProject(project._id);
        }}
      />
    </Flex>
  );
}
