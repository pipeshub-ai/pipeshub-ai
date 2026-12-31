'use client';

import React, { useEffect, useState, useCallback, useMemo, useRef } from 'react';
import { Box, Button, Callout, Flex, HoverCard, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useToastStore } from '@/lib/store/toast-store';
import {
  WorkspaceRightPanel,
  FormField,
  TagInput,
  SelectDropdown,
  SearchableCheckboxDropdown,
} from '../../components';
import type { SelectOption, CheckboxOption, TagItem } from '../../components';
import { useUsersStore } from '../store';
import { UsersApi, type InviteAddressStatus } from '../api';
import { GroupsApi } from '../../groups/api';
import {
  USER_ROLES,
  INVITE_ROLE_OPTIONS,
  isAccountBeingDeletedMessage,
  isMaxOrgAdminsErrorMessage,
} from '../../constants';
import { GroupType, type Group } from '../../groups/types';
import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';
import { isProcessedError } from '@/lib/api';
import { missingSetupOf } from '@/lib/api/setup-required';
import {
  validateEmail,
  isSupportedInviteImportFile,
  collectImportCandidates,
  inviteOutcome,
  InviteImportError,
} from '../invite-email';

// ========================================
// Constants
// ========================================

// Sourced from shared constants — cast to SelectOption[] for the dropdown.
const ROLE_OPTIONS: SelectOption[] = INVITE_ROLE_OPTIONS.map((r) => ({
  value: r.value,
  label: r.label,
  description: r.description,
}));

// Matches MAX_BULK_INVITE on the server.
const MAX_IMPORT_EMAILS = 1000;

const SAMPLE_CELL_STYLE: React.CSSProperties = {
  padding: '4px var(--space-2)',
  textAlign: 'left',
  borderBottom: '1px solid var(--olive-4)',
  overflow: 'hidden',
  textOverflow: 'ellipsis',
  whiteSpace: 'nowrap',
};

// ========================================
// Component
// ========================================

