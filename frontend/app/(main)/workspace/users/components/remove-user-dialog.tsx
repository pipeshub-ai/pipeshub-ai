'use client';

import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Checkbox, Flex, Text } from '@radix-ui/themes';
import type { TFunction } from 'i18next';
import { fetchOrgWithLogo } from '@/chat/api';
import { ConfirmationDialog } from '../../components/confirmation-dialog';
import type { User } from '../types';

const K = 'workspace.users.actions';

/** The org's display name, or null until it loads (or when it cannot). */
export function useOrgName(): string | null {
  const [name, setName] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    void fetchOrgWithLogo().then(({ org }) => {
      if (live) setName(org?.shortName || org?.registeredName || null);
    });
    return () => {
      live = false;
    };
  }, []);
  return name;
}

/** What the success toast says, naming the org exactly as the dialog did (`workspace` is what it showed). */
export function removedUserDescription(t: TFunction, target: Pick<User, 'name' | 'email'>, workspace: string): string {
  return t(`${K}.removeSuccessDescription`, { name: target.name || target.email, workspace });
}

interface RemoveUserDialogProps {
  target: User | null;
  /** OAuth apps the person created (they stop working on removal); null or 0 says nothing. */
  oauthAppCount?: number | null;
  isLoading: boolean;
  onClose: () => void;
  /** Gets the org as the dialog named it, so what follows (the toast) names it the same way, and whether the admin
   * chose to leave the person's private items with the removed account instead of taking them over. */
  onConfirm: (workspace: string, deleteData: boolean) => void;
}

/**
 * Asks before a person is removed, naming the org and saying what removal does
 * to their data (CLEANUP-G2). What becomes of private chats, and whether items
 * left with the account are deleted later, depends on the server's settings,
 * which this page doesn't know, so the words promise neither.
 * An admin takes over a team only they owned.
 */
export function RemoveUserDialog({ target, oauthAppCount, isLoading, onClose, onConfirm }: RemoveUserDialogProps) {
  const { t } = useTranslation();
  const orgName = useOrgName();
  const workspace = orgName ?? t(`${K}.removeUserThisOrg`);
  const [deleteData, setDeleteData] = useState(false);
  // Each person starts unticked: the choice is never carried from one removal to the next.
  useEffect(() => setDeleteData(false), [target]);
  return (
    <ConfirmationDialog
      open={!!target}
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
      title={t(`${K}.removeUserTitle`)}
      message={
        <Flex direction="column" gap="2">
          <Text size="2">
            {t(`${K}.removeUserMessage`, {
              email: target?.email || target?.name || '',
              workspace,
            })}
          </Text>
          <Text size="2">{t(`${K}.removeUserErases`)}</Text>
          <Text size="2">{t(`${K}.removeUserSharedChats`)}</Text>
          <Text size="2">{t(`${K}.removeUserTeams`)}</Text>
          {oauthAppCount ? (
            <Text size="2">
              {oauthAppCount === 1
                ? t(`${K}.removeUserOAuthAppsOne`)
                : t(`${K}.removeUserOAuthAppsMany`, { count: oauthAppCount })}
            </Text>
          ) : null}
          <Text as="label" size="2">
            <Flex gap="2" align="start">
              <Checkbox
                checked={deleteData}
                disabled={isLoading}
                onCheckedChange={(checked) => setDeleteData(checked === true)}
                style={{ marginTop: 3 }}
              />
              <Flex direction="column" gap="1">
                <Text weight="medium">{t(`${K}.removeUserDeleteData`)}</Text>
                <Text color="gray">{t(`${K}.removeUserDeleteDataHint`)}</Text>
              </Flex>
            </Flex>
          </Text>
        </Flex>
      }
      confirmLabel={t(`${K}.removeButton`)}
      cancelLabel={t(`${K}.cancelButton`)}
      confirmVariant="danger"
      isLoading={isLoading}
      onConfirm={() => onConfirm(workspace, deleteData)}
    />
  );
}
