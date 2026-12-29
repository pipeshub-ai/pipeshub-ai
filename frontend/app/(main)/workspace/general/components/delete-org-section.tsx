'use client';

import React, { useCallback, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { DestructiveTypedConfirmationDialog } from '../../components/destructive-typed-confirmation-dialog';
import { logoutAndRedirect } from '@/config';
import { toast } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { ORG_DELETE_NAME_MISMATCH, reasonCodeOf } from '@/lib/org-deletion';
import { OrgApi } from '../api';

export interface DeleteOrgSectionProps {
  /** The name people know the org by (display name, else registered name). */
  orgName: string;
  /** What the admin types: the registered name (the server checks the same). */
  confirmName: string;
}

/**
 * General › Delete organization: the typed-name delete. Everyone is signed out
 * at once and nothing can bring it back; the stored data goes later, if the
 * server erases at all. The dialog says so before the name is typed.
 */
export function DeleteOrgSection({ orgName, confirmName }: DeleteOrgSectionProps) {
  const { t } = useTranslation();
  const [dialogOpen, setDialogOpen] = useState(false);
  const [deleting, setDeleting] = useState(false);

  const confirmDelete = useCallback(async () => {
    setDeleting(true);
    try {
      await OrgApi.deleteOrg(confirmName);
      logoutAndRedirect();
    } catch (error) {
      setDeleting(false);
      if (reasonCodeOf(error) === ORG_DELETE_NAME_MISMATCH) {
        toast.error(t('orgDeletion.dialog.failed'), { description: t('orgDeletion.dialog.nameMismatch') });
      } else {
        toastApiFailure(error, t('orgDeletion.dialog.failed'));
      }
    }
  }, [confirmName, t]);

  return (
    <Card surface="subtle" data-testid="delete-org-section" style={{ borderColor: 'var(--red-7)' }}>
      <Flex direction="column" gap="1" pb="4" mb="4" style={{ borderBottom: '1px solid var(--red-6)' }}>
        <Text size="3" weight="medium" style={{ color: 'var(--text-primary)' }}>
          {t('orgDeletion.section.title')}
        </Text>
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>
          {t('orgDeletion.section.descriptionNow', { org: orgName })}
        </Text>
      </Flex>
      <Flex
        direction={{ initial: 'column', sm: 'row' }}
        align={{ initial: 'start', sm: 'center' }}
        justify="between"
        gap="3"
        style={{ width: '100%' }}
      >
        <Box style={{ flex: 1, minWidth: 0 }}>
          <Text size="2" weight="medium" style={{ color: 'var(--text-primary)', display: 'block' }}>
            {t('orgDeletion.section.deleteLabel', { org: orgName })}
          </Text>
          <Text
            size="1"
            style={{ color: 'var(--text-secondary)', display: 'block', marginTop: 2 }}
          >
            {t('orgDeletion.section.deleteNow')}
          </Text>
        </Box>
        <Button
          intent="dangerQuiet"
          icon="delete_forever"
          onClick={() => setDialogOpen(true)}
          disabled={confirmName === ''}
        >
          {t('orgDeletion.section.deleteButton')}
        </Button>
      </Flex>

      <DestructiveTypedConfirmationDialog
        open={dialogOpen}
        onOpenChange={setDialogOpen}
        heading={t('orgDeletion.dialog.heading', { org: orgName })}
        headingIcon="warning"
        body={
          <Text size="2" style={{ color: 'var(--text-primary)' }}>
            {t('orgDeletion.dialog.deletedNow', { org: orgName })}
          </Text>
        }
        confirmationKeyword={confirmName}
        confirmInputLabel={t('orgDeletion.dialog.typeToConfirm', { name: confirmName })}
        mismatchHint={t('orgDeletion.dialog.typedMismatch')}
        primaryButtonText={t('orgDeletion.dialog.confirm', { org: orgName })}
        cancelLabel={t('orgDeletion.dialog.keep', { org: orgName })}
        confirmLoadingLabel={t('orgDeletion.dialog.deleting')}
        confirmIcon="delete_forever"
        onConfirm={() => void confirmDelete()}
        isLoading={deleting}
        phoneSheet
      />
    </Card>
  );
}
