'use client';

import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { sidePanelFrame } from '@/app/components/ui/responsive';
import { useTranslation } from 'react-i18next';

import React, { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import { AlertDialog, Dialog, Flex, Box, Text, Button, IconButton, VisuallyHidden } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { LoadingButton } from '@/app/components/ui/loading-button';
import { useUserStore } from '@/lib/store/user-store';
import { useAuthStore } from '@/config';
import { usePaginatedList } from '@/app/(main)/workspace/hooks/use-paginated-list';
import { ShareCommonApi } from './api';
import {
  CreateTeamForm,
  type CreateTeamFormHandle,
  type CreateTeamFormState,
} from '@/app/components/team';

const USERS_PAGE_LIMIT = 25;
const SCROLL_THRESHOLD_PX = 40;
/** How many suggested people the list shows; search narrows them further. */
const SUGGESTED_MEMBERS_SHOWN = 5;
import { ShareSearchInput } from './share-search-input';
import { ShareableRow } from './shareable-row';
import {
  getShareRoleLabels,
  ShareFeedbackShownError,
  type ShareAdapter,
  type ShareEntityType,
  type SharedMember,
  type ShareTeam,
  type ShareUser,
  type ShareSelection,
  type ShareSelectionCheck,
  type ShareRole,
  type ShareSubmission,
} from './types';
import { ListSkeleton } from '../ui/list-skeleton';
import { useDeferredLoading } from '../ui/use-deferred-loading';
import { toast } from '@/lib/store/toast-store';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';

/** What the remove confirmation names when the adapter gives no item name. */
const REMOVE_TARGET_KEYS: Partial<Record<ShareEntityType, string>> = {
  collection: 'shareSidebar.removeTarget.collection',
  conversation: 'shareSidebar.removeTarget.conversation',
  search: 'shareSidebar.removeTarget.search',
  connector: 'shareSidebar.removeTarget.connector',
  agent: 'shareSidebar.removeTarget.agent',
  project: 'shareSidebar.removeTarget.project',
  artifact: 'shareSidebar.removeTarget.artifact',
};

interface ShareSidebarProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  adapter: ShareAdapter;
  /** Called after a successful share/unshare so the parent can re-fetch */
  onShareSuccess?: () => void;
  /** Optional settings drawn above the people search (e.g. an org-wide toggle). */
  headerContent?: React.ReactNode;
  /** Typed into the people search each time the sidebar opens. */
  initialSearch?: string;
  /** Extra class on the drawer, for a caller that opens it over a layer of its own. */
  layerClassName?: string;
}

