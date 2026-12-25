'use client';

import React, { useEffect, useMemo, useCallback, useRef, useState, Suspense } from 'react';
import { pagePaddingX } from '@/app/components/ui/responsive';
import { useSearchParams, useRouter } from 'next/navigation';
import { Flex, Text, Badge } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { useAuthStore } from '@/config';
import { useToastStore } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import { apiErrorStatus } from '@/lib/api/caught-api-error';
import { useNewestRequest } from '@/lib/hooks/use-newest-request';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import { formatDate } from '@/lib/utils/formatters';
import { FilterDropdown, DateRangePicker } from '@/app/components/ui';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import {
  EntityPageHeader,
  EntityFilterBar,
  EntityDataTable,
  EntityPagination,
  EntityEmptyState,
  EntityRowActionMenu,
  AvatarCell,
  ConfirmationDialog,
} from '../components';
import { LoadFailed } from '../components/load-failed';
import type { ColumnConfig } from '../components';
import type { FilterChipConfig } from '../components/entity-filter-bar';
import type { RowAction } from '../components/entity-row-action-menu';
import { useTeamsStore } from './store';
import { TeamsApi } from './api';
import { UsersApi } from '../users/api';
import type { Team } from './types';
import { CreateTeamSidebar, TeamDetailSidebar } from './components';
import { usePaginatedFilterOptions } from '../hooks/use-paginated-filter-options';
import { PAGE_PADDING_TOP } from '@/app/(main)/workspace/components/settings-page-container';

// ========================================
// Constants
// ========================================

const TEAMS_FILTER_CHIPS: FilterChipConfig[] = [
  { key: 'createdBy', label: 'Created By', icon: 'person' },
  { key: 'createdOn', label: 'Created On', icon: 'calendar_today' },
];

// ========================================
// Page Component
// ========================================

