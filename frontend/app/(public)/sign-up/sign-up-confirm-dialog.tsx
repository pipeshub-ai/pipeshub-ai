'use client';

import React from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { Card } from '@/app/components/ui/card';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';

export interface SignUpConfirmDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  email: string;
  onConfirm: () => void;
}

/** Asked before a workspace is created: what its first admin may do, and which address signs in. */
export function SignUpConfirmDialog({ open, onOpenChange, email, onConfirm }: SignUpConfirmDialogProps) {
  const { t } = useTranslation();
  return (
    <ConfirmationDialog
      open={open}
      onOpenChange={onOpenChange}
      title={t('auth.signUp.confirmDialog.title')}
      confirmVariant="primary"
      cancelLabel={t('auth.signUp.confirmDialog.cancelButton')}
      confirmLabel={t('auth.signUp.confirmDialog.signUpButton')}
      onConfirm={() => {
        onOpenChange(false);
        onConfirm();
      }}
      message={
        <Flex direction="column" gap="3">
          <Text size="2">{t('auth.signUp.confirmDialog.description')}</Text>
          <Card surface="subtle" padding="sm">
            <Text as="div" size="2" weight="medium" mb="1" style={{ color: 'var(--text-primary)' }}>
              {t('auth.signUp.confirmDialog.permissionsTitle')}
            </Text>
            <Text size="2">{t('auth.signUp.confirmDialog.permissionsBody')}</Text>
          </Card>
          <Text size="2">
            {t('auth.signUp.confirmDialog.emailNotePre')}{' '}
            <Text weight="medium" style={{ color: 'var(--text-primary)' }}>
              {email}
            </Text>{' '}
            {t('auth.signUp.confirmDialog.emailNotePost')}
          </Text>
        </Flex>
      }
    />
  );
}