export function InviteUsersSidebar({
  onInviteSuccess,
  isSmtpConfigured = true,
}: {
  onInviteSuccess?: () => void;
  /** False when SMTP creds aren't set up — sending a new invite email would 500 server-side. */
  isSmtpConfigured?: boolean;
}) {
  const { t } = useTranslation();
  const addToast = useToastStore((s) => s.addToast);
  const isAdmin = useUserStore(selectIsAdmin);

  const {
    isInvitePanelOpen,
    inviteEmails,
    inviteRole,
    inviteGroupIds,
    isInviting,
    editingInviteUser,
    closeInvitePanel,
    setInviteEmails,
    setInviteRole,
    setInviteGroupIds,
    setIsInviting,
    resetInviteForm,
  } = useUsersStore();

  const isEditMode = editingInviteUser !== null;

  // Local groups data (transient — not persisted in store)
  const [groups, setGroups] = useState<Group[]>([]);
  const [isLoadingGroups, setIsLoadingGroups] = useState(false);
  const [isImporting, setIsImporting] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);

  // Reset form when panel closes
  useEffect(() => {
    if (!isInvitePanelOpen) {
      resetInviteForm();
      setGroups([]);
    }
  }, [isInvitePanelOpen, resetInviteForm]);

  // Members can only invite as Member — lock the role whenever the panel opens.
  useEffect(() => {
    if (isInvitePanelOpen && !isAdmin) {
      setInviteRole(USER_ROLES.MEMBER);
    }
  }, [isInvitePanelOpen, isAdmin, setInviteRole]);

  // Fetch groups when panel opens (admin-only; groups APIs stay admin-gated)
  useEffect(() => {
    if (!isInvitePanelOpen || !isAdmin) return;

    let cancelled = false;
    const fetchGroups = async () => {
      setIsLoadingGroups(true);
      try {
        const { groups: data } = await GroupsApi.listGroups();
        if (!cancelled) {
          // Filter out system groups and deleted groups
          setGroups(
            data.filter((g) => g.type !== GroupType.EVERYONE && !g.isDeleted)
          );
        }
      } catch {
        // Error handled by global interceptor
      } finally {
        if (!cancelled) setIsLoadingGroups(false);
      }
    };
    fetchGroups();
    return () => {
      cancelled = true;
    };
  }, [isInvitePanelOpen, isAdmin]);

  // In edit mode, pre-populate group selections by matching names from the fetched list.
  // user.userGroups only carries { name, type } — no _id — so we resolve IDs here.
  useEffect(() => {
    if (!isEditMode || !editingInviteUser || groups.length === 0) return;

    const userGroupNames = new Set(
      (editingInviteUser.userGroups ?? [])
        .filter((g) => g.type !== GroupType.EVERYONE && g.type !== GroupType.ADMIN)
        .map((g) => g.name)
    );

    const matchedIds = groups
      .filter((g) => userGroupNames.has(g.name))
      .map((g) => g._id);

    setInviteGroupIds(matchedIds);
  }, [groups, isEditMode]);
  // ^ Only re-run when groups load or edit mode changes. Do NOT add inviteGroupIds
  //   to deps or this will undo manual edits the user makes after opening.

  // Addresses that already have an account in the workspace, found as they are typed so
  // the list can warn before anything is sent. A failed check shows no note;
  // sending still reports who was skipped.
  const checkedAddressesRef = useRef<Record<string, InviteAddressStatus | 'new'>>({});
  const [addressStatus, setAddressStatus] = useState<Record<string, InviteAddressStatus>>({});
  useEffect(() => {
    if (!isInvitePanelOpen) {
      checkedAddressesRef.current = {};
      setAddressStatus({});
    }
  }, [isInvitePanelOpen]);
  useEffect(() => {
    if (!isInvitePanelOpen || isEditMode) return;
    const unchecked = Array.from(
      new Set(
        inviteEmails
          .filter((tag) => tag.isValid !== false)
          .map((tag) => tag.value.toLowerCase()),
      ),
    ).filter((email) => !(email in checkedAddressesRef.current));
    if (unchecked.length === 0) return;
    let cancelled = false;
    const timer = setTimeout(async () => {
      try {
        const found = await UsersApi.checkInviteStatus(unchecked);
        if (cancelled) return;
        for (const email of unchecked) {
          checkedAddressesRef.current[email] = found[email] ?? 'new';
        }
        setAddressStatus((prev) => ({ ...prev, ...found }));
      } catch {
        // No note for these addresses.
      }
    }, 300);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [inviteEmails, isInvitePanelOpen, isEditMode]);
  const addressWarnings = useMemo(() => {
    const notes: Record<string, string> = {};
    for (const [email, status] of Object.entries(addressStatus)) {
      switch (status) {
        case 'member':
          notes[email] = t('workspace.users.invite.warnMember', {
            email,
            defaultValue: `${email} is already a member, so no invite will be sent to this address.`,
          });
          break;
        case 'invited':
          notes[email] = t('workspace.users.invite.warnInvited', {
            email,
            defaultValue: `${email} has already been invited. Sending again will resend their invite.`,
          });
          break;
        case 'removed':
          notes[email] = t('workspace.users.invite.warnRemoved', { email });
          break;
        case 'erasing':
          notes[email] = t('workspace.users.invite.warnErasing', { email });
          break;
      }
    }
    return notes;
  }, [addressStatus, t]);
  // The one line shown for several noted addresses: what blocks the whole
  // invite first, then what brings an old account back.
  const warningsSummary = useMemo(() => {
    const listed = inviteEmails
      .filter((tag) => tag.isValid !== false)
      .map((tag) => tag.value.toLowerCase());
    const erasing = listed.find((email) => addressStatus[email] === 'erasing');
    if (erasing) return addressWarnings[erasing];
    return listed.some((email) => addressStatus[email] === 'removed')
      ? t('workspace.users.invite.warnManyRemoved')
      : t(
          'workspace.users.invite.warnMany',
          'Some addresses are already members or already invited. Members are skipped and pending invites are sent again.'
        );
  }, [inviteEmails, addressStatus, addressWarnings, t]);

  // Form validation. Invalid tags block sending rather than being dropped
  // silently, so what is sent is exactly what the list shows.
  const hasValidEmails = inviteEmails.some((tag) => tag.isValid !== false);
  const invalidEmailCount = inviteEmails.filter(
    (tag) => tag.isValid === false
  ).length;
  const isFormValid =
    hasValidEmails && invalidEmailCount === 0 && Boolean(inviteRole);

  // Edit mode only updates role/groups for an existing pending user — it never
  // sends a new invite email, so it doesn't depend on SMTP being configured.
  const smtpBlocksSend = !isEditMode && !isSmtpConfigured;

  const adminGroupId = groups.find((g) => g.type === GroupType.ADMIN)?._id;
  const isGrantingAdmin =
    inviteRole === USER_ROLES.ADMIN ||
    Boolean(adminGroupId && inviteGroupIds.includes(adminGroupId));

  // Group options for dropdown (everyone already excluded when groups are fetched)
  const groupOptions: CheckboxOption[] = groups.map((g) => ({
    id: g._id,
    label: g.name.charAt(0).toUpperCase() + g.name.slice(1),
  }));

  // Handle submit — create invite or update existing invite
  const handleSubmit = useCallback(async () => {
    if (!isFormValid || smtpBlocksSend) return;

    const validEmails = inviteEmails
      .filter((tag) => tag.isValid !== false)
      .map((tag) => tag.value);

    if (validEmails.length === 0) return;

    setIsInviting(true);
    try {
      if (isEditMode && editingInviteUser) {
        // ── Edit mode: update role + groups for the pending user ──
        const userId = editingInviteUser.userId;
        const currentRole = editingInviteUser.role || USER_ROLES.MEMBER;
        const newRole = inviteRole || USER_ROLES.MEMBER;

        // Update role if changed (stored on User.role, not admin group)
        if (newRole !== currentRole) {
          await UsersApi.updateUser(
            userId,
            {
              role: newRole === USER_ROLES.ADMIN ? 'admin' : 'member',
            },
            { suppressErrorToast: true },
          );
        }

        // Update group memberships
        // Determine current non-system group IDs
        const currentGroupIds = (editingInviteUser.userGroups ?? [])
          .filter((g) => g.type !== GroupType.EVERYONE && g.type !== GroupType.ADMIN)
          .map((g) => g._id ?? '')
          .filter(Boolean);

        const newGroupIds = new Set(inviteGroupIds);
        const currentIds = new Set(currentGroupIds);

        // Groups to add
        const toAdd = inviteGroupIds.filter((id) => !currentIds.has(id));
        // Groups to remove
        const toRemove = currentGroupIds.filter((id: string) => !newGroupIds.has(id));

        if (toAdd.length > 0) {
          await GroupsApi.addUsersToGroups([userId], toAdd);
        }
        if (toRemove.length > 0) {
          await GroupsApi.removeUsersFromGroups([userId], toRemove);
        }

        addToast({
          variant: 'success',
          title: t('workspace.users.invite.editSuccessTitle', 'Invite updated'),
          description: t(
            'workspace.users.invite.editSuccessDescription',
            {
              email: editingInviteUser.email,
              defaultValue: `Invite for ${editingInviteUser.email} has been updated`,
            }
          ),
          duration: 3000,
        });
      } else {
        // ── Create mode: send new invite ──
        const result = await UsersApi.inviteUsers(
          validEmails,
          inviteGroupIds.length > 0 ? inviteGroupIds : undefined,
          isAdmin ? inviteRole || USER_ROLES.MEMBER : USER_ROLES.MEMBER,
        );
        const { sent, alreadyMembers } = inviteOutcome(
          validEmails.length,
          result,
        );

        const singleEmail =
          sent === 1 && validEmails.length === 1 ? validEmails[0] : null;
        const emailDisplay =
          singleEmail ??
          t('workspace.users.invite.userCount', {
            count: sent,
            defaultValue_one: '{{count}} user',
            defaultValue_other: '{{count}} users',
          });
        const sentDescription = result.queued
          ? t('workspace.users.invite.queuedDescription', {
              email: emailDisplay,
              defaultValue: `Emails to ${emailDisplay} are being sent in the background. You'll get a notification if any can't be delivered.`,
            })
          : singleEmail
            ? t('workspace.users.invite.successDescription', {
                email: singleEmail,
                defaultValue: `${singleEmail} has been invited`,
              })
            : t('workspace.users.invite.successDescriptionCount', {
                count: sent,
                defaultValue_one: '{{count}} user has been invited',
                defaultValue_other: '{{count}} users have been invited',
              });
        const skippedDescription =
          alreadyMembers > 0
            ? t('workspace.users.invite.alreadyMembersSkipped', {
                count: alreadyMembers,
                defaultValue_one:
                  '{{count}} address already belongs to a member, so no invite was sent to it.',
                defaultValue_other:
                  '{{count}} addresses already belong to members, so no invites were sent to them.',
              })
            : null;
        addToast({
          variant: alreadyMembers > 0 ? 'info' : 'success',
          title: result.queued
            ? t('workspace.users.invite.queuedTitle', 'Invites queued')
            : t('workspace.users.invite.successTitle', 'Invite sent!'),
          description: skippedDescription
            ? `${sentDescription} ${skippedDescription}`
            : sentDescription,
          duration: skippedDescription ? 7000 : result.queued ? 5000 : 3000,
        });

        // The panel stays open listing only those left out, so the admin sees who they are and can send again.
        const { refused = [], notRestored = [] } = result;
        const leftOut = new Set([...refused, ...notRestored]);
        if (leftOut.size > 0) {
          addToast({
            variant: 'warning',
            title: t('workspace.users.invite.noSeatsTitle'),
            description: [
              // Named only next to people left out for another reason: alone, they are everyone still listed.
              refused.length > 0 &&
                (notRestored.length > 0
                  ? t('workspace.users.invite.noSeatsForDescription', { emails: refused.join(', ') })
                  : (result.refusedReason ?? t('workspace.users.invite.noSeatsDescription'))),
              notRestored.length > 0 &&
                t('workspace.users.invite.notRestoredDescription', { emails: notRestored.join(', ') }),
            ]
              .filter(Boolean)
              .join(' '),
            duration: 10000,
          });
          setInviteEmails(
            inviteEmails.filter((tag) => leftOut.has(tag.value.trim().toLowerCase())),
          );
          onInviteSuccess?.();
          return;
        }
      }

      // Close panel and refresh parent list
      closeInvitePanel();
      onInviteSuccess?.();
    } catch (err: unknown) {
      // A setup refusal has opened its card above the panel: the form stays as it is, with no error beside it.
      if (missingSetupOf(err) !== null) return;
      const apiMessage = isProcessedError(err) ? err.message : undefined;
      // 409: every address already belongs to an active member, so nothing
      // was sent. Keep the panel open so the list can be changed.
      if (
        !isEditMode &&
        isProcessedError(err) &&
        err.statusCode === 409 &&
        !(isAdmin && isAccountBeingDeletedMessage(apiMessage))
      ) {
        addToast({
          variant: 'info',
          title: t(
            'workspace.users.invite.alreadyMembersTitle',
            'Already members — no invites sent'
          ),
          description: t('workspace.users.invite.alreadyMembersDescription', {
            count: validEmails.length,
            defaultValue_one: 'This address already belongs to an active member.',
            defaultValue_other:
              'Every address already belongs to an active member.',
          }),
          duration: 5000,
        });
      } else if (isMaxOrgAdminsErrorMessage(apiMessage)) {
        addToast({
          variant: 'error',
          title: t(
            'workspace.users.actions.maxAdminsReachedTitle',
            'Cannot add another admin'
          ),
          description: t(
            'workspace.users.actions.maxAdminsReached',
            'An organization can have at most 5 admins.'
          ),
          duration: 5000,
        });
      } else {
        addToast({
          variant: 'error',
          title: isEditMode
            ? t('workspace.users.invite.editError', 'Failed to update invite')
            : t('workspace.users.invite.errorGeneric', 'Failed to send invite'),
          ...(apiMessage ? { description: apiMessage } : {}),
          duration: 5000,
        });
      }
    } finally {
      setIsInviting(false);
    }
  }, [
    isFormValid,
    smtpBlocksSend,
    inviteEmails,
    inviteRole,
    inviteGroupIds,
    isEditMode,
    editingInviteUser,
    groups,
    setInviteEmails,
    setIsInviting,
    closeInvitePanel,
    onInviteSuccess,
    addToast,
    t,
    isAdmin,
  ]);

  // Fills the email box for review rather than inviting straight away — nothing
  // is sent until the user presses Send Invite.
  const handleImportFile = useCallback(
    async (e: React.ChangeEvent<HTMLInputElement>) => {
      const file = e.target.files?.[0];
      e.target.value = '';
      if (!file) return;

      // The picker's `accept` is only a hint: "All files" still lets anything through.
      if (!isSupportedInviteImportFile(file.name)) {
        addToast({
          variant: 'error',
          title: t('workspace.users.invite.importFailed', 'Import failed'),
          description: t(
            'workspace.users.invite.importUnsupportedType',
            'Only .csv, .xlsx and .xls files can be imported.'
          ),
          duration: 5000,
          placement: 'top',
        });
        return;
      }

      setIsImporting(true);
      try {
        // Loaded on demand so the parser stays out of the page bundle.
        const XLSX = await import('xlsx');
        const workbook = XLSX.read(await file.arrayBuffer(), {
          type: 'array',
          codepage: 65001,
          sheetRows: MAX_IMPORT_EMAILS + 5,
        });

        const rows: unknown[][] = [];
        workbook.SheetNames.forEach((sheetName) => {
          const sheet = workbook.Sheets[sheetName];
          if (!sheet) return;
          rows.push(
            ...XLSX.utils.sheet_to_json<unknown[]>(sheet, {
              header: 1,
              blankrows: false,
            })
          );
        });
        const { found, tooLong } = collectImportCandidates(
          rows,
          MAX_IMPORT_EMAILS
        );

        if (found.length === 0) {
          throw new InviteImportError(
            t(
              'workspace.users.invite.importNoEmails',
              'No email addresses found in the file'
            )
          );
        }
        if (found.length > MAX_IMPORT_EMAILS) {
          throw new InviteImportError(
            t('workspace.users.invite.importTooMany', {
              defaultValue: 'File exceeds the {{max}}-user limit',
              max: MAX_IMPORT_EMAILS,
            })
          );
        }

        const { isInvitePanelOpen: stillOpen, inviteEmails: current } =
          useUsersStore.getState();
        if (!stillOpen) return;

        const seen = new Set(
          current.map((tag) => tag.value.trim().toLowerCase())
        );
        const added: TagItem[] = [];
        found.forEach((raw) => {
          const value = raw.toLowerCase();
          if (seen.has(value)) return;
          seen.add(value);
          added.push({
            id: `tag-import-${added.length}-${Math.random().toString(36).slice(2, 7)}`,
            value,
            isValid: validateEmail(value) === null,
          });
        });

        if (added.length === 0) {
          throw new InviteImportError(
            t(
              'workspace.users.invite.importAllDuplicates',
              'Every address in the file is already listed'
            )
          );
        }

        if (current.length + added.length > MAX_IMPORT_EMAILS) {
          throw new InviteImportError(
            t('workspace.users.invite.importTooMany', {
              defaultValue: 'File exceeds the {{max}}-user limit',
              max: MAX_IMPORT_EMAILS,
            })
          );
        }

        setInviteEmails([...current, ...added]);

        const invalidTagCount = added.filter((tag) => !tag.isValid).length;
        const invalidCount = invalidTagCount + tooLong;
        const duplicateCount = found.length - added.length;
        // Import toasts go to the top so they don't sit over the panel's
        // Cancel / Send Invite footer while the list is being reviewed.
        addToast({
          variant: 'success',
          title: t('workspace.users.invite.importLoaded', {
            defaultValue: '{{count}} address(es) added',
            count: added.length,
          }),
          description: t(
            'workspace.users.invite.importLoadedDescription',
            'Review the list, then press Send Invite.'
          ),
          duration: 4000,
          placement: 'top',
        });
        if (invalidCount > 0 || duplicateCount > 0) {
          const markedDescription = t(
            'workspace.users.invite.importSkippedDescription',
            'Invalid entries are marked in the list — remove them before sending.'
          );
          const tooLongDescription = t(
            'workspace.users.invite.importTooLongSkipped',
            {
              count: tooLong,
              defaultValue_one:
                '{{count}} entry longer than 254 characters was left out.',
              defaultValue_other:
                '{{count}} entries longer than 254 characters were left out.',
            }
          );
          addToast({
            variant: 'warning',
            title: t('workspace.users.invite.importSkipped', {
              defaultValue:
                '{{invalid}} invalid, {{duplicate}} duplicate address(es)',
              invalid: invalidCount,
              duplicate: duplicateCount,
            }),
            description:
              invalidTagCount > 0 && tooLong > 0
                ? `${markedDescription} ${tooLongDescription}`
                : tooLong > 0
                  ? tooLongDescription
                  : markedDescription,
            duration: 6000,
            placement: 'top',
          });
        }
      } catch (err) {
        // Only our own messages are shown as-is; a parser failure (e.g. a
        // corrupt .xlsx reporting "Unsupported ZIP encryption") means nothing
        // to the person importing.
        addToast({
          variant: 'error',
          title: t('workspace.users.invite.importFailed', 'Import failed'),
          description:
            err instanceof InviteImportError
              ? err.message
              : t(
                  'workspace.users.invite.importFailedDescription',
                  'Could not read the file. Upload a valid CSV or Excel file.'
                ),
          duration: 5000,
          placement: 'top',
        });
      } finally {
        setIsImporting(false);
      }
    },
    [inviteEmails, setInviteEmails, addToast, t]
  );

  // Panel title & button labels change in edit mode
  const panelTitle = isEditMode
    ? t('workspace.users.invite.editTitle', 'Edit Invite')
    : t('workspace.users.invite.title');

  const primaryLabel = isEditMode
    ? t('workspace.users.invite.update', 'Update Invite')
    : t('workspace.users.invite.send', 'Send Invite');

  const invalidEmailsHint =
    invalidEmailCount > 0
      ? t('workspace.users.invite.invalidBlocksSend', {
          count: invalidEmailCount,
          defaultValue_one:
            '{{count}} invalid address is marked in red. Fix or remove it to send invites.',
          defaultValue_other:
            '{{count}} invalid addresses are marked in red. Fix or remove them to send invites.',
        })
      : undefined;

  const primaryTooltip = smtpBlocksSend
    ? t(
        'workspace.users.invite.smtpNotConfiguredTooltip',
        'SMTP is not configured. Set up email settings before sending invites.'
      )
    : invalidEmailsHint;

  return (
    <WorkspaceRightPanel
      open={isInvitePanelOpen}
      onOpenChange={(open) => {
        if (!open) closeInvitePanel();
      }}
      title={panelTitle}
      icon={isEditMode ? 'edit' : 'person_add_alt'}
      headerActions={
        !isEditMode ? (
          <>
            <input
              ref={fileInputRef}
              type="file"
              accept=".csv,.xlsx,.xls"
              style={{ display: 'none' }}
              onChange={handleImportFile}
            />
            <HoverCard.Root>
              <HoverCard.Trigger>
                <Button
                  variant="outline"
                  color="gray"
                  size="2"
                  disabled={isImporting}
                  onClick={() => fileInputRef.current?.click()}
                  style={{ cursor: isImporting ? 'default' : 'pointer' }}
                >
                  <MaterialIcon name="upload" size={16} />
                  {t('workspace.users.invite.import', 'Import')}
                </Button>
              </HoverCard.Trigger>
              <HoverCard.Content size="2" maxWidth="330px">
                <Flex direction="column" gap="2">
                  <Text size="2" weight="medium">
                    {t(
                      'workspace.users.invite.importFormatTitle',
                      'CSV or Excel — any layout works'
                    )}
                  </Text>
                  <Box
                    style={{
                      border: '1px solid var(--olive-5)',
                      borderRadius: 'var(--radius-2)',
                      overflow: 'hidden',
                    }}
                  >
                    <table
                      style={{
                        width: '100%',
                        borderCollapse: 'collapse',
                        tableLayout: 'fixed',
                      }}
                    >
                      <thead>
                        <tr style={{ backgroundColor: 'var(--olive-3)' }}>
                          <th style={SAMPLE_CELL_STYLE}>
                            <Text size="1" weight="medium">
                              email
                            </Text>
                          </th>
                        </tr>
                      </thead>
                      <tbody>
                        {['alice@acme.com', 'bob@acme.com'].map((email) => (
                          <tr key={email}>
                            <td style={SAMPLE_CELL_STYLE}>
                              <Text size="1">{email}</Text>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </Box>
                  <Flex direction="column" gap="1">
                    {[
                      t(
                        'workspace.users.invite.importHintHeader',
                        'Header row optional — extra columns ignored'
                      ),
                      t(
                        'workspace.users.invite.importHintLimit',
                        'Up to 1000 users per file (.csv, .xlsx, .xls)'
                      ),
                    ].map((hint) => (
                      <Text key={hint} size="1" color="gray">
                        • {hint}
                      </Text>
                    ))}
                  </Flex>
                </Flex>
              </HoverCard.Content>
            </HoverCard.Root>
          </>
        ) : undefined
      }
      primaryLabel={primaryLabel}
      secondaryLabel={t('workspace.users.invite.cancel', 'Cancel')}
      primaryDisabled={!isFormValid || smtpBlocksSend}
      primaryLoading={isInviting}
      primaryTooltip={primaryTooltip}
      onPrimaryClick={handleSubmit}
    >
      {/* Form card */}
      <Box
        style={{
          backgroundColor: 'var(--olive-2)',
          border: '1px solid var(--olive-3)',
          borderRadius: 'var(--radius-2)',
          padding: 'var(--space-4)',
          display: 'flex',
          flexDirection: 'column',
          gap: 'var(--space-5)',
        }}
      >
        {/* Email input */}
        <FormField label={t('workspace.users.invite.emailLabel', 'Invite to')} required={!isEditMode}>
          <TagInput
            tags={inviteEmails}
            onTagsChange={isEditMode ? undefined : setInviteEmails}
            placeholder={
              isEditMode
                ? ''
                : t(
                    'workspace.users.invite.emailPlaceholder',
                    'Enter one or more email addresses'
                  )
            }
            validate={validateEmail}
            disabled={isEditMode}
            error={isEditMode ? undefined : invalidEmailsHint}
            warnings={isEditMode ? undefined : addressWarnings}
            warningsSummary={warningsSummary}
          />
        </FormField>

        {/* Role dropdown */}
        <FormField label={t('workspace.users.invite.roleLabel')}>
          <SelectDropdown
            value={isAdmin ? inviteRole : USER_ROLES.MEMBER}
            onChange={setInviteRole}
            options={
              isAdmin
                ? ROLE_OPTIONS
                : ROLE_OPTIONS.filter((r) => r.value === USER_ROLES.MEMBER)
            }
            disabled={!isAdmin}
            placeholder={t(
              'workspace.users.invite.rolePlaceholder',
              'Assign team member role'
            )}
          />
          {isGrantingAdmin ? (
            <Box mt="2">
              <Callout.Root color="amber" variant="soft" size="1" role="alert">
                <Callout.Icon>
                  <MaterialIcon name="warning" size={16} />
                </Callout.Icon>
                <Callout.Text size="1" style={{ lineHeight: 1.45 }}>
                  {t('workspace.users.invite.adminGroupWarning', {
                    defaultValue:
                      'Everyone invited here becomes a full org admin — including every address imported from a file. Admins can manage users, groups and org settings.',
                  })}
                </Callout.Text>
              </Callout.Root>
            </Box>
          ) : null}
        </FormField>

        {/* Groups dropdown — Enterprise Edition only */}
        {/* <FormField
          label={t(
            'workspace.users.invite.groupLabel',
            'Add to a User Group'
          )}
          optional
        >
          <SearchableCheckboxDropdown
            options={groupOptions}
            selectedIds={inviteGroupIds}
            onSelectionChange={setInviteGroupIds}
            placeholder={t(
              'workspace.users.invite.groupPlaceholder',
              'Search or select user group(s)'
            )}
            emptyText={
              isLoadingGroups
                ? 'Loading groups...'
                : 'No groups available'
            }
          />
        </FormField> */}
      </Box>
    </WorkspaceRightPanel>
  );
}
