'use client';

import React, {
  forwardRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useState,
} from 'react';
import { Box, Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { useToastStore } from '@/lib/store/toast-store';
import { fieldErrorsOf, getUserFacingErrorMessage } from '@/lib/api/api-error';
import {
  FormField,
  LabeledTextArea,
  LabeledTextField,
  SearchableCheckboxDropdown,
  AvatarCell,
  useFormValidation,
} from '@/app/(main)/workspace/components';
import {
  workspaceDescriptionProblem,
  workspaceNameProblem,
} from '@/app/(main)/workspace/name-rules';
import type { CheckboxOption } from '@/app/(main)/workspace/components';
import { usePaginatedUserOptions } from '@/app/(main)/workspace/hooks/use-paginated-user-options';
import { TeamsApi } from '@/app/(main)/workspace/teams/api';
import { TEAM_ROLE_LABELS } from '@/app/(main)/workspace/teams/constants';
import { RoleDropdownMenu } from '@/app/components/share';
import type { Team, TeamMemberRole } from '@/app/(main)/workspace/teams/types';

export interface CreateTeamFormHandle {
  /** Trigger submission. No-op if the form is invalid or already submitting. */
  submit: () => void;
}

export interface CreateTeamFormState {
  isValid: boolean;
  isSubmitting: boolean;
}

interface CreateTeamFormProps {
  /** Called after a team is successfully created. */
  onCreated: (team: Team) => void;
  /** When true, the internal paginated-user fetch is active. Default: true. */
  enabled?: boolean;
  /** Reactive state mirror for callers that render their own footer. */
  onStateChange?: (state: CreateTeamFormState) => void;
}

/**
 * Shared team-creation form body. Used by both the workspace Teams page
 * (inside a WorkspaceRightPanel whose own footer triggers submission) and
 * the share sidebar (inside its own view-stack with a custom footer).
 *
 * Owns all internal state — it resets automatically on unmount.
 * Callers invoke {@link CreateTeamFormHandle.submit} via ref and wire their
 * own footer using {@link CreateTeamFormState} from `onStateChange`.
 */
export const CreateTeamForm = forwardRef<CreateTeamFormHandle, CreateTeamFormProps>(
  function CreateTeamForm({ onCreated, enabled = true, onStateChange }, ref) {
    const { t } = useTranslation();
    const addToast = useToastStore((s) => s.addToast);

    const [teamName, setTeamName] = useState('');
    const [teamDescription, setTeamDescription] = useState('');
    const [selectedUserIds, setSelectedUserIds] = useState<string[]>([]);
    const [memberRoles, setMemberRoles] = useState<Record<string, TeamMemberRole>>({});
    const [defaultRole, setDefaultRole] = useState<TeamMemberRole>('READER');
    const [selectedUserCache, setSelectedUserCache] = useState<Record<string, CheckboxOption>>({});
    const [isSubmitting, setIsSubmitting] = useState(false);

    // Prune role + cache entries when a selected user is removed
    useEffect(() => {
      const idSet = new Set(selectedUserIds);
      setMemberRoles((prev) => {
        let changed = false;
        const next: Record<string, TeamMemberRole> = {};
        for (const [id, role] of Object.entries(prev)) {
          if (idSet.has(id)) next[id] = role;
          else changed = true;
        }
        return changed ? next : prev;
      });
      setSelectedUserCache((prev) => {
        let changed = false;
        const next: Record<string, CheckboxOption> = {};
        for (const [id, opt] of Object.entries(prev)) {
          if (idSet.has(id)) next[id] = opt;
          else changed = true;
        }
        return changed ? next : prev;
      });
    }, [selectedUserIds]);

    // Paginated user options (server-search, UUID ids)
    const {
      options: userOptions,
      isLoading: userFilterLoading,
      hasMore: userFilterHasMore,
      onSearch: handleUserSearch,
      onLoadMore: handleUserLoadMore,
    } = usePaginatedUserOptions({
      enabled,
      idField: 'userId',
          // Service accounts are offered here, each marked, because membership is
      // how one is given anything to read — the create panel tells an
      // administrator to grant access through groups and teams.
      includeServiceAccounts: true,
      serviceAccountBadge: t('workspace.serviceAccounts.memberBadge'),
    });

    // Cache metadata for selected users while they're visible in options
    useEffect(() => {
      if (userOptions.length === 0 || selectedUserIds.length === 0) return;
      const idSet = new Set(selectedUserIds);
      setSelectedUserCache((prev) => {
        let changed = false;
        const next = { ...prev };
        for (const opt of userOptions) {
          if (idSet.has(opt.id) && next[opt.id] !== opt) {
            next[opt.id] = opt;
            changed = true;
          }
        }
        return changed ? next : prev;
      });
    }, [userOptions, selectedUserIds]);

    // Selected users (with metadata) — in selection order, with cache fallback
    const selectedUsersOrdered = useMemo(() => {
      const currentById = new Map(userOptions.map((o) => [o.id, o]));
      return selectedUserIds
        .map((id) => currentById.get(id) ?? selectedUserCache[id])
        .filter((o): o is CheckboxOption => Boolean(o));
    }, [selectedUserIds, userOptions, selectedUserCache]);

    const validation = useFormValidation<'name' | 'description'>({
      name: workspaceNameProblem(teamName, t),
      description: workspaceDescriptionProblem(teamDescription, t),
    });
    const isFormValid = validation.isValid;

    // Mirror reactive state upward for external footer wiring
    useEffect(() => {
      onStateChange?.({ isValid: isFormValid, isSubmitting });
    }, [isFormValid, isSubmitting, onStateChange]);

    const setUserRole = useCallback((userId: string, role: TeamMemberRole) => {
      setMemberRoles((prev) => ({ ...prev, [userId]: role }));
    }, []);

    const removeUser = useCallback((userId: string) => {
      setSelectedUserIds((prev) => prev.filter((id) => id !== userId));
    }, []);

    // A newly-selected user takes the role last chosen under "Apply to all"
    // (Reader at first); a later per-person change stays theirs.
    const handleSelectionChange = useCallback(
      (ids: string[]) => {
        const prevSet = new Set(selectedUserIds);
        const newlyAdded = ids.filter((id) => !prevSet.has(id));
        if (newlyAdded.length > 0) {
          setMemberRoles((prevRoles) => {
            const next = { ...prevRoles };
            for (const id of newlyAdded) {
              if (!(id in next)) next[id] = defaultRole;
            }
            return next;
          });
        }
        setSelectedUserIds(ids);
      },
      [defaultRole, selectedUserIds]
    );

    const applyRoleToAll = useCallback((role: TeamMemberRole) => {
      setDefaultRole(role);
      setMemberRoles((prev) => {
        const next: Record<string, TeamMemberRole> = { ...prev };
        selectedUserIds.forEach((id) => {
          next[id] = role;
        });
        return next;
      });
    }, [selectedUserIds]);

    const handleSubmit = useCallback(async () => {
      if (!isFormValid || isSubmitting) return;
      setIsSubmitting(true);
      try {
        const newTeam = await TeamsApi.createTeam({
          name: teamName.trim(),
          description: teamDescription.trim() || undefined,
          userRoles: selectedUserIds.map((userId) => ({
            userId,
            role: memberRoles[userId] ?? defaultRole,
          })),
        });

        addToast({
          variant: 'success',
          title: t('workspace.teams.create.successTitle', 'Team created!'),
          description: t(
            'workspace.teams.create.successDescription',
            {
              name: newTeam.name,
              defaultValue: `"${newTeam.name}" has been created successfully`,
            }
          ),
          duration: 3000,
        });

        onCreated(newTeam);
      } catch (error) {
        // A reason the server pinned to a field shows on that field, not as a toast.
        const onField = validation.applyServerErrors(fieldErrorsOf(error), [
          'name',
          'description',
        ]);
        if (!onField) {
          addToast({
            variant: 'error',
            title: t('workspace.teams.create.errorGeneric', 'Failed to create team'),
            description: getUserFacingErrorMessage(
              error,
              t('workspace.teams.create.errorDescription', 'Could not create the team. Please try again.')
            ),
            duration: 5000,
          });
        }
      } finally {
        setIsSubmitting(false);
      }
    }, [
      isFormValid,
      isSubmitting,
      validation.applyServerErrors,
      teamName,
      teamDescription,
      selectedUserIds,
      memberRoles,
      defaultRole,
      addToast,
      t,
      onCreated,
    ]);

    useImperativeHandle(ref, () => ({ submit: handleSubmit }), [handleSubmit]);

    return (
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
        {/* Team Name */}
        <FormField
          label={t('workspace.teams.create.nameLabel', 'Team Name')}
          required
          error={validation.errorFor('name')}
        >
          <LabeledTextField
            value={teamName}
            onChange={(e) => {
              setTeamName(e.target.value);
              validation.clearServerError('name');
            }}
            onBlur={() => validation.touch('name')}
            placeholder={t(
              'workspace.teams.create.namePlaceholder',
              'e.g. Product Engineering'
            )}
          />
        </FormField>

        {/* Team Description */}
        <FormField
          label={t('workspace.teams.create.descriptionLabel', 'Team Description')}
          optional
          error={validation.errorFor('description')}
        >
          <LabeledTextArea
            value={teamDescription}
            onChange={(e) => {
              setTeamDescription(e.target.value);
              validation.clearServerError('description');
            }}
            onBlur={() => validation.touch('description')}
            placeholder={t(
              'workspace.teams.create.descriptionPlaceholder',
              'Describe the purpose of this team'
            )}
            rows={4}
            style={{ minHeight: 88 }}
          />
        </FormField>

        {/* Add Members: search to add; the people chosen are listed once, below, each with a role */}
        <Flex direction="column" gap="2">
          <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
            {t('workspace.teams.create.addUsersLabel', 'Add Members')}
          </Text>
          <SearchableCheckboxDropdown
            options={userOptions}
            selectedIds={selectedUserIds}
            onSelectionChange={handleSelectionChange}
            placeholder={t(
              'workspace.teams.create.addUsersPlaceholder',
              'Search or select user(s) to add to this team'
            )}
            emptyText={t('workspace.common.noUsersAvailable', 'No users available')}
            showAvatar
            hideChips
            onSearch={handleUserSearch}
            onLoadMore={handleUserLoadMore}
            isLoadingMore={userFilterLoading}
            hasMore={userFilterHasMore}
          />
        </Flex>

        {selectedUsersOrdered.length > 0 && (
          <Flex
            direction="column"
            style={{ border: '1px solid var(--border-subtle)', borderRadius: 'var(--radius-2)', overflow: 'hidden' }}
          >
            {/* One role for everyone, set from the list's own header: it also becomes the role of people added next. */}
            <Flex
              align="center"
              justify="between"
              gap="2"
              style={{ padding: '6px 8px 6px 12px', backgroundColor: 'var(--fill-muted)' }}
            >
              <Text size="1" weight="medium" style={{ color: 'var(--text-secondary)' }}>
                {t('workspace.common.selected', {
                  count: selectedUserIds.length,
                  defaultValue: '{{count}} Selected',
                })}
              </Text>
              <Flex align="center" gap="2">
                <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                  {t('workspace.teams.create.applyToAll', 'Apply to all')}
                </Text>
                <RoleDropdownMenu
                  role={defaultRole}
                  onRoleChange={(r) => applyRoleToAll(r as TeamMemberRole)}
                  labels={TEAM_ROLE_LABELS}
                />
              </Flex>
            </Flex>
            <Flex
              direction="column"
              className="team-member-scroll-area"
              style={{ maxHeight: 260, overflowY: 'auto' }}
            >
              {selectedUsersOrdered.map((user, i) => {
                const currentRole = memberRoles[user.id] ?? defaultRole;
                return (
                  <Flex
                    key={user.id}
                    align="center"
                    justify="between"
                    gap="2"
                    style={{
                      padding: '8px 8px 8px 12px',
                      borderTop: i === 0 ? undefined : '1px solid var(--border-subtle)',
                    }}
                  >
                    <Box style={{ flex: 1, minWidth: 0 }}>
                      <AvatarCell
                        name={user.label}
                        email={user.subtitle}
                        avatarSize={28}
                        profilePicture={user.profilePicture}
                      />
                    </Box>
                    <Box style={{ flexShrink: 0 }}>
                      <RoleDropdownMenu
                        role={currentRole}
                        onRoleChange={(r) =>
                          setUserRole(user.id, r as TeamMemberRole)
                        }
                        onRemove={() => removeUser(user.id)}
                        labels={TEAM_ROLE_LABELS}
                      />
                    </Box>
                  </Flex>
                );
              })}
            </Flex>
          </Flex>
        )}
      </Box>
    );
  }
);
