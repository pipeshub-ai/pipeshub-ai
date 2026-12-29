'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Button, Callout, Dialog, Flex } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { DialogHeading } from '@/app/components/ui/dialog-heading';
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
  return (
    <Dialog.Root open={credential !== null}>
      <Dialog.Content
        style={{ maxWidth: '40rem', minWidth: 0 }}
        // The warning below is read as part of the dialog; there is no separate description.
        aria-describedby={undefined}
        onEscapeKeyDown={(event) => event.preventDefault()}
        onInteractOutside={(event) => event.preventDefault()}
      >
        {credential ? (
          <Flex direction="column" gap="4" style={{ minWidth: 0 }}>
            <DialogHeading title={t('workspace.customSources.secret.title')} />
            <Callout.Root color="amber" size="1">
              <Callout.Icon>
                <MaterialIcon name="warning" size={16} />
              </Callout.Icon>
              <Callout.Text>{t('workspace.customSources.secret.once')}</Callout.Text>
            </Callout.Root>
            <CopyValue label={t('workspace.customSources.secret.clientId')} value={credential.clientId} />
            <CopyValue label={t('workspace.customSources.secret.clientSecret')} value={credential.clientSecret} secret />
            <HowToSend sourceId={sourceId} clientId={credential.clientId} />
            <Flex justify="end">
              <Button type="button" onClick={onClose}>
                {t('workspace.customSources.secret.done')}
              </Button>
            </Flex>
          </Flex>
        ) : null}
      </Dialog.Content>
    </Dialog.Root>
  );
}
