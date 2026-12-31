'use client';

import React, { useEffect, useMemo, useCallback, useRef, useState, Suspense } from 'react';
import { useSetupRequiredStore } from '@/lib/store/setup-required-store';
import { keepHeldQuestion } from '@/app/(main)/chat/utils/queued-send';
import { pagePaddingX } from '@/app/components/ui/responsive';
import { useSearchParams, useRouter } from 'next/navigation';
import { Box, Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { useAuthStore, useMemberAccountActions, UsersPageHeaderActions } from '@/config';
import { useToastStore } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import { apiErrorStatus } from '@/lib/api/caught-api-error';
import { asSentence } from '@/lib/api/error-description';
import { useNewestRequest } from '@/lib/hooks/use-newest-request';
import { resolveOpener } from '@/lib/hooks/use-focus-return';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import { formatDate } from '@/lib/utils/formatters';
import { FilterDropdown, DateRangePicker } from '@/app/components/ui';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import {
  EntityPageHeader,
  EntityFilterBar,
  EntityDataTable,
  EntityPagination,
  EntityRowActionMenu,
  EntityBulkActionBar,
  AvatarCell,
  StatusBadge,
  ConfirmationDialog,
  DestructiveTypedConfirmationDialog,
} from '../components';
import type { BulkAction } from '../components';
import type { ColumnConfig } from '../components';
import { isOwnerHandoverRefusal } from '../components/owner-handover';
import type { FilterChipConfig } from '../components/entity-filter-bar';
import type { RowAction } from '../components/entity-row-action-menu';
import { USER_ROLES, INVITE_ROLE_OPTIONS, userRoleLabel } from '../constants';
import { useUsersStore } from './store';
import { UsersApi, type BulkResult } from './api';
import { describeBulkFailures } from './bulk-failures';
import { useChangeRole } from './use-change-role';
import { SmtpApi } from '../mail/api';
import type { User, UsersFilter } from './types';
import { dateFilterToRange } from './date-filter';
import { InviteUsersSidebar, UserProfileSidebar } from './components';
import { RemoveUserDialog, removedUserDescription } from './components/remove-user-dialog';
import {
  DeactivateUserDialog,
  userStatus,
  type AccountSwitch,
} from './components/deactivate-user-dialog';
import { LoadFailed } from '@/app/(main)/workspace/components/load-failed';
import { PAGE_PADDING_TOP } from '@/app/(main)/workspace/components/settings-page-container';

// ========================================
// Constants
// ========================================

const USERS_FILTER_CHIPS: FilterChipConfig[] = [
  // { key: 'role', label: 'Role', icon: 'person' },
  // Groups are an Enterprise Edition feature — hide the filter in OSS.
  // { key: 'group', label: 'Group', icon: 'group' },
  { key: 'status', label: 'Status', icon: 'radio_button_checked' },
  { key: 'lastActive', label: 'Last Active', icon: 'schedule' },
  { key: 'dateJoined', label: 'Date Joined', icon: 'calendar_today' },
];

const ROLE_OPTIONS = [
  { value: USER_ROLES.ADMIN, label: 'Admin', icon: 'admin_panel_settings' },
  { value: USER_ROLES.MEMBER, label: 'Member', icon: 'person' },
];

const STATUS_OPTIONS = [
  { value: 'Active', label: 'Active', icon: 'check_circle', iconColor: 'var(--accent-11)' },
  { value: 'Pending', label: 'Pending', icon: 'schedule', iconColor: 'var(--amber-11)' },
  { value: 'Blocked', label: 'Blocked', icon: 'block', iconColor: 'var(--red-11)' },
  { value: 'Deactivated', label: 'Deactivated', icon: 'person_off', iconColor: 'var(--slate-11)' },
];

// ========================================
// Page Component
// ========================================

/** The list a bulk action's selection belongs to: page, page size, search and filters. */
type BulkListView = readonly unknown[];

function currentBulkListView(): BulkListView {
  const { page, limit, searchQuery, filters } = useUsersStore.getState();
  return [page, limit, searchQuery, filters];
}

function isSameBulkListView(a: BulkListView, b: BulkListView): boolean {
  return a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
}

function UsersPageContent() {
  const { t } = useTranslation();
  const currentUser = useAuthStore((s) => s.user);
  const addToast = useToastStore((s) => s.addToast);
  const router = useRouter();
  const searchParams = useSearchParams();
  const isAdmin = useUserStore(selectIsAdmin);
  const isProfileInitialized = useUserStore(selectIsProfileInitialized);
  const memberActions = useMemberAccountActions(isAdmin);

  // Remove user confirmation state
  const [removeTarget, setRemoveTarget] = useState<User | null>(null);
  const [isRemoving, setIsRemoving] = useState(false);
  // OAuth apps the person to remove created; null until known, or when it could not be read.
  const [removeTargetAppCount, setRemoveTargetAppCount] = useState<number | null>(null);
  const [cancelInviteTarget, setCancelInviteTarget] = useState<User | null>(null);
  const [isCancellingInvite, setIsCancellingInvite] = useState(false);
  const [unblockTarget, setUnblockTarget] = useState<User | null>(null);
  const [accountSwitch, setAccountSwitch] = useState<{ user: User; action: AccountSwitch } | null>(null);
  const [isSwitchingAccount, setIsSwitchingAccount] = useState(false);
  const [isUnblocking, setIsUnblocking] = useState(false);
  const [roleChangeTarget, setRoleChangeTarget] = useState<{
    user: User;
    newRole: string;
  } | null>(null);
  const [isChangingRole, setIsChangingRole] = useState(false);

  // SMTP is required to send invite emails — the invite APIs 500 without it.
  // `null` = not yet checked; block new invite sends until status is known.
  const [isSmtpConfigured, setIsSmtpConfigured] = useState<boolean | null>(null);
  const smtpCheck = useRef(0);
  const smtpLocked = useRef(false);
  const checkSmtp = useCallback(async () => {
    const check = ++smtpCheck.current;
    let unknown = false;
    let locked = false;
    const configured = await SmtpApi.isConfigured(
      () => {
        unknown = true;
      },
      () => {
        locked = true;
      },
    );
    // A check that failed is not "no email": it stays unknown, and no setup card is offered.
    const status = unknown ? null : configured;
    // An older check that answers late must not undo a newer one.
    if (check === smtpCheck.current) {
      setIsSmtpConfigured(status);
      smtpLocked.current = locked;
    }
    return status;
  }, []);
  useEffect(() => {
    void checkSmtp();
  }, [checkSmtp]);
  // The email check can answer after the admin has gone to another page: nothing opens then.
  const onPage = useRef(true);
  useEffect(() => {
    onPage.current = true;
    return () => {
      onPage.current = false;
    };
  }, []);
  const askForEmailSetup = () => {
    const { held, show } = useSetupRequiredStore.getState();
    if (held) keepHeldQuestion(held);
    show(['smtp'], null, smtpLocked.current ? ['smtp'] : []);
  };

  const {
    users,
    selectedUsers,
    page,
    limit,
    totalCount,
    searchQuery,
    filters,
    isLoading,
    error,
    setUsers,
    setSelectedUsers,
    setPage,
    setLimit,
    setSearchQuery,
    setFilters,
    setLoading,
    setError,
    openInvitePanel,
    closeInvitePanel,
    isInvitePanelOpen,
    isProfilePanelOpen,
    openProfilePanel,
    closeProfilePanel,
  } = useUsersStore();

  // Capture userId from initial URL load so we can restore the profile panel
  // after fetchUsers completes (users list is empty on first render).
  // undefined = not yet read, string = pending restore, null = resolved
  const pendingProfileUserIdRef = useRef<string | null | undefined>(undefined);
  useEffect(() => {
    const panel = searchParams.get('panel');
    const userId = searchParams.get('userId');
    pendingProfileUserIdRef.current = (panel === 'profile' && userId) ? userId : null;
  }, []);

  // ── Fetch users (server-paginated + server-filtered) ──────────────────
  const beginRequest = useNewestRequest();
  // The page, search and filters whose rows are shown: a refresh of them that fails keeps the rows.
  const shownView = useRef<string | null>(null);
  const fetchUsers = useCallback(async () => {
    const isStale = beginRequest();
    const view = JSON.stringify([page, limit, searchQuery, filters]);
    setLoading(true);
    setError(null);
    try {
      // Build server-side filter params
      const params: Parameters<typeof UsersApi.fetchMergedUsers>[0] = {
        page,
        limit,
        search: searchQuery || undefined,
      };
      // Status filter → hasLoggedIn, isBlocked and isDisabled flags
      if (filters.statuses?.length) {
        const selected = new Set(filters.statuses);
        const hasActive = selected.has('Active');
        const hasPending = selected.has('Pending');
        const hasBlocked = selected.has('Blocked');

        // Deactivated comes before the other statuses, as in the table: with it, either
        // matches (OR logic in backend); without it, deactivated people are left out.
        const hasDeactivated = selected.has('Deactivated');
        if (!(hasActive && hasPending && hasBlocked && hasDeactivated)) {
          params.isDisabled = hasDeactivated ? 'true' : 'false';
        }

        if (!(hasActive && hasPending && hasBlocked)) {
          // Active xor Pending => filter by login state; both => include both.
          if (hasActive !== hasPending) {
            params.hasLoggedIn = hasActive ? 'true' : 'false';
          }
          // If blocked is selected, include blocked users (OR logic in backend);
          // otherwise constrain to non-blocked when any non-blocked status is selected.
          if (hasBlocked) {
            params.isBlocked = 'true';
          } else if (hasActive || hasPending) {
            params.isBlocked = 'false';
          }
        }
      }
      // Group filter → comma-separated group IDs
      if (filters.groups?.length) {
        params.groupIds = filters.groups.join(',');
      }
      // Date filters are applied by the server so the total and the pages match
      const lastActive = dateFilterToRange(
        filters.lastActiveAfter,
        filters.lastActiveBefore,
        filters.lastActiveDateType
      );
      params.lastActiveFrom = lastActive.from;
      params.lastActiveTo = lastActive.to;
      const joined = dateFilterToRange(
        filters.dateJoinedAfter,
        filters.dateJoinedBefore,
        filters.dateJoinedDateType
      );
      params.joinedFrom = joined.from;
      params.joinedTo = joined.to;

      const result = await UsersApi.fetchMergedUsers(params);
      if (isStale()) return;
      // The last person of the last page is gone: show the page that is last now.
      const lastPage = Math.ceil(result.totalCount / limit);
      if (result.users.length === 0 && lastPage > 0 && page > lastPage) {
        setPage(lastPage);
        return;
      }
      setUsers(result.users, result.totalCount);
      shownView.current = result.users.length > 0 ? view : null;

      // Restore profile panel when navigating directly to ?panel=profile&userId=xxx
      const pendingId = pendingProfileUserIdRef.current;
      if (pendingId) {
        // Not on this page (the list holds 25, or a search left from before narrows it): look the person up.
        const match = result.users.find((u) => u.userId === pendingId) ?? (await UsersApi.findListedUser(pendingId));
        // While it was looked up, a newer list request may own the restoring, or another panel been chosen: then
        // this one opens nothing (a newer request still restores while the address names the person).
        if (isStale() || pendingProfileUserIdRef.current !== pendingId) return;
        const panels = useUsersStore.getState();
        const chosen = panels.isInvitePanelOpen || (panels.isProfilePanelOpen && panels.profileUser?.userId !== pendingId);
        if (match && !chosen) openProfilePanel(match);
        else if (!match) {
          addToast({
            variant: 'error',
            title: t('workspace.users.profile.notFound'),
            description: t('workspace.users.profile.notFoundDescription'),
          });
        }
        // Always clear so subsequent fetches don't re-open
        pendingProfileUserIdRef.current = null;
      }
    } catch (err: unknown) {
      if (isStale()) return;
      const message = getUserFacingErrorMessage(err, 'Failed to load users');
      // Access was taken away: the rows go too, and a later failure does not bring them back.
      if (apiErrorStatus(err) === 403) shownView.current = null;
      if (shownView.current !== view) setError(message);
    } finally {
      if (!isStale()) setLoading(false);
    }
  }, [beginRequest, page, limit, searchQuery, filters, setUsers, setPage, setLoading, setError, openProfilePanel, addToast, t]);

  // A bulk action asks for a refresh when it ends rather than calling the
  // `fetchUsers` of the render it started in: that one would load the page it
  // started on, over the page (or search, filters) the user has moved to.
  const [refreshRequests, setRefreshRequests] = useState(0);
  const refreshCurrentView = useCallback(() => setRefreshRequests((n) => n + 1), []);

  useEffect(() => {
    fetchUsers();
  }, [fetchUsers, refreshRequests]);

  // A removed person's row takes the focus with it once the list is read again: the table's first row gets it.
  const rowsLeaving = useRef(false);
  const tableRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!rowsLeaving.current || isLoading) return;
    rowsLeaving.current = false;
    if (document.activeElement === document.body) {
      tableRef.current?.querySelector<HTMLElement>('[role="row"][tabindex="0"], [role="listitem"]')?.focus();
    }
  }, [users, isLoading]);

  // ── URL ↔ Store panel sync ──────────────────────────────────────────
  // Same pattern as groups page — see docs/url-driven-panel-state.md
  const pendingUrlRef = useRef<string | null>(null);
  const initialUrlProcessed = useRef(false);

  // URL → Store
  useEffect(() => {
    const panel = searchParams.get('panel');
    const urlKey = panel ?? '';
    // A profile still being restored from the address is no longer wanted once the address names another panel.
    const restoring = pendingProfileUserIdRef.current;
    if (restoring && (panel !== 'profile' || searchParams.get('userId') !== restoring)) {
      pendingProfileUserIdRef.current = null;
    }

    if (pendingUrlRef.current === urlKey) {
      pendingUrlRef.current = null;
      return;
    }

    const store = useUsersStore.getState();

    if (panel === 'invite') {
      if (!store.isInvitePanelOpen) openInvitePanel();
      if (store.isProfilePanelOpen) closeProfilePanel();
    } else if (panel === 'profile') {
      if (store.isInvitePanelOpen) closeInvitePanel();
      // Restore profile panel from URL if we have users loaded and a userId param
      const userId = searchParams.get('userId');
      if (userId && !store.isProfilePanelOpen) {
        const allUsers = useUsersStore.getState().users;
        const match = allUsers.find((u) => u.userId === userId);
        if (match) openProfilePanel(match);
      }
    } else if (initialUrlProcessed.current) {
      if (store.isInvitePanelOpen) closeInvitePanel();
      if (store.isProfilePanelOpen) closeProfilePanel();
    }

    initialUrlProcessed.current = true;
  }, [searchParams]);

  // Store → URL
  useEffect(() => {
    if (!initialUrlProcessed.current) return;

    const profileUser = useUsersStore.getState().profileUser;
    const targetPanel = isInvitePanelOpen ? 'invite' : isProfilePanelOpen ? 'profile' : null;

    // Build the full URL key (panel + userId for profile)
    const targetUrl = targetPanel === 'profile' && profileUser
      ? `/workspace/users/?panel=profile&userId=${profileUser.userId}`
      : targetPanel
        ? `/workspace/users/?panel=${targetPanel}`
        : '/workspace/users/';

    const currentUrl = window.location.pathname + window.location.search;

    if (targetUrl !== currentUrl) {
      // Don't redirect away from a profile URL while waiting for users to load
      // (pendingProfileUserIdRef being non-null means restoration is in flight)
      if (pendingProfileUserIdRef.current) return;
      pendingUrlRef.current = targetPanel ?? '';
      router.replace(targetUrl);
    }
  }, [isInvitePanelOpen, isProfilePanelOpen, searchParams, router]);

  // ── URL-based panel navigation helpers ──
  const navigateToInvitePanel = useCallback(() => {
    router.push('/workspace/users/?panel=invite');
  }, [router]);

  // The address as it is now, for a check that answers after the person chose something else.
  const addressNow = useRef(searchParams.toString());
  useEffect(() => {
    addressNow.current = searchParams.toString();
  }, [searchParams]);
  // Still unknown (not answered yet, or the check failed): ask again rather than leave the button dead.
  const onInviteClick = async () => {
    const pressedAt = addressNow.current;
    const configured = isSmtpConfigured || (await checkSmtp());
    if (!onPage.current) return;
    if (configured) {
      // Email is set. An invitation also needs an embedding model: a member cannot add one, and would be stuck.
      const ready = await UsersApi.isInviteReady();
      // A profile opened meanwhile changed the address: its panel stays.
      if (ready && onPage.current && addressNow.current === pressedAt) navigateToInvitePanel();
    } else if (configured === false) askForEmailSetup();
    else addToast({ variant: 'error', title: t('common.errorOccurred') });
  };

  const navigateToProfilePanel = useCallback(
    (user: User) => {
      router.push(`/workspace/users/?panel=profile&userId=${user.userId}`);
    },
    [router]
  );

  // ── Filter chips with translated labels ──
  const filterChips = useMemo<FilterChipConfig[]>(
    () =>
      USERS_FILTER_CHIPS.map((chip) => ({
        ...chip,
        label: t(`workspace.filters.${chip.key}`) || chip.label,
      })),
    [t]
  );

  // ── Render individual filter components ──
  const renderFilter = useCallback(
    (filter: FilterChipConfig) => {
      switch (filter.key) {
        // case 'role':
        //   return (
        //     <FilterDropdown
        //       label={filter.label}
        //       icon={filter.icon}
        //       options={ROLE_OPTIONS}
        //       selectedValues={filters.roles || []}
        //       onSelectionChange={(values) => setFilters({ roles: values })}
        //     />
        //   );
        case 'status':
          return (
            <FilterDropdown
              label={filter.label}
              icon={filter.icon}
              options={STATUS_OPTIONS.map((o) => ({ ...o, label: t(`workspace.users.statuses.${o.value.toLowerCase()}`) }))}
              selectedValues={filters.statuses || []}
              onSelectionChange={(values) =>
                setFilters({ statuses: values as UsersFilter['statuses'] })
              }
            />
          );
        case 'lastActive':
          return (
            <DateRangePicker
              label={filter.label}
              icon={filter.icon}
              startDate={filters.lastActiveAfter}
              endDate={filters.lastActiveBefore}
              dateType={filters.lastActiveDateType}
              onApply={(startDate, endDate, dateType) =>
                setFilters({
                  lastActiveAfter: dateType === 'before' ? undefined : startDate,
                  lastActiveBefore: dateType === 'after' ? undefined
                    : dateType === 'on' ? startDate
                    : endDate || startDate,
                  lastActiveDateType: dateType,
                })
              }
              onClear={() =>
                setFilters({
                  lastActiveAfter: undefined,
                  lastActiveBefore: undefined,
                  lastActiveDateType: undefined,
                })
              }
              defaultDateType="between"
            />
          );
        case 'dateJoined':
          return (
            <DateRangePicker
              label={filter.label}
              icon={filter.icon}
              startDate={filters.dateJoinedAfter}
              endDate={filters.dateJoinedBefore}
              dateType={filters.dateJoinedDateType}
              onApply={(startDate, endDate, dateType) =>
                setFilters({
                  dateJoinedAfter: dateType === 'before' ? undefined : startDate,
                  dateJoinedBefore: dateType === 'after' ? undefined
                    : dateType === 'on' ? startDate
                    : endDate || startDate,
                  dateJoinedDateType: dateType,
                })
              }
              onClear={() =>
                setFilters({
                  dateJoinedAfter: undefined,
                  dateJoinedBefore: undefined,
                  dateJoinedDateType: undefined,
                })
              }
              defaultDateType="between"
            />
          );
        default:
          return null;
      }
    },
    [filters, setFilters, t]
  );

  // All filters are applied by the server, which returns the requested page
  const paginatedUsers = users;
  const effectiveTotalCount = totalCount;

  const hasActiveFilters = !!(
    searchQuery.trim() ||
    filters.statuses?.length ||
    filters.groups?.length ||
    filters.lastActiveAfter ||
    filters.lastActiveBefore ||
    filters.dateJoinedAfter ||
    filters.dateJoinedBefore
  );
  const isEmptyFiltered = !isLoading && paginatedUsers.length === 0 && hasActiveFilters;

  // ── Bulk action logic ─────────────────────────────────────────
  const selectedUsersList = useMemo(
    () => paginatedUsers.filter((u) => selectedUsers.has(u.id)),
    [paginatedUsers, selectedUsers]
  );

  /** True when every selected user is a pending invite */
  const allSelectedArePending = useMemo(
    () =>
      selectedUsersList.length > 0 &&
      selectedUsersList.every((u) => userStatus(u) === 'Pending'),
    [selectedUsersList]
  );

  /**
   * One toast for a bulk action. When some items failed it is the error toast:
   * how many went through, then who failed and the server's reason, grouped by
   * reason. A success toast first would be replaced at once (one toast shows
   * at a time). The people who failed stay selected, so a retry is one click.
   * When the user moved to another page (or changed the search, filters or page
   * size) while the action ran, the selection they made there is left alone:
   * the failed people are not on that page.
   */
  const reportBulkResult = useCallback(
    (
      batch: User[],
      startedOn: BulkListView,
      { succeeded, failed }: BulkResult,
      keys: { success: string; failure: string }
    ) => {
      // Nothing went through and nothing to report (every call was cancelled or
      // the session ended): no "0 users removed", and the selection stays.
      if (succeeded === 0 && failed.length === 0) return;
      const sameView = isSameBulkListView(startedOn, currentBulkListView());
      const successLine = t(keys.success, { count: succeeded });
      if (failed.length === 0) {
        addToast({ variant: 'success', title: successLine, duration: 3000 });
        if (sameView) setSelectedUsers(new Set());
        return;
      }
      const byUserId = new Map(batch.map((u) => [u.userId, u]));
      const failures = describeBulkFailures(
        failed,
        (id) => byUserId.get(id)?.name || byUserId.get(id)?.email || id,
        t
      );
      addToast({
        variant: 'error',
        title: t(keys.failure, { count: failed.length }),
        description: succeeded > 0 ? `${asSentence(successLine)} ${failures}` : failures,
        duration: 10000,
      });
      if (!sameView) return;
      setSelectedUsers(
        new Set(failed.map((f) => byUserId.get(f.id)?.id).filter((id): id is string => !!id))
      );
    },
    [addToast, t, setSelectedUsers]
  );

  const handleBulkRemove = useCallback(async () => {
    const batch = selectedUsersList;
    const startedOn = currentBulkListView();
    const result = await UsersApi.bulkRemoveUsers(batch.map((u) => u.userId));
    reportBulkResult(batch, startedOn, result, {
      success: 'workspace.users.bulk.removeSuccess',
      failure: 'workspace.users.bulk.removePartialError',
    });
    refreshCurrentView();
  }, [selectedUsersList, reportBulkResult, refreshCurrentView]);

  const handleBulkResendInvite = useCallback(async () => {
    // The batch and the list it came from are fixed now: the readiness answer may come after the page changed.
    const batch = selectedUsersList;
    const startedOn = currentBulkListView();
    // Asked once for the whole batch, so each person is not refused with the same card.
    if (!(await UsersApi.isInviteReady())) return;
    const result = await UsersApi.bulkResendInvites(batch.map((u) => u.userId));
    reportBulkResult(batch, startedOn, result, {
      success: 'workspace.users.bulk.resendSuccess',
      failure: 'workspace.users.bulk.resendPartialError',
    });
  }, [selectedUsersList, reportBulkResult]);

  const showDemoteAdminBeforeCancelToast = useCallback(() => {
    addToast({
      variant: 'info',
      title: t(
        'workspace.users.actions.demoteAdminBeforeRemoveTitle',
        'Cannot remove admin'
      ),
      description: t(
        'workspace.users.actions.demoteAdminBeforeRemove',
        'Demote the admin to member, then remove them.'
      ),
      duration: 5000,
    });
  }, [addToast, t]);

  const handleBulkCancelInvite = useCallback(async () => {
    const hasAdminInvite = selectedUsersList.some(
      (u) => (u.role || USER_ROLES.MEMBER) === USER_ROLES.ADMIN
    );
    if (hasAdminInvite) {
      showDemoteAdminBeforeCancelToast();
      return;
    }
    const batch = selectedUsersList;
    const startedOn = currentBulkListView();
    const result = await UsersApi.bulkCancelInvites(batch.map((u) => u.userId));
    reportBulkResult(batch, startedOn, result, {
      success: 'workspace.users.bulk.cancelSuccess',
      failure: 'workspace.users.bulk.cancelPartialError',
    });
    refreshCurrentView();
  }, [selectedUsersList, reportBulkResult, refreshCurrentView, showDemoteAdminBeforeCancelToast]);

  // Both take people out of the workspace, so the bar asks first, as the row menu does.
  const [bulkConfirm, setBulkConfirm] = useState({ open: false, action: 'remove', count: 0 });
  const [isBulkRunning, setIsBulkRunning] = useState(false);
  const runBulkConfirm = async () => {
    setIsBulkRunning(true);
    try {
      await (bulkConfirm.action === 'cancel' ? handleBulkCancelInvite() : handleBulkRemove());
      rowsLeaving.current = true;
    } finally {
      setIsBulkRunning(false);
      setBulkConfirm((asked) => ({ ...asked, open: false }));
    }
  };

  /** Bulk actions shown in the floating bar — varies by selection composition */
  const hasAdminSelected = useMemo(
    () => selectedUsersList.some((u) => u.role === 'Admin'),
    [selectedUsersList]
  );

  const bulkActions = useMemo<BulkAction[]>(() => {
    if (allSelectedArePending) {
      const actions: BulkAction[] = [
        {
          key: 'resend-invite',
          label: t('workspace.users.bulk.resendInvite'),
          icon: 'send',
          variant: 'default',
          onClick: handleBulkResendInvite,
        },
      ];
      if (isAdmin) {
        actions.push({
          key: 'cancel-invite',
          label: hasAdminSelected
            ? t(
                'workspace.users.bulk.adminInviteCantBeCancelled',
                'Admin invites cannot be cancelled'
              )
            : t('workspace.users.bulk.cancelInvite'),
          icon: hasAdminSelected ? 'block' : 'cancel_schedule_send',
          variant: 'danger',
          disabled: hasAdminSelected,
          onClick: () => setBulkConfirm({ open: true, action: 'cancel', count: selectedUsersList.length }),
        });
      }
      return actions;
    }

    if (!isAdmin) {
      return [];
    }

    // Mixed set or all active users
    return [
      {
        key: 'remove-from-workspace',
        label: hasAdminSelected
          ? t('workspace.users.bulk.adminCantBeRemoved', 'Admin users cannot be removed')
          : t('workspace.users.bulk.removeFromWorkspace', 'Remove from Workplace'),
        icon: hasAdminSelected ? 'block' : 'person_remove',
        variant: 'danger',
        disabled: hasAdminSelected,
        onClick: () => setBulkConfirm({ open: true, action: 'remove', count: selectedUsersList.length }),
      },
    ];
  }, [allSelectedArePending, hasAdminSelected, isAdmin, t, handleBulkResendInvite, selectedUsersList.length]);

  // ── Column definitions ──────────────────

  const columns = useMemo<ColumnConfig<User>[]>(
    () => [
      {
        key: 'user',
        label: t('workspace.users.columns.user'),
        minWidth: '220px',
        render: (user) => (
          <AvatarCell
            name={user.name || user.email || '—'}
            email={user.name ? user.email : undefined}
            isSelf={currentUser?.id === user.id || currentUser?.email === user.email}
            profilePicture={user.profilePicture}
          />
        ),
      },
      {
        key: 'role',
        label: t('workspace.users.columns.role'),
        width: '112px',
        render: (user) => (
          <Text size="2" style={{ color: 'var(--slate-12)' }}>
            {userRoleLabel(user.role, t)}
          </Text>
        ),
      },
      {
        key: 'status',
        label: t('workspace.users.columns.status'),
        width: '110px',
        render: (user) => (
          <StatusBadge status={userStatus(user)} />
        ),
      },
      {
        key: 'lastActive',
        hideOnMobile: true,
        label: t('workspace.users.columns.lastActive'),
        width: '130px',
        render: (user) => (
          <Text size="2" style={{ color: 'var(--slate-11)' }}>
            {/* An invitation nobody accepted has no activity or join date yet. */}
            {user.lastActiveTimestamp ? formatDate(user.lastActiveTimestamp) : '—'}
          </Text>
        ),
      },
      {
        key: 'dateJoined',
        hideOnMobile: true,
        label: t('workspace.users.columns.dateJoined'),
        width: '130px',
        render: (user) => (
          <Text size="2" style={{ color: 'var(--slate-11)' }}>
            {user.hasLoggedIn && user.createdAtTimestamp ? formatDate(user.createdAtTimestamp) : '—'}
          </Text>
        ),
      },
    ],
    [t, currentUser]
  );

  useEffect(() => {
    setRemoveTargetAppCount(null);
    const userId = removeTarget?.userId;
    if (!userId) return;
    let cancelled = false;
    UsersApi.countOAuthAppsCreatedBy(userId)
      .then((count) => {
        if (!cancelled) setRemoveTargetAppCount(count);
      })
      .catch(() => {
        // The warning is extra; the dialog still works without it.
      });
    return () => {
      cancelled = true;
    };
  }, [removeTarget]);

  // ── Row actions ────────────
  const handleRemoveUser = useCallback(async (workspace: string, deleteData: boolean) => {
    if (!removeTarget) return;
    setIsRemoving(true);
    try {
      await UsersApi.deleteUser(removeTarget.userId, { deleteData });
      addToast({
        variant: 'success',
        title: t('workspace.users.actions.removeSuccess'),
        description: removedUserDescription(t, removeTarget, workspace),
        duration: 3000,
      });
      rowsLeaving.current = true;
      setRemoveTarget(null);
      fetchUsers();
    } catch (error) {
      if (isOwnerHandoverRefusal(error)) {
        addToast({
          variant: 'error',
          title: t('workspace.users.actions.removeError'),
          description: t('workspace.users.actions.removeNoAdminForHandover'),
          duration: 8000,
        });
      } else {
        toastApiFailure(error, t('workspace.users.actions.removeError'));
      }
    } finally {
      setIsRemoving(false);
    }
  }, [removeTarget, fetchUsers, addToast, t]);

  const cancelOpener = useRef<HTMLElement | null>(null);
  const requestCancelInvite = useCallback(
    (user: User) => {
      const role = user.role || USER_ROLES.MEMBER;
      if (role === USER_ROLES.ADMIN) {
        showDemoteAdminBeforeCancelToast();
        return;
      }
      cancelOpener.current = resolveOpener(document.activeElement);
      setCancelInviteTarget(user);
    },
    [showDemoteAdminBeforeCancelToast]
  );

  const handleCancelInvite = useCallback(async () => {
    if (!cancelInviteTarget) return;
    const role = cancelInviteTarget.role || USER_ROLES.MEMBER;
    if (role === USER_ROLES.ADMIN) {
      setCancelInviteTarget(null);
      showDemoteAdminBeforeCancelToast();
      return;
    }
    setIsCancellingInvite(true);
    try {
      await UsersApi.deleteUser(cancelInviteTarget.userId);
      addToast({
        variant: 'success',
        title: t('workspace.users.actions.cancelInviteSuccess'),
        description: t('workspace.users.actions.cancelInviteSuccessDescription', {
          email: cancelInviteTarget.email || cancelInviteTarget.name || '',
        }),
        duration: 3000,
      });
      rowsLeaving.current = true;
      setCancelInviteTarget(null);
      fetchUsers();
    } catch (error) {
      toastApiFailure(error, t('workspace.users.actions.cancelInviteError'));
    } finally {
      setIsCancellingInvite(false);
    }
  }, [cancelInviteTarget, fetchUsers, addToast, t, showDemoteAdminBeforeCancelToast]);

  const handleConfirmUnblock = useCallback(async () => {
    if (!unblockTarget) return;
    setIsUnblocking(true);
    try {
      await UsersApi.unblockUser(unblockTarget.userId);
      addToast({
        variant: 'success',
        title: t('workspace.users.actions.unblockSuccess', 'User unblocked'),
        duration: 3000,
      });
      setUnblockTarget(null);
      fetchUsers();
    } catch (error) {
      toastApiFailure(error, t('workspace.users.actions.unblockError', 'Failed to unblock user'));
    } finally {
      setIsUnblocking(false);
    }
  }, [unblockTarget, addToast, t, fetchUsers]);

  const handleConfirmAccountSwitch = useCallback(async () => {
    if (!accountSwitch) return;
    const { user, action } = accountSwitch;
    const name = user.name || user.email;
    setIsSwitchingAccount(true);
    try {
      if (action === 'deactivate') await UsersApi.deactivateUser(user.userId);
      else await UsersApi.reactivateUser(user.userId);
      addToast({
        variant: 'success',
        title: t(`workspace.users.actions.${action}Success`),
        description: t(`workspace.users.actions.${action}SuccessDescription`, { name }),
        duration: 4000,
      });
      setAccountSwitch(null);
      void fetchUsers();
    } catch (error) {
      toastApiFailure(error, t(`workspace.users.actions.${action}Error`));
    } finally {
      setIsSwitchingAccount(false);
    }
  }, [accountSwitch, addToast, t, fetchUsers]);

  const unblockConfirmKeyword =
    unblockTarget?.name?.trim() || unblockTarget?.email || '';

  // ── Change Role handler ──
  const handleChangeRole = useChangeRole({ addToast, t, onChanged: fetchUsers });

  const requestChangeRole = useCallback((user: User, newRole: string) => {
    const currentRole = user.role || 'Member';
    if (newRole === currentRole) return;
    setRoleChangeTarget({ user, newRole });
  }, []);

  const handleConfirmChangeRole = useCallback(async () => {
    if (!roleChangeTarget) return;
    setIsChangingRole(true);
    try {
      await handleChangeRole(roleChangeTarget.user, roleChangeTarget.newRole);
      setRoleChangeTarget(null);
    } catch {
      // Error toast is already shown in handleChangeRole
    } finally {
      setIsChangingRole(false);
    }
  }, [roleChangeTarget, handleChangeRole]);

  // ── Resend Invite handler ──
  const handleResendInvite = useCallback(
    async (user: User) => {
      try {
        await UsersApi.resendInvite(user.userId);
        addToast({
          variant: 'success',
          title: t('workspace.users.actions.resendInviteSuccess', 'Invite resent'),
          description: t(
            'workspace.users.actions.resendInviteSuccessDescription',
            {
              email: user.email,
              defaultValue: `Invite has been resent to ${user.email}`,
            }
          ),
          duration: 3000,
        });
      } catch (error) {
        toastApiFailure(error, t('workspace.users.actions.resendInviteError', 'Failed to resend invite'));
      }
    },
    [addToast, t]
  );

  // ── Edit Invite handler ──
  const handleEditInvite = useCallback(
    (user: User) => {
      // Open the invite panel in edit mode, pre-populated with the pending user's data
      useUsersStore.getState().openInvitePanelForEdit(user);
    },
    []
  );

  // Role options for the sub-menu — sourced from shared constants,
  // with i18n-translated labels and descriptions.
  // Admin | Member only — Guest is not a persisted org role
  const ROLE_SUB_MENU_OPTIONS = useMemo(
    () =>
      INVITE_ROLE_OPTIONS.map((role) => ({
        value: role.value,
        label: t(`workspace.users.roles.${role.value.toLowerCase()}`, role.label),
        description: t(
          `workspace.users.roles.${role.value.toLowerCase()}Description`,
          role.description
        ),
      })),
    [t]
  );

  const renderRowActions = useCallback(
    (user: User) => {
      // Pending: invited but never logged in (the server sends isActive false until they do)
      const isPending = userStatus(user) === 'Pending';
      // Deactivated by an admin (SEC-AZ-08), whatever else is true of the account
      const isDeactivated = user.isDisabled === true;
      // Active: logged in and currently active
      const isActive = user.hasLoggedIn && user.isActive;
      const currentRole = user.role || 'Member';

      let actions: (RowAction | false)[];

      if (isDeactivated) {
        actions = [
          {
            icon: 'visibility',
            label: t('workspace.users.actions.viewProfile'),
            onClick: () => navigateToProfilePanel(user),
          },
          isAdmin && {
            icon: 'person_check',
            label: t('workspace.users.actions.reactivate'),
            onClick: () => setAccountSwitch({ user, action: 'reactivate' }),
          },
          isAdmin && currentRole !== 'Admin' && {
            icon: 'person_remove',
            label: t('workspace.users.actions.removeFromWorkspace'),
            variant: 'danger' as const,
            separatorBefore: true,
            onClick: () => setRemoveTarget(user),
          },
        ];
      } else if (user.isBlocked) {
        actions = [
          {
            icon: 'visibility',
            label: t('workspace.users.actions.viewProfile'),
            onClick: () => navigateToProfilePanel(user),
          },
          isAdmin && {
            icon: 'lock_open',
            label: t('workspace.users.actions.unblock', 'Unblock'),
            onClick: () => setUnblockTarget(user),
          },
        ];
      } else if (isPending) {
        // Pending invite — members can resend; edit/cancel stay admin-only
        actions = [
          {
            icon: 'send',
            label: t('workspace.users.actions.resendInvite'),
            onClick: () => handleResendInvite(user),
          },
          isAdmin && {
            icon: 'edit',
            label: t('workspace.users.actions.editInvite'),
            onClick: () => handleEditInvite(user),
          },
          isAdmin && {
            icon: 'manage_accounts',
            label: t('workspace.users.actions.changeRole'),
            subMenu: {
              type: 'radio' as const,
              value: currentRole,
              onValueChange: (newRole: string) => requestChangeRole(user, newRole),
              options: ROLE_SUB_MENU_OPTIONS,
            },
          },
          isAdmin && {
            icon: 'cancel_schedule_send',
            label: t('workspace.users.actions.cancelInvite'),
            variant: 'danger' as const,
            separatorBefore: true,
            onClick: () => requestCancelInvite(user),
          },
        ];
      } else if (isActive && currentRole === 'Admin') {
        actions = [
          {
            icon: 'visibility',
            label: t('workspace.users.actions.viewProfile'),
            onClick: () => navigateToProfilePanel(user),
          },
          isAdmin && {
            icon: 'manage_accounts',
            label: t('workspace.users.actions.changeRole'),
            subMenu: {
              type: 'radio' as const,
              value: currentRole,
              onValueChange: (newRole: string) => requestChangeRole(user, newRole),
              options: ROLE_SUB_MENU_OPTIONS,
            },
          },
          memberActions.action(user),
          isAdmin && {
            icon: 'person_remove',
            label: t('workspace.users.actions.removeFromWorkspace'),
            variant: 'danger' as const,
            separatorBefore: true,
            onClick: () => {
              addToast({
                variant: 'info',
                title: t(
                  'workspace.users.actions.demoteAdminBeforeRemoveTitle',
                  'Cannot remove admin'
                ),
                description: t(
                  'workspace.users.actions.demoteAdminBeforeRemove',
                  'Demote the admin to member, then remove them.'
                ),
                duration: 5000,
              });
            },
          },
        ];
      } else if (isActive) {
        actions = [
          {
            icon: 'visibility',
            label: t('workspace.users.actions.viewProfile'),
            onClick: () => navigateToProfilePanel(user),
          },
          isAdmin && {
            icon: 'manage_accounts',
            label: t('workspace.users.actions.changeRole'),
            subMenu: {
              type: 'radio' as const,
              value: currentRole,
              onValueChange: (newRole: string) => requestChangeRole(user, newRole),
              options: ROLE_SUB_MENU_OPTIONS,
            },
          },
          isAdmin && {
            icon: 'person_off',
            label: t('workspace.users.actions.deactivate'),
            onClick: () => setAccountSwitch({ user, action: 'deactivate' }),
          },
          memberActions.action(user),
          isAdmin && {
            icon: 'person_remove',
            label: t('workspace.users.actions.removeFromWorkspace'),
            variant: 'danger' as const,
            separatorBefore: true,
            onClick: () => setRemoveTarget(user),
          },
        ];
      } else {
        actions = [];
      }

      return <EntityRowActionMenu actions={actions} />;
    },
    [
      t,
      isAdmin,
      addToast,
      navigateToProfilePanel,
      requestChangeRole,
      handleResendInvite,
      handleEditInvite,
      requestCancelInvite,
      ROLE_SUB_MENU_OPTIONS,
      memberActions.action,
    ]
  );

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
        title={t('workspace.users.title')}
        subtitle={t('workspace.users.subtitle')}
        searchPlaceholder={t('workspace.users.searchPlaceholder')}
        searchValue={searchQuery}
        onSearchChange={setSearchQuery}
        ctaLabel={t('workspace.users.inviteButton')}
        ctaIcon="person_add_alt"
        onCtaClick={onInviteClick}
        additionalActions={<UsersPageHeaderActions onMemberChanged={fetchUsers} />}
      />

      {/* Content: filter bar + table + pagination */}
      <Flex
        ref={tableRef}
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

        {error && !isLoading ? (
          <Box style={{ flex: 1 }}>
            <LoadFailed onRetry={() => void fetchUsers()} />
          </Box>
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
              {t('workspace.users.noFilterResults', 'No users match the applied filters')}
            </Text>
            <Text size="1" style={{ color: 'var(--slate-11)' }}>
              {t('workspace.users.noFilterResultsHint', 'Try adjusting or clearing the filters above')}
            </Text>
          </Flex>
        ) : (
          <>
            {/* Data table */}
            <EntityDataTable<User>
              columns={columns}
              data={paginatedUsers}
              getItemId={(u) => u.id}
              selectedIds={selectedUsers}
              onSelectionChange={setSelectedUsers}
              renderRowActions={renderRowActions}
              isLoading={isLoading}
              onRowClick={(user) => navigateToProfilePanel(user)}
              ariaLabel={t('workspace.users.title')}
            />
          </>
        )}

        {/* Footer: pagination + bulk action bar */}
        <Flex
          align="center"
          style={{
            position: 'relative',
            flexShrink: 0,
            width: '100%',
          }}
        >
          {/* No "Showing 1-5 of 5 items" under a list that could not be read. */}
          {!(error && !isLoading) && (
            <EntityPagination
              page={page}
              limit={limit}
              totalCount={effectiveTotalCount}
              onPageChange={setPage}
              onLimitChange={setLimit}
            />
          )}

          {/* Bulk action bar — overlays pagination when items selected */}
          <EntityBulkActionBar
            selectedCount={selectedUsers.size}
            itemLabel={t('workspace.users.bulkLabel', 'Users')}
            actions={bulkActions}
            visible={selectedUsers.size > 0 && bulkActions.length > 0}
          />
        </Flex>
      </Flex>

      {/* Invite Users Sidebar */}
      <InviteUsersSidebar onInviteSuccess={fetchUsers} isSmtpConfigured={isSmtpConfigured === true} />

      {/* User Profile Sidebar */}
      <UserProfileSidebar />

      {memberActions.dialog}

      {/* Change Role Confirmation Dialog */}
      <ConfirmationDialog
        open={!!roleChangeTarget}
        onOpenChange={(open) => {
          if (!open && !isChangingRole) setRoleChangeTarget(null);
        }}
        title={t('workspace.users.actions.changeRoleConfirmTitle', 'Change role?')}
        message={t('workspace.users.actions.changeRoleConfirmMessage', {
          name: roleChangeTarget?.user.name || roleChangeTarget?.user.email || '',
          currentRole: roleChangeTarget?.user.role || 'Member',
          newRole: roleChangeTarget?.newRole || '',
          defaultValue:
            'Are you sure you want to change {{name}} from {{currentRole}} to {{newRole}}?',
        })}
        confirmLabel={t('workspace.users.actions.changeRoleConfirmButton')}
        cancelLabel={t('workspace.users.actions.cancelButton')}
        confirmVariant="primary"
        isLoading={isChangingRole}
        onConfirm={() => void handleConfirmChangeRole()}
      />

      <DeactivateUserDialog
        target={accountSwitch?.user ?? null}
        action={accountSwitch?.action ?? 'deactivate'}
        isLoading={isSwitchingAccount}
        onClose={() => setAccountSwitch(null)}
        onConfirm={() => void handleConfirmAccountSwitch()}
      />

      <RemoveUserDialog
        target={removeTarget}
        oauthAppCount={removeTargetAppCount}
        isLoading={isRemoving}
        onClose={() => setRemoveTarget(null)}
        onConfirm={handleRemoveUser}
      />

      {/* Cancel Invite Confirmation Dialog */}
      <ConfirmationDialog
        open={!!cancelInviteTarget}
        returnFocus
        returnFocusFallback={() => cancelOpener.current}
        onOpenChange={(open) => {
          if (!open) setCancelInviteTarget(null);
        }}
        title={t('workspace.users.actions.cancelInviteConfirmTitle')}
        message={t('workspace.users.actions.cancelInviteConfirmMessage', {
          email: cancelInviteTarget?.email || cancelInviteTarget?.name || '',
        })}
        confirmLabel={t('workspace.users.actions.cancelInvite')}
        cancelLabel={t('workspace.users.actions.keepInviteButton')}
        confirmVariant="danger"
        isLoading={isCancellingInvite}
        onConfirm={handleCancelInvite}
      />

      {/* Bulk removal and bulk cancelling of invites */}
      <ConfirmationDialog
        open={bulkConfirm.open}
        returnFocus
        onOpenChange={(open) => {
          if (!open) setBulkConfirm({ ...bulkConfirm, open: false });
        }}
        title={t(
          bulkConfirm.action === 'cancel'
            ? 'workspace.users.bulk.cancelConfirmTitle'
            : 'workspace.users.bulk.removeConfirmTitle',
          { count: bulkConfirm.count }
        )}
        message={
          bulkConfirm.action === 'cancel' ? (
            t('workspace.users.bulk.cancelConfirmMessage')
          ) : (
            <Flex direction="column" gap="2">
              <Text size="2">{t('workspace.users.bulk.removeConfirmErases')}</Text>
              <Text size="2">{t('workspace.users.actions.removeUserSharedChats')}</Text>
            </Flex>
          )
        }
        confirmLabel={
          bulkConfirm.action === 'cancel'
            ? t('workspace.users.bulk.cancelInvite')
            : t('workspace.users.actions.removeButton')
        }
        cancelLabel={
          bulkConfirm.action === 'cancel'
            ? t('workspace.users.actions.keepInviteButton')
            : t('workspace.users.actions.cancelButton')
        }
        isLoading={isBulkRunning}
        onConfirm={() => void runBulkConfirm()}
      />

      <DestructiveTypedConfirmationDialog
        open={!!unblockTarget}
        onOpenChange={(open) => {
          if (!open) setUnblockTarget(null);
        }}
        heading={t('workspace.users.actions.unblockTypedConfirmTitle', {
          name: unblockTarget?.name || unblockTarget?.email || '',
          defaultValue: 'Unblock {{name}}?',
        })}
        body={
          <>
            <Text size="2" style={{ color: 'var(--slate-12)', lineHeight: '20px' }}>
              {t('workspace.users.actions.unblockTypedConfirmBodyLine1', {
                name: unblockTarget?.name || unblockTarget?.email || '',
                defaultValue: 'This will restore sign-in access for {{name}}.',
              })}
            </Text>
            <Text size="2" style={{ color: 'var(--slate-12)', lineHeight: '20px' }}>
              {t(
                'workspace.users.actions.unblockTypedConfirmBodyLine2',
                'Type the user\'s display name exactly to confirm.'
              )}
            </Text>
          </>
        }
        confirmationKeyword={unblockConfirmKeyword}
        confirmInputLabel={t('workspace.users.actions.typeNameToConfirm', {
          keyword: unblockConfirmKeyword,
        })}
        primaryButtonText={t('workspace.users.actions.unblockConfirmAction', 'Unblock')}
        cancelLabel={t('workspace.users.actions.cancelButton')}
        isLoading={isUnblocking}
        confirmLoadingLabel={t('workspace.users.actions.unblocking', 'Unblocking…')}
        onConfirm={() => void handleConfirmUnblock()}
      />
    </Flex>
  );
}

export default function UsersPage() {
  return (
    <Suspense>
      <UsersPageContent />
    </Suspense>
  );
}