function TeamsPageContent() {
  const { t } = useTranslation();
  const currentUser = useAuthStore((s) => s.user);
  const profile = useUserStore((s) => s.profile);
  const addToast = useToastStore((s) => s.addToast);
  const router = useRouter();
  const searchParams = useSearchParams();
  const isAdmin = useUserStore(selectIsAdmin);
  const isProfileInitialized = useUserStore(selectIsProfileInitialized);

  const {
    teams,
    selectedTeams,
    page,
    limit,
    totalCount,
    searchQuery,
    filters,
    isLoading,
    error,
    setTeams,
    setSelectedTeams,
    setPage,
    setLimit,
    setSearchQuery,
    setFilters,
    setLoading,
    setError,
    openCreatePanel,
    openDetailPanel,
    closeCreatePanel,
    closeDetailPanel,
    enterEditMode,
    exitEditMode,
    isCreatePanelOpen,
    isDetailPanelOpen,
    isEditMode,
    detailTeam,
  } = useTeamsStore();

  // ── Paginated user filter (for "Created By" filter) ──
  const userFilter = usePaginatedFilterOptions({
    fetcher: async (search, page, limit) => {
      const { users, totalCount } = await UsersApi.fetchMergedUsers({ page, limit, search });
      return { items: users, totalCount };
    },
    mapOption: (u) => ({
      value: u.userId,
      label: u.name || u.email || 'Unknown User',
      icon: 'person',
    }),
  });

  // ── Fetch teams (server-paginated + server-filtered) ──
  const beginRequest = useNewestRequest();
  // The page, search and filters whose rows are shown: a refresh of them that fails keeps the rows.
  const shownView = useRef<string | null>(null);
  const fetchTeams = useCallback(async () => {
    const isStale = beginRequest();
    const view = JSON.stringify([page, limit, searchQuery, filters]);
    setLoading(true);
    setError(null);
    try {
      const params: Parameters<typeof TeamsApi.listTeams>[0] = {
        page,
        limit,
        search: searchQuery || undefined,
      };
      if (filters.createdBy) {
        params.created_by = filters.createdBy;
      }
      // Created On date filter
      if (filters.createdAfter) {
        params.created_after = new Date(filters.createdAfter).getTime();
      }
      if (filters.createdBefore) {
        const d = new Date(filters.createdBefore);
        d.setHours(23, 59, 59, 999);
        params.created_before = d.getTime();
      }

      const result = await TeamsApi.listTeams(params);
      if (isStale()) return;
      setTeams(result.teams, result.totalCount);
      shownView.current = result.teams.length > 0 ? view : null;
    } catch (err: unknown) {
      if (isStale()) return;
      const message = getUserFacingErrorMessage(err, 'Failed to load teams');
      // Access was taken away: the rows go too, and a later failure does not bring them back.
      if (apiErrorStatus(err) === 403) shownView.current = null;
      if (shownView.current !== view) setError(message);
    } finally {
      if (!isStale()) setLoading(false);
    }
  }, [beginRequest, page, limit, searchQuery, filters, setTeams, setLoading, setError]);

  useEffect(() => {
    if (isProfileInitialized) {
      fetchTeams();
    }
  }, [fetchTeams, isProfileInitialized]);

  // ── URL ↔ Store panel sync (see docs/url-driven-panel-state.md) ──
  const pendingUrlRef = useRef<string | null>(null);
  const initialUrlProcessed = useRef(false);

  const buildUrlKey = useCallback(
    (panel: string | null, teamId: string | null, mode: string | null) =>
      `${panel ?? ''}|${teamId ?? ''}|${mode ?? ''}`,
    []
  );

  // URL → Store: read query params and open/close panels
  useEffect(() => {
    const panel = searchParams.get('panel');
    const teamId = searchParams.get('teamId');
    const mode = searchParams.get('mode');
    const urlKey = buildUrlKey(panel, teamId, mode);

    // Skip if this URL was set by our Store→URL sync
    if (pendingUrlRef.current === urlKey) {
      pendingUrlRef.current = null;
      return;
    }

    const store = useTeamsStore.getState();

    if (panel === 'create') {
      if (!store.isCreatePanelOpen) openCreatePanel();
      initialUrlProcessed.current = true;
      return;
    }

    if (panel === 'detail' && teamId) {
      const alreadyShowing =
        store.isDetailPanelOpen && store.detailTeam?.id === teamId;

      if (alreadyShowing) {
        if (mode === 'edit' && store.detailTeam?.canEdit && !store.isEditMode) enterEditMode();
        else if (mode !== 'edit' && store.isEditMode) exitEditMode();
        initialUrlProcessed.current = true;
      } else {
        const existing = store.teams.find((t) => t.id === teamId);
        if (existing) {
          openDetailPanel(existing);
          if (mode === 'edit') setTimeout(() => enterEditMode(), 0);
          initialUrlProcessed.current = true;
        } else if (!store.isLoading) {
          TeamsApi.getTeam(teamId)
            .then((team) => {
              openDetailPanel(team);
              if (mode === 'edit') setTimeout(() => enterEditMode(), 0);
              initialUrlProcessed.current = true;
            })
            .catch(() => {
              initialUrlProcessed.current = true;
              pendingUrlRef.current = buildUrlKey(null, null, null);
              router.replace('/workspace/teams/');
            });
        }
      }
      return;
    }

    // No panel param — close any open panels (only after first load)
    if (initialUrlProcessed.current) {
      if (store.isCreatePanelOpen) closeCreatePanel();
      if (store.isDetailPanelOpen) closeDetailPanel();
    }
    initialUrlProcessed.current = true;
  }, [searchParams]);

  // Team resolver: retry opening the panel once teams finish loading
  useEffect(() => {
    if (isLoading || teams.length === 0) return;

    const panel = searchParams.get('panel');
    const teamId = searchParams.get('teamId');
    const mode = searchParams.get('mode');
    const clearingPanelUrl = pendingUrlRef.current === buildUrlKey(null, null, null);

    // When closing detail/create panels, Store->URL sync briefly leaves stale
    // query params in place while router.replace is in flight. Skip resolver
    // work during that transition to avoid re-fetching a just-deleted team.
    if (clearingPanelUrl || panel !== 'detail' || !teamId) return;
    const store = useTeamsStore.getState();
    if (store.isDetailPanelOpen && store.detailTeam?.id === teamId) return;

    const existing = teams.find((t) => t.id === teamId);
    if (existing) {
      openDetailPanel(existing);
      if (mode === 'edit' && existing.canEdit) setTimeout(() => enterEditMode(), 0);
      initialUrlProcessed.current = true;
    } else {
      TeamsApi.getTeam(teamId)
        .then((team) => {
          openDetailPanel(team);
          if (mode === 'edit' && team.canEdit) setTimeout(() => enterEditMode(), 0);
          initialUrlProcessed.current = true;
        })
        .catch(() => {
          initialUrlProcessed.current = true;
          pendingUrlRef.current = buildUrlKey(null, null, null);
          router.replace('/workspace/teams/');
        });
    }
  }, [teams, isLoading, searchParams, buildUrlKey, router]);

  // Store → URL: when store panel state changes, update the URL
  useEffect(() => {
    if (!initialUrlProcessed.current) return;

    let targetPanel: string | null = null;
    let targetTeamId: string | null = null;
    let targetMode: string | null = null;

    if (isCreatePanelOpen) {
      targetPanel = 'create';
    } else if (isDetailPanelOpen && detailTeam) {
      targetPanel = 'detail';
      targetTeamId = detailTeam.id;
      if (isEditMode) targetMode = 'edit';
    }

    const currentPanel = searchParams.get('panel');
    const currentTeamId = searchParams.get('teamId');
    const currentMode = searchParams.get('mode');

    if (
      targetPanel !== currentPanel ||
      targetTeamId !== currentTeamId ||
      targetMode !== currentMode
    ) {
      pendingUrlRef.current = buildUrlKey(targetPanel, targetTeamId, targetMode);

      const params = new URLSearchParams();
      if (targetPanel) params.set('panel', targetPanel);
      if (targetTeamId) params.set('teamId', targetTeamId);
      if (targetMode) params.set('mode', targetMode);

      const query = params.toString();
      router.replace(query ? `/workspace/teams/?${query}` : '/workspace/teams/');
    }
  }, [isCreatePanelOpen, isDetailPanelOpen, isEditMode, detailTeam, searchParams, router, buildUrlKey]);

  // ── URL-based panel navigation helpers ──
  const navigateToCreatePanel = useCallback(() => {
    router.push('/workspace/teams/?panel=create');
  }, [router]);

  const navigateToDetailPanel = useCallback(
    (team: Team) => {
      router.push(`/workspace/teams/?panel=detail&teamId=${team.id}`);
    },
    [router]
  );

  // ── Filter chips with translated labels ──
  const filterChips = useMemo<FilterChipConfig[]>(
    () =>
      TEAMS_FILTER_CHIPS.map((chip) => ({
        ...chip,
        label: t(`workspace.filters.${chip.key}`) || chip.label,
      })),
    [t]
  );

  // ── Render individual filter components ──
  const renderFilter = useCallback(
    (filter: FilterChipConfig) => {
      switch (filter.key) {
        case 'createdBy':
          return (
            <FilterDropdown
              label={filter.label}
              icon={filter.icon}
              options={userFilter.options}
              selectedValues={filters.createdBy ? [filters.createdBy] : []}
              onSelectionChange={(values) =>
                setFilters({ createdBy: values[0] ?? undefined })
              }
              selectionMode="single"
              searchable
              onSearch={userFilter.onSearch}
              onLoadMore={userFilter.onLoadMore}
              isLoadingMore={userFilter.isLoading}
              hasMore={userFilter.hasMore}
            />
          );
        case 'createdOn':
          return (
            <DateRangePicker
              label={filter.label}
              icon={filter.icon}
              startDate={filters.createdAfter}
              endDate={filters.createdBefore}
              dateType={filters.createdDateType}
              onApply={(startDate, endDate, dateType) =>
                setFilters({
                  createdAfter: dateType === 'before' ? undefined : startDate,
                  createdBefore: dateType === 'after' ? undefined
                    : dateType === 'on' ? startDate
                    : endDate || startDate,
                  createdDateType: dateType,
                })
              }
              onClear={() =>
                setFilters({
                  createdAfter: undefined,
                  createdBefore: undefined,
                  createdDateType: undefined,
                })
              }
              defaultDateType="between"
            />
          );
        default:
          return null;
      }
    },
    [filters, setFilters, userFilter]
  );

  // Filtering and pagination are server-side; use teams directly
  const paginatedTeams = teams;
  const effectiveTotalCount = totalCount;

  // ── Column definitions ──────────────────

  const columns = useMemo<ColumnConfig<Team>[]>(
    () => [
      {
        key: 'name',
        label: t('workspace.teams.columns.name'),
        width: '20%',
        minWidth: '160px',
        render: (team) => (
          <AvatarCell name={team.name} />
        ),
      },
      {
        key: 'description',
        label: t('workspace.teams.columns.description'),
        minWidth: '180px',
        render: (team) => (
          <Text
            size="2"
            style={{
              color: 'var(--slate-11)',
              whiteSpace: 'nowrap',
              overflow: 'hidden',
              textOverflow: 'ellipsis',
            }}
          >
            {team.description || '—'}
          </Text>
        ),
      },
      {
        key: 'members',
        label: t('workspace.teams.columns.users'),
        width: '80px',
        render: (team) => (
          <Badge variant="soft" color="gray" size="1">
            {team.memberCount ?? team.members?.length ?? 0}
          </Badge>
        ),
      },
      {
        key: 'createdBy',
        hideOnMobile: true,
        label: t('workspace.teams.columns.createdBy'),
        width: '20%',
        minWidth: '180px',
        render: (team) => {
          const creator = team.createdByUser;
          if (!creator) {
            return <Text size="2" style={{ color: 'var(--slate-11)' }}>—</Text>;
          }
          const currentUserId = (profile?.userId ?? currentUser?.id ?? '').trim();
          return (
            <AvatarCell
              name={creator.name || creator.email || 'Unknown User'}
              email={creator.email}
              isSelf={Boolean(currentUserId && creator.userId === currentUserId)}
              profilePicture={creator.profilePicture ?? undefined}
            />
          );
        },
      },
      {
        key: 'createdOn',
        hideOnMobile: true,
        label: t('workspace.teams.columns.createdOn'),
        width: '140px',
        render: (team) => (
          <Text size="2" style={{ color: 'var(--slate-11)' }}>
            {team.createdAtTimestamp ? formatDate(team.createdAtTimestamp) : '—'}
          </Text>
        ),
      },
    ],
    [t, currentUser, profile]
  );

  // ── Row actions ────────────
  const [teamPendingDelete, setTeamPendingDelete] = useState<Team | null>(null);
  const [isDeletingTeam, setIsDeletingTeam] = useState(false);

  const renderRowActions = useCallback(
    (team: Team) => {
      const actions: (RowAction | false)[] = [
        {
          icon: 'groups',
          label: t('workspace.teams.actions.viewTeam'),
          onClick: () => {
            navigateToDetailPanel(team);
          },
        },
        team.canDelete && team.id !== `all_${team.orgId}` && {
          icon: 'delete',
          label: t('workspace.teams.actions.delete'),
          variant: 'danger' as const,
          separatorBefore: true,
          onClick: () => setTeamPendingDelete(team),
        },
      ];
      return <EntityRowActionMenu actions={actions} />;
    },
    [t, navigateToDetailPanel]
  );

  const handleConfirmDeleteTeam = useCallback(async () => {
    if (!teamPendingDelete) return;
    setIsDeletingTeam(true);
    try {
      await TeamsApi.deleteTeam(teamPendingDelete.id);
      addToast({
        variant: 'success',
        title: t('workspace.teams.actions.deleteSuccess', 'Team deleted'),
        duration: 3000,
      });
      setTeamPendingDelete(null);
      fetchTeams();
    } catch (error) {
      toastApiFailure(error, t('workspace.teams.actions.deleteError', 'Failed to delete team'));
    } finally {
      setIsDeletingTeam(false);
    }
  }, [teamPendingDelete, fetchTeams, addToast, t]);

  // ── Empty state ──
  const hasActiveFilters = !!(
    searchQuery.trim() ||
    filters.createdBy ||
    filters.createdAfter ||
    filters.createdBefore
  );
  const loadFailed = !isLoading && Boolean(error);
  const isEmpty = !isLoading && !loadFailed && teams.length === 0 && !hasActiveFilters;
  const isEmptyFiltered = !isLoading && teams.length === 0 && hasActiveFilters;

  // Guard: don't render until profile is resolved
  if (!isProfileInitialized) {
    return null;
  }

  // ── Render ──────────────────────────────

  return (
    <Flex
      direction="column"
      style={{
        height: '100%',
        width: '100%',
        paddingInline: pagePaddingX(40),
        // Same gap below the table frame as above the page title
        paddingBottom: PAGE_PADDING_TOP,
        boxSizing: 'border-box',
      }}
    >
      {/* Header */}
      <EntityPageHeader
        title={t('workspace.teams.title')}
        subtitle={t('workspace.teams.subtitle')}
        searchPlaceholder={t('workspace.teams.searchPlaceholder')}
        searchValue={searchQuery}
        onSearchChange={setSearchQuery}
        ctaLabel={t('workspace.teams.createTeam')}
        ctaIcon="groups"
        onCtaClick={navigateToCreatePanel}
      />

      {/* Content */}
      <Flex
        direction="column"
        style={{
          flex: 1,
          overflow: 'hidden',
        }}
      >
        {isEmpty && !isEmptyFiltered ? (
          <EntityEmptyState
            icon="groups"
            title={t('workspace.teams.emptyTitle')}
            description={t('workspace.teams.emptyDescription')}
            ctaLabel={t('workspace.teams.createTeam')}
            ctaIcon="groups"
            onCtaClick={navigateToCreatePanel}
          />
        ) : (
          <Flex
            direction="column"
            style={{
              flex: 1,
              overflow: 'hidden',
              border: '1px solid var(--olive-3)',
              borderRadius: 'var(--radius-1)',
              backgroundColor: 'var(--olive-1)',
            }}
          >
            {/* Filter bar */}
            <EntityFilterBar filters={filterChips} renderFilter={renderFilter} />

            {loadFailed ? (
              <LoadFailed onRetry={() => void fetchTeams()} />
            ) : isEmptyFiltered ? (
              <Flex
                direction="column"
                align="center"
                justify="center"
                gap="2"
                style={{ flex: 1, padding: 'var(--space-6)' }}
              >
                <MaterialIcon name="filter_list_off" size={32} color="var(--slate-11)" />
                <Text size="2" weight="medium" style={{ color: 'var(--slate-11)' }}>
                  {t('workspace.teams.noFilterResults', 'No teams match the applied filters')}
                </Text>
                <Text size="1" style={{ color: 'var(--slate-11)' }}>
                  {t('workspace.teams.noFilterResultsHint', 'Try adjusting or clearing the filters above')}
                </Text>
              </Flex>
            ) : (
              <>
                {/* Data table */}
                <EntityDataTable<Team>
                  columns={columns}
                  data={paginatedTeams}
                  getItemId={(team) => team.id}
                  selectedIds={selectedTeams}
                  onSelectionChange={setSelectedTeams}
                  renderRowActions={renderRowActions}
                  isLoading={isLoading}
                  onRowClick={(team) => navigateToDetailPanel(team)}
                  ariaLabel={t('workspace.teams.title')}
                />

                {/* Pagination */}
                <EntityPagination
                  page={page}
                  limit={limit}
                  totalCount={effectiveTotalCount}
                  onPageChange={setPage}
                  onLimitChange={setLimit}
                />
              </>
            )}
          </Flex>
        )}
      </Flex>

      {/* ── Panels ── */}
      <CreateTeamSidebar onCreateSuccess={fetchTeams} />
      <TeamDetailSidebar onUpdateSuccess={fetchTeams} />

      <ConfirmationDialog
        open={!!teamPendingDelete}
        onOpenChange={(open) => {
          if (!open && !isDeletingTeam) setTeamPendingDelete(null);
        }}
        title={t('workspace.teams.actions.deleteConfirmTitle', 'Delete team?')}
        message={t('workspace.teams.actions.deleteConfirmMessage', {
          name: teamPendingDelete?.name ?? '',
          defaultValue:
            '"{{name}}" will be deleted and its members will lose access shared through it. This can\'t be undone.',
        })}
        confirmLabel={t('workspace.teams.actions.deleteConfirmButton', 'Delete team')}
        cancelLabel={t('common.cancel', 'Cancel')}
        confirmVariant="danger"
        isLoading={isDeletingTeam}
        confirmLoadingLabel={t('workspace.teams.actions.deleting', 'Deleting…')}
        onConfirm={() => void handleConfirmDeleteTeam()}
      />
    </Flex>
  );
}

export default function TeamsPage() {
  return (
    <Suspense>
      <TeamsPageContent />
    </Suspense>
  );
}