export function ShareSidebar({
  open,
  onOpenChange,
  adapter,
  onShareSuccess,
  headerContent,
  initialSearch,
  layerClassName,
}: ShareSidebarProps) {
  const isMobile = useIsMobile();
  const { t } = useTranslation();
  const roleLabels = getShareRoleLabels(t);
  const currentUser = useAuthStore((s) => s.user);
  // The auth store's user comes from GET /users/:id (a document keyed by `_id`), so its `id`
  // can be empty. The profile's userId comes from the token and always names the signed-in user.
  const profileUserId = useUserStore((s) => s.profile?.userId);
  const currentUserId = profileUserId || currentUser?.id || null;

  // View toggle
  const [currentView, setCurrentView] = useState<'share' | 'create-team'>('share');

  // Share form state
  const [searchQuery, setSearchQuery] = useState('');
  const [selectedItems, setSelectedItems] = useState<ShareSelection[]>([]);
  const [selectedRole, setSelectedRole] = useState<ShareRole>('READER');
  // Tracks whether any portaled role dropdown is open — used to suppress the
  // dialog's outside-click handler while the dropdown is active.
  const [isRoleDropdownOpen, setIsRoleDropdownOpen] = useState(false);
  const [pendingRemoval, setPendingRemoval] = useState<SharedMember | null>(null);

  // Fetched data
  const [suggestedTeams, setSuggestedTeams] = useState<ShareTeam[]>([]);
  const [nonPaginatedUsers, setNonPaginatedUsers] = useState<ShareUser[]>([]);
  const [existingMembers, setExistingMembers] = useState<SharedMember[]>([]);
  // What the member list's load threw, so the list says it failed instead of looking empty.
  const [membersLoadFailure, setMembersLoadFailure] = useState<{ cause: unknown } | null>(null);
  // Bumped by "Try again" to load the lists again.
  const [reloadKey, setReloadKey] = useState(0);
  const membersScrollRef = useRef<HTMLDivElement>(null);
  // Each members read gets a number; an older answer must not replace a newer list.
  const membersRead = useRef(0);

  // Paginated mode: hook owns search, page, items. Idle when the sidebar is
  // closed or the adapter doesn't support pagination.
  const isPaginatedMode = !!adapter.getSharingUsersPaginated;
  // Remove-only (canAdd false): no search or suggestions, so the people and team reads are skipped
  // and the list of who has access shows as soon as it arrives.
  const canAdd = adapter.canAdd !== false;
  const paginatedUsersFetcher = useCallback(
    async (search: string | undefined, page: number, limit: number) => {
      if (!adapter.getSharingUsersPaginated) return { items: [] as ShareUser[], totalCount: 0 };
      const result = await adapter.getSharingUsersPaginated({ page, limit, search });
      return { items: result.users, totalCount: result.totalCount };
    },
    [adapter]
  );
  const paginated = usePaginatedList<ShareUser>({
    fetcher: paginatedUsersFetcher,
    limit: USERS_PAGE_LIMIT,
    enabled: open && isPaginatedMode && canAdd,
  });

  // Unified view: in paginated mode the hook is the source of truth; otherwise
  // the state-loaded user list from the open-fetch effect below.
  const allUsers = isPaginatedMode ? paginated.items : nonPaginatedUsers;
  const searchQueryInput = isPaginatedMode ? paginated.search : searchQuery;
  // A share clears the search once it finishes, and the reader may have typed while it ran: compare with the search
  // as it is then, not as it was when the share started.
  const liveSearch = useRef(paginated.search);
  useEffect(() => {
    liveSearch.current = paginated.search;
  }, [paginated.search]);
  const updateSearchQuery = useCallback(
    (value: string) => {
      if (!isPaginatedMode) setSearchQuery(value);
      // Picking someone clears the search. When it is already empty, searching again would replace the loaded
      // pages with page 1, and the suggestions would go blank until the next pages loaded, after every pick.
      else if (value !== liveSearch.current) paginated.setSearch(value);
    },
    [isPaginatedMode, paginated]
  );

  // Loading
  const [isLoading, setIsLoading] = useState(false);
  const loadingPeople = useDeferredLoading(isLoading);
  const [isSubmitting, setIsSubmitting] = useState(false);

  // The adapter's pre-share check of what is picked; the latest answer wins.
  const [checks, setChecks] = useState<Record<string, ShareSelectionCheck>>({});
  const [isChecking, setIsChecking] = useState(false);
  const checkSelection = adapter.checkSelection;
  useEffect(() => {
    if (!checkSelection || selectedItems.length === 0) {
      setChecks({});
      setIsChecking(false);
      return;
    }
    let current = true;
    setIsChecking(true);
    checkSelection(selectedItems)
      .then((next) => current && setChecks(next))
      .catch((error: unknown) => {
        if (!current) return;
        // The server's reason when it wrote one for a reader; otherwise our own line.
        const message = getUserFacingErrorMessage(error, t('shareSidebar.checkFailed'));
        setChecks(Object.fromEntries(selectedItems.map((s) => [s.id, { status: 'blocked' as const, message }])));
      })
      .finally(() => current && setIsChecking(false));
    return () => {
      current = false;
    };
  }, [checkSelection, selectedItems, t]);
  const blockedByCheck = isChecking || Object.values(checks).some((c) => c.status === 'blocked');
  // The server's reason for the failed member load, when it wrote one for a reader.
  const membersLoadReason = membersLoadFailure ? getUserFacingErrorMessage(membersLoadFailure.cause, '') : '';

  // Reset state when sidebar closes
  useEffect(() => {
    if (!open) {
      setCurrentView('share');
      setSearchQuery('');
      setSelectedItems([]);
      setSelectedRole('READER');
      paginated.reset();
    }
    // paginated.reset is stable; omit from deps to avoid reset loops on every render
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  useEffect(() => {
    if (open && initialSearch) updateSearchQuery(initialSearch);
    // Only the moment of opening matters; later typing in the field must not be overwritten.
  }, [open, initialSearch]);

  // Fetch non-user data when sidebar opens (paginated users are handled by the hook)
  useEffect(() => {
    if (!open) return;
    let stale = false;
    const read = ++membersRead.current;
    const latest = () => !stale && read === membersRead.current;

    const fetchData = async () => {
      setIsLoading(true);
      setMembersLoadFailure(null);
      setExistingMembers([]);
      // Stored as soon as they arrive. Some adapters silence the global toast for this call, so the list itself has
      // to say it failed: an empty list would read as "shared with no one".
      const members = adapter.getSharedMembers().then(
        (list) => {
          if (latest()) setExistingMembers(list);
          return list;
        },
        (error: unknown) => {
          if (latest()) setMembersLoadFailure({ cause: error });
          throw error;
        },
      );
      const promises: Promise<unknown>[] = [members];
      // Each list is kept as it arrives: a failed suggestions list must not hide who already has access.
      // Remove-only (canAdd false) shows no suggestions, so the people and team reads are skipped.
      if (canAdd && !isPaginatedMode) {
        const users = adapter.getSharingUsers ? adapter.getSharingUsers() : ShareCommonApi.getAllUsers();
        promises.push(
          users.then((list) => {
            if (!stale) setNonPaginatedUsers(list);
          }),
        );
      }
      if (canAdd && adapter.supportsTeams) {
        promises.push(
          ShareCommonApi.listUserTeams().then((teams) => {
            if (!stale && teams) setSuggestedTeams(teams);
          }),
        );
      }

      try {
        await Promise.all(promises);
      } catch {
        // The members failure shows in the list; users and teams errors are toasted by the global interceptor.
      } finally {
        // Ends on the first failure too, so a failed suggestions list does not hold up sharing.
        if (!stale) setIsLoading(false);
      }
    };

    void fetchData();
    return () => {
      stale = true;
    };
  }, [open, adapter, isPaginatedMode, canAdd, reloadKey]);

  // Existing member IDs (for filtering suggestions)
  const existingMemberIds = useMemo(() => {
    const ids = new Set<string>();
    existingMembers.forEach((m) => ids.add(m.id));
    return ids;
  }, [existingMembers]);

  // Selected item IDs
  const selectedIds = useMemo(
    () => new Set(selectedItems.map((s) => s.id)),
    [selectedItems]
  );

  // Filtered suggested teams — teams always come from a single, non-paginated
  // endpoint, so filter client-side regardless of the user-list mode.
  // Without permission to share, the sidebar only lists who has access so they can be removed.

  const filteredTeams = useMemo(() => {
    if (!adapter.supportsTeams || !canAdd) return [];
    return suggestedTeams.filter((team) => {
      if (existingMemberIds.has(team.id)) return false;
      if (selectedIds.has(team.id)) return false;
      if (!searchQueryInput) return true;
      const q = searchQueryInput.toLowerCase();
      return team.name.toLowerCase().includes(q);
    });
  }, [suggestedTeams, existingMemberIds, selectedIds, searchQueryInput, adapter.supportsTeams, canAdd]);

  // Filtered suggested members — in paginated mode the server already filtered
  // by query, so only apply the exclusion rules (existing, selected, self).
  const filteredMembers = useMemo(() => {
    if (!canAdd) return [];
    return allUsers.filter((user) => {
      if (existingMemberIds.has(user.id)) return false;
      if (selectedIds.has(user.id)) return false;
      if (currentUserId && user.id === currentUserId) return false;
      if (isPaginatedMode || !searchQueryInput) return true;
      const q = searchQueryInput.toLowerCase();
      return user.name.toLowerCase().includes(q) || (user.email ?? '').toLowerCase().includes(q);
    });
  }, [allUsers, existingMemberIds, selectedIds, currentUserId, searchQueryInput, isPaginatedMode, canAdd]);

  // Infinite scroll handler — hook's loadMore is a no-op when not paginated.
  // Another page only matters while fewer suggestions show than fit. Once they are full, a load adds nobody the
  // reader can see, and its "Loading more" row coming and going moves the scroll position, which fires this
  // again: the list would bounce while it fetched every page of users.
  const handleUsersScroll = useCallback(() => {
    if (!isPaginatedMode) return;
    if (filteredMembers.length >= SUGGESTED_MEMBERS_SHOWN) return;
    const el = membersScrollRef.current;
    if (!el) return;
    if (el.scrollTop + el.clientHeight >= el.scrollHeight - SCROLL_THRESHOLD_PX) {
      paginated.loadMore();
    }
  }, [isPaginatedMode, filteredMembers.length, paginated]);

  // When people who already have access fill whole pages of users, no suggestions show and the next page loaded only
  // once the reader scrolled past everyone with access. Load the next page on its own until the suggestions are full
  // or the users run out. A page that added nobody (it failed, or came back empty) stops this, rather than walking
  // every page.
  const autoLoadedAt = useRef<number | null>(null);
  const { isLoading: usersLoading, isLoadingMore: usersLoadingMore, hasMore: moreUsers, loadMore: loadMoreUsers, items: loadedUsers } = paginated;
  useEffect(() => {
    if (!isPaginatedMode || !canAdd) return;
    if (usersLoading) {
      autoLoadedAt.current = null;
      return;
    }
    if (usersLoadingMore || !moreUsers) return;
    if (filteredMembers.length >= SUGGESTED_MEMBERS_SHOWN) return;
    if (autoLoadedAt.current === loadedUsers.length) return;
    autoLoadedAt.current = loadedUsers.length;
    loadMoreUsers();
  }, [isPaginatedMode, canAdd, usersLoading, usersLoadingMore, moreUsers, filteredMembers.length, loadedUsers.length, loadMoreUsers]);

  // Handle raw email typed by user
  const handleEmailSubmit = useCallback(
    (email: string) => {
      const q = email.toLowerCase();
      const match = allUsers.find((u) => (u.email ?? '').toLowerCase() === q);
      if (match) {
        // Valid org user — add as normal selection if not already present
        if (!selectedIds.has(match.id) && !existingMemberIds.has(match.id)) {
          setSelectedItems((prev) => [...prev, { type: 'user', id: match.id, name: match.name, email: match.email, isServiceAccount: match.isServiceAccount }]);
        }
      } else {
        // Unknown email — add as invalid chip if not already added
        if (!selectedIds.has(q)) {
          setSelectedItems((prev) => [...prev, { type: 'user', id: q, name: email, email, isInvalid: true }]);
        }
      }
    },
    [allUsers, selectedIds, existingMemberIds]
  );

  // Toggle selection of a team or member
  const handleToggleSelection = useCallback(
    (item: ShareSelection) => {
      setSelectedItems((prev) => {
        const exists = prev.find((s) => s.id === item.id);
        if (exists) return prev.filter((s) => s.id !== item.id);
        return [...prev, item];
      });
      updateSearchQuery('');
    },
    [updateSearchQuery]
  );

  const handleRemoveSelection = useCallback((id: string) => {
    setSelectedItems((prev) => prev.filter((s) => s.id !== id));
  }, []);

  // Submit share
  const handleShare = useCallback(async () => {
    if (selectedItems.length === 0) return;

    setIsSubmitting(true);
    try {
      const submission: ShareSubmission = {
        userIds: selectedItems.filter((s) => s.type === 'user').map((s) => s.id),
        teamIds: selectedItems.filter((s) => s.type === 'team').map((s) => s.id),
        role: adapter.supportsRoles ? selectedRole : 'READER',
      };
      const sharedFrom = membersRead.current;
      await adapter.share(submission);

      // Reopened for another item while the share ran: refreshing would replace that item's list with this one's.
      if (sharedFrom === membersRead.current) {
        const read = ++membersRead.current;
        // It replaces any read still pending, so its failure is the one the list must show.
        const updatedMembers = await adapter.getSharedMembers().catch((error: unknown) => {
          if (read === membersRead.current) setMembersLoadFailure({ cause: error });
          throw error;
        });
        // Reopened for another item while this ran: its list is not this one.
        if (read === membersRead.current) {
          setExistingMembers(updatedMembers);
          setMembersLoadFailure(null);
        }
      }

      const names = selectedItems.map((s) => s.name).join(', ');
      const sharedWith = t('shareSidebar.sharedWith', { names });
      if (adapter.sharedHint) toast.success(sharedWith, { description: adapter.sharedHint });
      else toast.success(t('shareSidebar.accessShared'), { description: sharedWith });

      setSelectedItems([]);
      updateSearchQuery('');
      // Least privilege: the next person starts at the default level, not the last pick.
      setSelectedRole('READER');

      onShareSuccess?.();
    } catch (error) {
      if (error instanceof ShareFeedbackShownError) return;
      // The adapters keep the API client quiet on this call, so this is the one toast: the
      // server's reason when it wrote one for a reader, otherwise our own line.
      toast.error(t('shareSidebar.shareFailed'), {
        description: getUserFacingErrorMessage(error, t('shareSidebar.shareError')),
      });
    } finally {
      setIsSubmitting(false);
    }
  }, [selectedItems, selectedRole, adapter, onShareSuccess, updateSearchQuery, t]);

  // Update role for existing member.
  // Note: the "at least one owner must remain" invariant is enforced server-side;
  // a failed update surfaces through the catch block's toast.
  const handleRoleChange = useCallback(
    async (memberId: string, memberType: 'user' | 'team', newRole: ShareRole) => {
      if (!adapter.updateRole) return;
      const member = existingMembers.find((m) => m.id === memberId);
      // Users cannot change their own permission
      if (member?.isCurrentUser || member?.isLocked) return;
      try {
        await adapter.updateRole(memberId, memberType, newRole);
        setExistingMembers((prev) =>
          prev.map((m) =>
            m.id === memberId ? { ...m, role: newRole, isOwner: newRole === 'OWNER' } : m
          )
        );
        toast.success(t('shareSidebar.roleUpdated'), {
          description: t('shareSidebar.roleUpdatedDescription', {
            name: member?.name ?? t('shareSidebar.member'),
            role: (adapter.roleOptions?.labels ?? getShareRoleLabels(t))[newRole].label,
          }),
        });
      } catch (error) {
        if (error instanceof ShareFeedbackShownError) return;
        toast.error(t('shareSidebar.roleFailed'), {
          description: getUserFacingErrorMessage(error, t('shareSidebar.roleError')),
        });
      }
    },
    [adapter, existingMembers, t]
  );

  // Remove member.
  // Note: the "at least one owner must remain" invariant is enforced server-side.
  const removeMemberNow = useCallback(
    async (memberId: string, memberType: 'user' | 'team') => {
      const member = existingMembers.find((m) => m.id === memberId);
      // Users cannot remove themselves (use the leave/revoke own access flow instead)
      if (member?.isCurrentUser || member?.isLocked) return;
      const name = member?.name ?? t('shareSidebar.member');
      try {
        const result = await adapter.removeMember(memberId, memberType);
        setExistingMembers((prev) => prev.filter((m) => m.id !== memberId));
        if (result && result.removed === false) {
          toast.info(t('shareSidebar.alreadyRemoved'), {
            description: t('shareSidebar.alreadyRemovedDescription', { name }),
          });
        } else {
          toast.success(t('shareSidebar.accessRevoked'), {
            description: t('shareSidebar.accessRevokedDescription', { name }),
          });
        }
        onShareSuccess?.();
      } catch (error) {
        if (error instanceof ShareFeedbackShownError) return;
        toast.error(t('shareSidebar.revokeFailed'), {
          description: getUserFacingErrorMessage(error, t('shareSidebar.revokeError')),
        });
      }
    },
    [adapter, existingMembers, onShareSuccess, t]
  );

  // Removing access always asks first, showing who loses what.
  const handleRemoveMember = useCallback(
    (memberId: string, memberType: 'user' | 'team') => {
      const member = existingMembers.find((m) => m.id === memberId && m.type === memberType);
      if (member && !member.isCurrentUser && !member.isLocked) setPendingRemoval(member);
    },
    [existingMembers]
  );

  // Team created callback
  const handleTeamCreated = useCallback(async () => {
    setCurrentView('share');
    // Refresh teams
    if (adapter.supportsTeams) {
      try {
        const teams = await ShareCommonApi.listUserTeams();
        setSuggestedTeams(teams);
      } catch {
        // ignore
      }
    }
  }, [adapter.supportsTeams]);

  // Create-team form state (when currentView === 'create-team')
  const createFormRef = useRef<CreateTeamFormHandle>(null);
  /** What had focus when the drawer opened (its page's Share button, say), to give it back on close. */
  const openerRef = useRef<HTMLElement | null>(null);
  const searchFieldRef = useRef<HTMLInputElement>(null);
  const [createFormState, setCreateFormState] = useState<CreateTeamFormState>({
    isValid: false,
    isSubmitting: false,
  });

  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Content
        className={layerClassName ? `side-panel-slide ${layerClassName}` : 'side-panel-slide'}
        // The drawer opens from its page, not from a trigger of its own: it gives focus back to what had it then.
        onOpenAutoFocus={(e) => {
          openerRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
          // Ready for a name, not on Close, which a space would press. On a phone the keyboard would cover half the panel.
          if (isMobile || !searchFieldRef.current) return;
          e.preventDefault();
          searchFieldRef.current.focus();
        }}
        onCloseAutoFocus={(e) => {
          const opener = openerRef.current;
          openerRef.current = null;
          if (opener?.isConnected) {
            e.preventDefault();
            opener.focus();
          }
        }}
        onPointerDownOutside={(e) => {
          // Prevent dialog from closing while a portaled role dropdown is open.
          if (isRoleDropdownOpen) {
            e.preventDefault();
          }
        }}
        style={{
          ...sidePanelFrame(isMobile),
          padding: 0,
          margin: 0,
          background: 'var(--frost-bg)',
          border: '1px solid var(--olive-3)',
          borderRadius: isMobile ? 0 : 'var(--radius-2)',
          backdropFilter: 'var(--frost-filter)',
          overflow: 'hidden',
          display: 'flex',
          flexDirection: 'column',
          transform: 'none',
        }}
      >
        <VisuallyHidden>
          <Dialog.Title>{adapter.sidebarTitle}</Dialog.Title>
        </VisuallyHidden>

        {currentView === 'create-team' && adapter.supportsTeams ? (
          <Flex direction="column" style={{ height: '100%' }}>
            {/* Header */}
            <Flex
              align="center"
              justify="between"
              style={{
                padding: '12px 16px',
                borderBottom: '1px solid var(--olive-3)',
                flexShrink: 0,
              }}
            >
              <Flex align="center" gap="2">
                <IconButton
                  variant="ghost"
                  color="gray"
                  size="2"
                  onClick={() => setCurrentView('share')}
                  aria-label={t('common.back')}
                >
                  <MaterialIcon name="arrow_back" size={18} color="var(--slate-11)" />
                </IconButton>
                <Flex
                  align="center"
                  justify="center"
                  style={{
                    width: 28,
                    height: 28,
                    borderRadius: '50%',
                    backgroundColor: 'var(--slate-3)',
                  }}
                >
                  <MaterialIcon name="group" size={16} color="var(--slate-11)" />
                </Flex>
                <Text size="3" weight="medium" style={{ color: 'var(--slate-12)' }}>
                  {t('workspace.teams.createTeam')}
                </Text>
              </Flex>
              <IconButton
                variant="ghost"
                // Radix ghost buttons pull out by their padding; keep the header's own inset
                style={{ margin: 0 }}
                color="gray"
                size="2"
                onClick={() => onOpenChange(false)}
                aria-label={t('common.close')}
              >
                <MaterialIcon name="close" size={18} color="var(--slate-11)" />
              </IconButton>
            </Flex>

            {/* Scrollable body */}
            <Box style={{ flex: 1, overflow: 'auto', padding: '16px', minHeight: 0 }}>
              <CreateTeamForm
                ref={createFormRef}
                enabled
                onCreated={handleTeamCreated}
                onStateChange={setCreateFormState}
              />
            </Box>

            {/* Footer */}
            <Flex
              align="center"
              justify="end"
              gap="2"
              style={{
                padding: '12px 16px',
                borderTop: '1px solid var(--olive-3)',
                flexShrink: 0,
              }}
            >
              <Button
                variant="outline"
                color="gray"
                size="2"
                onClick={() => setCurrentView('share')}
                disabled={createFormState.isSubmitting}
              >
                {t('action.cancel')}
              </Button>
              <LoadingButton
                variant="solid"
                size="2"
                onClick={() => createFormRef.current?.submit()}
                disabled={!createFormState.isValid}
                loading={createFormState.isSubmitting}
                loadingLabel={t('action.creating')}
              >
                {t('workspace.teams.createTeam')}
              </LoadingButton>
            </Flex>
          </Flex>
        ) : (
          <Flex direction="column" style={{ height: '100%' }}>
            {/* Header */}
            <Flex
              align="center"
              justify="between"
              style={{
                padding: '8px 16px',
                borderBottom: '1px solid var(--olive-3)',
              }}
            >
              <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
                {adapter.sidebarTitle}
              </Text>
              <IconButton
                variant="ghost"
                // Radix ghost buttons pull out by their padding; keep the header's own inset
                style={{ margin: 0 }}
                color="gray"
                size="2"
                onClick={() => onOpenChange(false)}
                aria-label={t('common.close')}
              >
                <MaterialIcon name="close" size={16} color="var(--text-secondary)" />
              </IconButton>
            </Flex>

            {/* The caller's settings (who can find it, what new chats share) come first, as General access does in the
                chat Share panel: what the whole group gets is read before adding anyone by name. */}
            {headerContent && <Box style={{ padding: '16px 16px 0' }}>{headerContent}</Box>}

            {/* Search input */}
            <Box style={{ padding: '16px 16px 8px' }}>
              {canAdd && (
              <ShareSearchInput
                selections={selectedItems}
                searchQuery={searchQueryInput}
                selectedRole={selectedRole}
                supportsRoles={adapter.supportsRoles}
                supportsTeams={adapter.supportsTeams}
                teamsHaveRoles={adapter.teamsHaveRoles}
                roleOptions={adapter.roleOptions}
                onSearchChange={updateSearchQuery}
                onRemoveSelection={handleRemoveSelection}
                onRoleChange={setSelectedRole}
                onRemoveLastSelection={() =>
                  setSelectedItems((prev) => prev.slice(0, -1))
                }
                onEmailSubmit={handleEmailSubmit}
                fieldRef={searchFieldRef}
              />
              )}
              {checkSelection && selectedItems.length > 0 && (
                <Flex
                  direction="column"
                  gap="1"
                  aria-live="polite"
                  // Bounded so a long list scrolls here and never pushes Share and Cancel out of the drawer.
                  style={{ marginTop: 8, maxHeight: 160, overflowY: 'auto' }}
                >
                  {selectedItems.map((s) => {
                    const check = checks[s.id];
                    const color =
                      check?.status === 'blocked'
                        ? 'var(--red-11)'
                        : check?.status === 'warning'
                          ? 'var(--amber-11)'
                          : 'var(--accent-11)';
                    return (
                      <Flex key={s.id} direction="column" style={{ minWidth: 0 }}>
                        <Text size="1" weight="medium" truncate style={{ color: 'var(--slate-12)' }}>
                          {s.name || s.email}
                        </Text>
                        <Text size="1" style={{ color: check ? color : 'var(--slate-11)' }}>
                          {check
                            ? (check.message ??
                              t(
                                check.status === 'blocked'
                                  ? 'shareSidebar.checkBlocked'
                                  : check.status === 'warning'
                                    ? 'shareSidebar.checkWarning'
                                    : 'shareSidebar.checkOk'
                              ))
                            : t('shareSidebar.checking')}
                        </Text>
                      </Flex>
                    );
                  })}
                </Flex>
              )}
              {adapter.teamNotice && selectedItems.some((s) => s.type === 'team') && (
                <Text as="p" size="1" color="gray" role="status" style={{ marginTop: 'var(--space-2)' }}>
                  {adapter.teamNotice}
                </Text>
              )}
              {adapter.notice && (
                <Flex
                  align="start"
                  gap="2"
                  style={{
                    marginTop: 8,
                    padding: '8px 10px',
                    borderRadius: 'var(--radius-2)',
                    background: 'var(--amber-a3)',
                  }}
                >
                  <MaterialIcon name="info" size={16} color="var(--amber-11)" />
                  <Text size="1" style={{ color: 'var(--slate-12)' }}>
                    {adapter.notice}
                  </Text>
                </Flex>
              )}
              {adapter.details}
            </Box>

            {/* Scrollable body */}
            <Box
              ref={membersScrollRef}
              onScroll={handleUsersScroll}
              style={{
                flex: 1,
                overflow: 'auto',
                padding: '0 16px 16px',
              }}
            >
              {loadingPeople.visible ? (
                <ListSkeleton
                  variant="two-line"
                  glyphSize={32}
                  glyphShape="circle"
                  appearDelayMs={0}
                  exiting={loadingPeople.exiting}
                  statusLabel={t('shareSidebar.loadingPeople')}
                />
              ) : isLoading ? null : (
                <>
                  {/* Suggested teams. Creating a team sits on this row, not in the
                      footer, so the footer keeps one secondary and one primary. */}
                  {adapter.supportsTeams && canAdd && (
                    <Flex
                      align="center"
                      justify={filteredTeams.length > 0 ? 'between' : 'end'}
                      gap="2"
                      style={{ marginTop: 'var(--space-2)', marginBottom: 'var(--space-2)' }}
                    >
                      {filteredTeams.length > 0 && (
                        <Text
                          size="1"
                          weight="medium"
                          style={{
                            color: 'var(--text-secondary)',
                            letterSpacing: '0.05em',
                          }}
                        >
                          {t('shareSidebar.suggestedTeams')}
                        </Text>
                      )}
                      <Button
                        variant="ghost"
                        color="gray"
                        size="1"
                        onClick={() => setCurrentView('create-team')}
                      >
                        <span aria-hidden="true" style={{ display: 'inline-flex' }}>
                          <MaterialIcon name="add" size={14} color="var(--emerald-11)" />
                        </span>
                        {t('shareSidebar.createNewTeam')}
                      </Button>
                    </Flex>
                  )}
                  {adapter.supportsTeams && filteredTeams.length > 0 && (
                    <>
                      {filteredTeams.map((team) => (
                        <ShareableRow
                          key={team.id}
                          type="team"
                          name={team.name}
                          subtitle={t('shareSidebar.memberCount', { count: team.memberCount })}
                          isSelected={selectedIds.has(team.id)}
                          showRadio
                          onToggle={() =>
                            handleToggleSelection({
                              type: 'team',
                              id: team.id,
                              name: team.name,
                              memberCount: team.memberCount,
                            })
                          }
                        />
                      ))}
                    </>
                  )}

                  {/* Suggested members */}
                  {filteredMembers.length > 0 && (
                    <>
                      <Text
                        size="1"
                        weight="medium"
                        style={{
                          color: 'var(--slate-11)',
                          marginTop: 16,
                          marginBottom: 8,
                          display: 'block',
                          // textTransform: 'uppercase',
                          letterSpacing: '0.05em',
                          fontStyle: 'normal',
                        }}
                      >
                        {t('shareSidebar.suggestedMembers')}
                      </Text>
                      {filteredMembers.slice(0, SUGGESTED_MEMBERS_SHOWN).map((user) => (
                        <ShareableRow
                          key={user.id}
                          type="member"
                          name={user.name}
                          subtitle={user.email}
                          avatarUrl={user.avatarUrl}
                          isServiceAccount={user.isServiceAccount}
                          isSelected={selectedIds.has(user.id)}
                          showRadio={user.isInOrg}
                          showInvite={!user.isInOrg}
                          onToggle={() =>
                            handleToggleSelection({
                              type: 'user',
                              id: user.id,
                              name: user.name,
                              email: user.email,
                              isServiceAccount: user.isServiceAccount,
                            })
                          }
                        />
                      ))}
                    </>
                  )}

                  {/* The member list did not load: say so, with the reason, and offer to load it again. */}
                  {membersLoadFailure && (
                    <Flex
                      direction="column"
                      align="start"
                      gap="2"
                      role="alert"
                      style={{ marginTop: 16, padding: 'var(--space-3)', borderRadius: 'var(--radius-2)', background: 'var(--red-a2)' }}
                    >
                      <Text size="2" weight="medium" style={{ color: 'var(--red-11)' }}>
                        {t('shareSidebar.membersLoadFailed')}
                      </Text>
                      {membersLoadReason && (
                        <Text size="1" style={{ color: 'var(--slate-11)' }}>
                          {membersLoadReason}
                        </Text>
                      )}
                      <Button size="2" variant="soft" onClick={() => setReloadKey((k) => k + 1)}>
                        {t('shareSidebar.membersRetry')}
                      </Button>
                    </Flex>
                  )}

                  {/* Existing members */}
                  {existingMembers.length > 0 && (
                    <>
                      <Text
                        size="1"
                        weight="medium"
                        style={{
                          color: 'var(--slate-11)',
                          marginTop: 16,
                          marginBottom: 8,
                          display: 'block',
                          // textTransform: 'uppercase',
                          letterSpacing: '0.05em',
                        }}
                      >
                        {t('workspace.teams.detail.members')}
                      </Text>
                      {/* Teams first, then users */}
                      {[...existingMembers]
                        .sort((a, b) => {
                          if (a.type === b.type) return 0;
                          return a.type === 'team' ? -1 : 1;
                        })
                        .map((member) => (
                        <ShareableRow
                          key={`${member.type}:${member.id}`}
                          type={member.type === 'user' ? 'member' : 'team'}
                          name={member.name}
                          subtitle={member.email}
                          avatarUrl={member.avatarUrl}
                          isCurrentUser={member.isCurrentUser}
                          isServiceAccount={member.isServiceAccount}
                          isOwner={member.isOwner}
                          role={member.role}
                          showRoleDropdown={!member.isCurrentUser && !member.isLocked}
                          roleOptions={adapter.roleOptions}
                          teamHasRoles={adapter.teamsHaveRoles}
                          noRolesInfo={
                            !adapter.supportsRoles && member.type === 'user'
                              ? { title: roleLabels[member.role]?.label ?? roleLabels.READER.label, description: roleLabels[member.role]?.description ?? '' }
                              : undefined
                          }
                          onRoleChange={
                            adapter.supportsRoles
                              ? (newRole) => handleRoleChange(member.id, member.type, newRole)
                              : undefined
                          }
                          onRemove={() => handleRemoveMember(member.id, member.type)}
                          onRoleDropdownOpenChange={setIsRoleDropdownOpen}
                        />
                      ))}
                    </>
                  )}

                  {/* Loading more indicator */}
                  {paginated.isLoadingMore && (
                    <Text size="1" style={{ color: 'var(--slate-11)', textAlign: 'center', padding: 8, display: 'block' }}>
                      {t('shareSidebar.loadingMoreUsers')}
                    </Text>
                  )}

                  {/* Empty state */}
                  {filteredTeams.length === 0 &&
                    filteredMembers.length === 0 &&
                    existingMembers.length === 0 &&
                    !membersLoadFailure && (
                      <Flex
                        align="center"
                        justify="center"
                        style={{ padding: '40px 0' }}
                      >
                        <Text size="2" style={{ color: 'var(--slate-11)' }}>
                          {t('shareSidebar.noResults')}
                        </Text>
                      </Flex>
                    )}
                </>
              )}
            </Box>

            {/* Footer */}
            <Flex
              align="center"
              justify="end"
              gap="2"
              style={{
                padding: '12px 16px',
                borderTop: '1px solid var(--olive-3)',
                flexShrink: 0,
              }}
            >
              <Button
                variant="outline"
                color="gray"
                size="2"
                onClick={() => onOpenChange(false)}
              >
                {canAdd ? t('action.cancel') : t('common.close')}
              </Button>

              {canAdd && (
              <LoadingButton
                variant="solid"
                size="2"
                onClick={handleShare}
                disabled={selectedItems.length === 0 || selectedItems.some((s) => s.isInvalid) || blockedByCheck}
                loading={isSubmitting}
                loadingLabel={t('shareSidebar.sharing')}
              >
                {t('action.share')}
              </LoadingButton>
              )}
            </Flex>
          </Flex>
        )}
        <AlertDialog.Root open={pendingRemoval !== null} onOpenChange={(next) => !next && setPendingRemoval(null)}>
          {/* In the drawer's layer too, or it opens under the drawer's overlay where nothing in it can be clicked. */}
          <AlertDialog.Content className={layerClassName} style={{ maxWidth: '26rem' }}>
            <AlertDialog.Title size="3">{t('shareSidebar.removeConfirmTitle')}</AlertDialog.Title>
            <AlertDialog.Description size="2">
              {t(
                pendingRemoval?.type === 'team'
                  ? 'shareSidebar.removeConfirmTeamDescription'
                  : 'shareSidebar.removeConfirmDescription',
                {
                  name: pendingRemoval?.name ?? t('shareSidebar.member'),
                  target: adapter.entityName
                    ? t('shareSidebar.removeTargetNamed', { entityName: adapter.entityName })
                    : t(REMOVE_TARGET_KEYS[adapter.entityType] ?? 'shareSidebar.removeTarget.default'),
                }
              )}
            </AlertDialog.Description>
            {pendingRemoval && (
              <Flex
                direction="column"
                gap="2"
                mt="3"
                data-testid="remove-access-member"
                style={{
                  padding: 'var(--space-3)',
                  border: '1px solid var(--olive-3)',
                  borderRadius: 'var(--radius-3)',
                  background: 'var(--olive-2)',
                }}
              >
                <ShareableRow
                  type={pendingRemoval.type === 'user' ? 'member' : 'team'}
                  name={pendingRemoval.name}
                  subtitle={
                    pendingRemoval.type === 'team'
                      ? pendingRemoval.memberCount != null
                        ? t('shareSidebar.memberCount', { count: pendingRemoval.memberCount })
                        : t('shareSidebar.team')
                      : pendingRemoval.email
                  }
                  avatarUrl={pendingRemoval.avatarUrl}
                  isServiceAccount={pendingRemoval.isServiceAccount}
                />
                {adapter.supportsRoles && (pendingRemoval.type === 'user' || adapter.teamsHaveRoles) && (
                  <Text size="1" style={{ color: 'var(--slate-11)' }}>
                    {t('shareSidebar.removeConfirmCurrentAccess', {
                      role: (adapter.roleOptions?.labels ?? roleLabels)[pendingRemoval.role]?.label ?? pendingRemoval.role,
                    })}
                  </Text>
                )}
              </Flex>
            )}
            <Flex gap="2" justify="end" mt="4">
              <AlertDialog.Cancel>
                <Button variant="outline" color="gray">
                  {t('action.cancel')}
                </Button>
              </AlertDialog.Cancel>
              <AlertDialog.Action>
                <Button
                  color="red"
                  onClick={() => {
                    if (pendingRemoval) void removeMemberNow(pendingRemoval.id, pendingRemoval.type);
                    setPendingRemoval(null);
                  }}
                >
                  {t('action.remove')}
                </Button>
              </AlertDialog.Action>
            </Flex>
          </AlertDialog.Content>
        </AlertDialog.Root>
      </Dialog.Content>
    </Dialog.Root>
  );
}
