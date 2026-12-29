'use client';

import React, { useEffect, useState, useCallback, useMemo, useRef } from 'react';
import { Box, Flex, Text, Tooltip } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Badge } from '@/app/components/ui/badge';
import { pressable } from '@/app/components/ui/pressable';
import { useTranslation } from 'react-i18next';
import { useAuthStore } from '@/config';
import { useToastStore } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api';
import {
  WorkspaceRightPanel,
  FormField,
  SearchableCheckboxDropdown,
  AvatarCell,
  PaginatedMembersList,
  ConfirmationDialog,
} from '../../components';
import { useWorkspaceDrawerNestedModalHost } from '../../components/workspace-right-panel';
import type { CheckboxOption, PaginatedMembersListHandle } from '../../components';
import { useGroupsStore } from '../store';
import { GroupsApi } from '../api';
import { groupSaveRefusalMessage } from '../save-error';
import { workspaceNameProblem } from '../../name-rules';
import { fieldErrorsOf } from '@/lib/api/api-error';
import { hasLockedGroupName, isSystemGroup } from '../types';
import type { GroupUser } from '../types';
import { usePaginatedUserOptions } from '../../hooks/use-paginated-user-options';
import { GroupNameInput } from './group-name-input';

// ========================================
// Component
// ========================================

