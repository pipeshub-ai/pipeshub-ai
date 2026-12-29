'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Flex } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { Notice } from '@/app/components/ui/notice';
import type { NewIngestCredential } from './api';
import { HowToSend } from './how-to-send';
import { CopyValue } from './shared';

/**
 * The secret, shown once. The parent drops it on close. Only the button closes it: a stray click or Escape would
 * lose a secret that nothing can show again.
 */
export function SecretDialog({
  sourceId,
  credential,
  onClose,
}: {
  sourceId: string;
  credential: NewIngestCredential | null;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  // The warning is read as part of the dialog; there is no separate description.
  return (
    <AppDialog
      open={credential !== null}
      // Only the button closes it.
      onOpenChange={() => {}}
      width="lg"
      title={t('workspace.customSources.secret.title')}
      onEscapeKeyDown={(event) => event.preventDefault()}
      onInteractOutside={(event) => event.preventDefault()}
      footer={
        <Button type="button" onClick={onClose}>
          {t('workspace.customSources.secret.done')}
        </Button>
      }
    >
      {credential ? (
        <Flex direction="column" gap="4" style={{ minWidth: 0 }}>
          <Notice tone="warning">{t('workspace.customSources.secret.once')}</Notice>
          <CopyValue label={t('workspace.customSources.secret.clientId')} value={credential.clientId} />
          <CopyValue label={t('workspace.customSources.secret.clientSecret')} value={credential.clientSecret} secret />
          <HowToSend sourceId={sourceId} clientId={credential.clientId} />
        </Flex>
      ) : null}
    </AppDialog>
  );
}