export function GroupDetailSidebar({
  onUpdateSuccess,
}: {
  onUpdateSuccess?: () => void;
}) {
  const { t } = useTranslation();
  const currentUser = useAuthStore((s) => s.user);
  const addToast = useToastStore((s) => s.addToast);

  const {
    isDetailPanelOpen,
    detailGroup,
    isEditMode,
    editGroupName,
    editAddUserIds,
    isSavingEdit,
    closeDetailPanel,
    enterEditMode,
    exitEditMode,
    setEditGroupName,
    setEditAddUserIds,
    setIsSavingEdit,
    setDetailGroup,
  } = useGroupsStore();

  const [isDeleting, setIsDeleting] = useState(false);
  // Group members list (paginated via PaginatedMembersList component)
  const membersListRef = useRef<PaginatedMembersListHandle>(null);
  const [groupMembers, setGroupMembers] = useState<GroupUser[]>([]);

  const fetchGroupMembersFn = useCallback(
    async (search: string | undefined, page: number, limit: number) => {
      if (!detailGroup) return { items: [] as GroupUser[], totalCount: 0 };
      const { users, totalCount } = await GroupsApi.getGroupUsers(detailGroup._id, { page, limit, search });
      return { items: users, totalCount };
    },
    [detailGroup]
  );

  // Track user IDs marked for removal (deferred until Save Edits)
  const [pendingRemoveUserIds, setPendingRemoveUserIds] = useState<Set<string>>(
    new Set()
  );

  // Reset pending removals when edit mode changes or panel closes
  useEffect(() => {
    if (!isEditMode || !isDetailPanelOpen) {
      setPendingRemoveUserIds(new Set());
    }
  }, [isEditMode, isDetailPanelOpen]);

  // ── Paginated user options for add-users dropdown ──
  const {
    options: userOptions,
    isLoading: userFilterLoading,
    hasMore: userFilterHasMore,
    onSearch: handleUserSearch,
    onLoadMore: handleUserLoadMore,
  } = usePaginatedUserOptions({
    enabled: isDetailPanelOpen && isEditMode,
    idField: 'userId',
      // Service accounts are offered here, each marked, because membership is
    // how one is given anything to read — the create panel tells an
    // administrator to grant access through groups and teams.
    includeServiceAccounts: true,
    serviceAccountBadge: t('workspace.serviceAccounts.memberBadge'),
  });

  // Exclude already-added members from the options
  const availableUserOptions: CheckboxOption[] = useMemo(() => {
    if (!detailGroup) return [];
    const memberIds = new Set(groupMembers.map((u) => u._id));
    return userOptions.filter((o) => !memberIds.has(o.id));
  }, [userOptions, groupMembers, detailGroup]);

  // Toggle a user for pending removal (deferred — applied on Save Edits)
  const handleRemoveUser = useCallback(
    (userId: string) => {
      setPendingRemoveUserIds((prev) => {
        const next = new Set(prev);
        if (next.has(userId)) {
          next.delete(userId); // Un-mark if clicked again
        } else {
          next.add(userId);
        }
        return next;
      });
    },
    []
  );

  // A confirmation belongs to the group it was opened for: it shows only while the panel is open on that group, so a
  // closed panel (Back, Escape) or another group never renders it, not even for the commit before the reset below.
  // A failed delete changes neither, so the confirmation stays open for a retry.
  const detailGroupId = detailGroup?._id;
  const [deleteConfirmGroupId, setDeleteConfirmGroupId] = useState<string | null>(null);
  const isDeleteConfirmOpen = isDetailPanelOpen && !!detailGroupId && deleteConfirmGroupId === detailGroupId;
  const setIsDeleteConfirmOpen = useCallback(
    (open: boolean) => setDeleteConfirmGroupId(open ? detailGroupId ?? null : null),
    [detailGroupId]
  );
  // Drop it for good, so returning to the same group later does not bring it back.
  useEffect(() => {
    setDeleteConfirmGroupId(null);
  }, [isDetailPanelOpen, detailGroupId]);
  const nestedModalHost = useWorkspaceDrawerNestedModalHost(isDetailPanelOpen);

  // Handle deleting the group
  const handleDeleteGroup = useCallback(async () => {
    if (!detailGroup) return;

    setIsDeleting(true);
    try {
      await GroupsApi.deleteGroup(detailGroup._id);

      addToast({
        variant: 'success',
        title: t('workspace.groups.edit.deleteSuccess', 'Group deleted'),
        description: t(
          'workspace.groups.edit.deleteSuccessDescription',
          {
            name: detailGroup.name,
            defaultValue: `"${detailGroup.name}" has been deleted`,
          }
        ),
        duration: 3000,
      });

      setIsDeleteConfirmOpen(false);
      closeDetailPanel();
      onUpdateSuccess?.();
    } catch (error) {
      toastApiFailure(error, t('workspace.groups.edit.deleteError', 'Failed to delete group'));
    } finally {
      setIsDeleting(false);
    }
  }, [detailGroup, closeDetailPanel, onUpdateSuccess, addToast, t]);

  // Handle saving edits (add new users)
  const handleSaveEdits = useCallback(async () => {
    if (!detailGroup) return;

    setIsSavingEdit(true);
    try {
      // Remove pending users
      if (pendingRemoveUserIds.size > 0) {
        await GroupsApi.removeUsersFromGroups(
          Array.from(pendingRemoveUserIds),
          [detailGroup._id]
        );
      }

      // Add newly selected users
      if (editAddUserIds.length > 0) {
        await GroupsApi.addUsersToGroups(editAddUserIds, [detailGroup._id]);
      }

      // Rename group only when editable and actually changed.
      // The backend rejects PUT on admin/everyone groups outright, so calling
      // updateGroup unconditionally would 403 even when only members changed.
      const nextName = editGroupName.trim();
      if (
        !hasLockedGroupName(detailGroup) &&
        nextName &&
        nextName !== detailGroup.name
      ) {
        await GroupsApi.updateGroup(detailGroup._id, { name: nextName });
      }

      // Refresh the group data and members
      const updatedGroup = await GroupsApi.getGroup(detailGroup._id);
      setDetailGroup(updatedGroup);
      membersListRef.current?.refresh();

      addToast({
        variant: 'success',
        title: t('workspace.groups.edit.saveSuccess', 'Group updated!'),
        description: t(
          'workspace.groups.edit.saveSuccessDescription',
          {
            name: detailGroup.name,
            defaultValue: `Changes to '${detailGroup.name}' saved successfully`,
          }
        ),
        duration: 3000,
      });

      exitEditMode();
      onUpdateSuccess?.();
    } catch (error) {
      // A reason the server pinned to the name shows on the field, not as a toast.
      const nameReason = fieldErrorsOf(error).name;
      if (nameReason) {
        setNameServerError(nameReason);
      } else {
        addToast({
          variant: 'error',
          title: t(
            'workspace.groups.edit.saveError',
            'Failed to update group'
          ),
          description: groupSaveRefusalMessage(error),
          duration: 5000,
        });
      }
    } finally {
      setIsSavingEdit(false);
    }
  }, [
    detailGroup,
    pendingRemoveUserIds,
    editAddUserIds,
    editGroupName,
    setIsSavingEdit,
    setDetailGroup,
    exitEditMode,
    onUpdateSuccess,
    addToast,
    t,
  ]);

  // Handle footer action
  const handlePrimaryClick = useCallback(() => {
    if (isEditMode) {
      handleSaveEdits();
    } else {
      enterEditMode();
    }
  }, [isEditMode, handleSaveEdits, enterEditMode]);

  const handleSecondaryClick = useCallback(() => {
    if (isEditMode) {
      exitEditMode();
    } else {
      closeDetailPanel();
    }
  }, [isEditMode, exitEditMode, closeDetailPanel]);

  const panelTitle = detailGroup?.name || 'Group';
  const systemGroup = detailGroup ? isSystemGroup(detailGroup) : false;
  const isNameLocked = detailGroup ? hasLockedGroupName(detailGroup) : false;
  const canEditName = isEditMode && !isNameLocked;
  // Block Save Edits when the name is editable but cleared — otherwise the
  // empty name is silently ignored while member changes still go through.
  // Same rule as a team name; the server's own answer (say, a name already in
  // use) shows on the field until the name changes.
  const [nameServerError, setNameServerError] = useState<string | undefined>(undefined);
  const nameProblem = canEditName ? workspaceNameProblem(editGroupName, t) : undefined;
  const nameError = nameServerError ?? nameProblem;
  const isNameInvalid = Boolean(nameProblem);

  const deleteButton = (
    <Button
      intent="dangerQuiet"
      size="sm"
      onClick={() => setIsDeleteConfirmOpen(true)}
      loading={isDeleting}
      disabled={systemGroup}
      loadingLabel={t('workspace.groups.edit.deleting', 'Deleting...')}
    >
      {t('workspace.groups.edit.deleteButton', 'Delete group')}
    </Button>
  );

  return (
    <WorkspaceRightPanel
      open={isDetailPanelOpen}
      onOpenChange={(open) => {
        if (!open) closeDetailPanel();
      }}
      title={panelTitle}
      icon="group"
      primaryLabel={
        isEditMode
          ? t('workspace.groups.edit.save', 'Save Edits')
          : t('workspace.groups.edit.edit', 'Edit group')
      }
      secondaryLabel={t('workspace.groups.edit.cancel', 'Cancel')}
      primaryDisabled={isEditMode && (isSavingEdit || isNameInvalid)}
      primaryLoading={isSavingEdit}
      onPrimaryClick={handlePrimaryClick}
      onSecondaryClick={handleSecondaryClick}
    >
      {/* Main card containing form + sections */}
      <Box
        style={{
          backgroundColor: 'var(--surface-subtle)',
          border: '1px solid var(--border-subtle)',
          borderRadius: 'var(--radius-2)',
          padding: 'var(--space-4)',
          display: 'flex',
          flexDirection: 'column',
          gap: 'var(--space-4)',
        }}
      >
        {/* Group Name */}
        <FormField
          label={t('workspace.groups.detail.nameLabel', 'Group Name')}
          required={canEditName}
          error={nameError}
        >
          {isNameLocked ? (
            <Tooltip
              content={t(
                'workspace.groups.edit.lockedNameTooltip',
                'The admin and everyone group names are system-defined and cannot be changed'
              )}
            >
              <span style={{ display: 'block', width: '100%' }}>
                <GroupNameInput
                  ariaLabel={t('workspace.groups.detail.nameLabel', 'Group Name')}
                  value={isEditMode ? editGroupName : detailGroup?.name ?? ''}
                  canEditName={canEditName}
                  onChange={(value) => {
                    setEditGroupName(value);
                    setNameServerError(undefined);
                  }}
                />
              </span>
            </Tooltip>
          ) : (
            <GroupNameInput
              ariaLabel={t('workspace.groups.detail.nameLabel', 'Group Name')}
              value={isEditMode ? editGroupName : detailGroup?.name ?? ''}
              canEditName={canEditName}
              onChange={(value) => {
                setEditGroupName(value);
                setNameServerError(undefined);
              }}
            />
          )}
        </FormField>

        {/* Users section box */}
        <Box
          style={{
            backgroundColor: 'var(--surface-subtle)',
            border: '1px solid var(--border-subtle)',
            borderRadius: 'var(--radius-2)',
            padding: 'var(--space-4)',
            display: 'flex',
            flexDirection: 'column',
            gap: 'var(--space-4)',
          }}
        >
          <Text
            size="2"
            weight="medium"
            style={{ color: 'var(--text-primary)' }}
          >
            {t('workspace.groups.detail.users', 'Users')}
          </Text>

          <PaginatedMembersList<GroupUser>
            key={detailGroup?._id}
            ref={membersListRef}
            fetcher={fetchGroupMembersFn}
            keyExtractor={(u) => u._id}
            searchPlaceholder={t('workspace.groups.detail.searchUsers', 'Search users...')}
            emptyText={t('workspace.groups.detail.noUsers', 'No users in this group')}
            onFetched={(items) => setGroupMembers(items)}
            renderItem={(user) => {
              const isPendingRemove = pendingRemoveUserIds.has(user._id);
              return (
                <Flex
                  align="center"
                  justify="between"
                  style={{
                    opacity: isPendingRemove ? 0.5 : 1,
                    transition: 'opacity var(--motion-micro) var(--motion-ease)',
                  }}
                >
                  <AvatarCell
                    name={user.fullName || user.email || 'Unknown'}
                    email={user.email ?? undefined}
                    avatarSize={32}
                    isSelf={user._id === currentUser?.id}
                    profilePicture={user.profilePicture ?? undefined}
                  />
                  {isEditMode && (
                    <Text
                      size="1"
                      {...pressable(() => handleRemoveUser(user._id))}
                      style={{
                        color: isPendingRemove
                          ? 'var(--accent-11)'
                          : 'var(--red-11)',
                        cursor: 'pointer',
                        flexShrink: 0,
                        fontWeight: 500,
                      }}
                    >
                      {isPendingRemove
                        ? t('workspace.groups.edit.undo', 'Undo')
                        : t('workspace.groups.edit.remove', 'Remove')}
                    </Text>
                  )}
                </Flex>
              );
            }}
          />
        </Box>

        {/* Access Permissions section box */}
        <Box
          style={{
            backgroundColor: 'var(--surface-subtle)',
            border: '1px solid var(--border-subtle)',
            borderRadius: 'var(--radius-2)',
            padding: 'var(--space-4)',
            display: 'flex',
            flexDirection: 'column',
            gap: 'var(--space-4)',
          }}
        >
          <Text
            size="2"
            weight="medium"
            style={{ color: 'var(--text-primary)' }}
          >
            {t('workspace.groups.detail.accessPermissions', 'Access permissions')}
          </Text>
          <Text size="2" style={{ color: 'var(--text-secondary)' }}>
            {t(
              'workspace.groups.detail.accessComingSoon',
              'Access permissions coming soon'
            )}
          </Text>
        </Box>

        {/* Add Users section box (edit mode only) */}
        {isEditMode && (
          <Box
            style={{
              backgroundColor: 'var(--surface-subtle)',
              border: '1px solid var(--border-subtle)',
              borderRadius: 'var(--radius-2)',
              padding: 'var(--space-4)',
              display: 'flex',
              flexDirection: 'column',
              gap: 'var(--space-2)',
            }}
          >
            <Flex align="center" justify="between">
              <Text
                size="2"
                weight="medium"
                style={{ color: 'var(--text-primary)' }}
              >
                {t('workspace.groups.edit.addUsersLabel', 'Add Users')}
              </Text>
              <Badge>
                {t('workspace.common.selected', { count: editAddUserIds.length, defaultValue: '{{count}} Selected' })}
              </Badge>
            </Flex>
            <SearchableCheckboxDropdown
              options={availableUserOptions}
              selectedIds={editAddUserIds}
              onSelectionChange={setEditAddUserIds}
              placeholder={t(
                'workspace.groups.edit.addUsersPlaceholder',
                'Search or select user(s) to add to this group'
              )}
              emptyText={t('workspace.common.noUsersAvailable', 'No users available')}
              showAvatar
              onSearch={handleUserSearch}
              onLoadMore={handleUserLoadMore}
              isLoadingMore={userFilterLoading}
              hasMore={userFilterHasMore}
            />
          </Box>
        )}
      </Box>

      {/* Delete Group section (edit mode only) — separate box */}
      {isEditMode && (
        <Box
          style={{
            marginTop: 'var(--space-4)',
            padding: 'var(--space-4)',
            backgroundColor: 'var(--surface-subtle)',
            border: '1px solid var(--border-subtle)',
            borderRadius: 'var(--radius-2)',
          }}
        >
          <Flex align="center" justify="between">
            <Flex direction="column" gap="1">
              <Text size="3" weight="medium" style={{ color: 'var(--text-primary)' }}>
                {t('workspace.groups.edit.deleteTitle', {
                  name: detailGroup?.name,
                  defaultValue: `Delete '${detailGroup?.name}' Group`,
                })}
              </Text>
              <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                {t(
                  'workspace.groups.edit.deleteDescription',
                  'Permanently remove this group from the workspace'
                )}
              </Text>
            </Flex>
            {systemGroup ? (
              <Tooltip content={t('workspace.groups.actions.deleteSystemTooltip', 'Only custom groups can be deleted')}>
                <span style={{ display: 'inline-flex' }}>{deleteButton}</span>
              </Tooltip>
            ) : (
              deleteButton
            )}
          </Flex>
        </Box>
      )}

      <ConfirmationDialog
        open={isDeleteConfirmOpen}
        returnFocus
        onOpenChange={(open) => {
          if (!open && !isDeleting) setIsDeleteConfirmOpen(false);
        }}
        title={t('workspace.groups.actions.deleteConfirmTitle', 'Delete group?')}
        message={t('workspace.groups.actions.deleteConfirmMessage', {
          name: detailGroup?.name ?? '',
          defaultValue:
            '"{{name}}" will be deleted and its members will lose the permissions it gives them. This can\'t be undone.',
        })}
        confirmLabel={t('workspace.groups.actions.deleteConfirmButton', 'Delete group')}
        cancelLabel={t('common.cancel', 'Cancel')}
        confirmVariant="danger"
        isLoading={isDeleting}
        confirmLoadingLabel={t('workspace.groups.actions.deleting', 'Deleting…')}
        onConfirm={() => void handleDeleteGroup()}
        container={nestedModalHost}
      />
    </WorkspaceRightPanel>
  );
}
