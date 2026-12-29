'use client';

import { Flex, Text } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

/** Where a person keeps a key for their actions: the personal actions page, with its credential dialog. */
export const PERSONAL_CREDENTIALS_PATH = '/workspace/actions/personal';

interface PastedSecretDialogProps {
  open: boolean;
  /** Sends the message with each secret replaced by the mask: what the server would keep anyway. */
  onSendWithout: () => void;
  /** Takes the secret out of the draft and opens the personal actions page to store it as a credential. */
  onSaveAsCredential: () => void;
  onKeepEditing: () => void;
}

/**
 * SEC-CR-07: the composer found what looks like a password, key or token. A
 * secret sent in chat would be kept in the conversation and seen by the model,
 * so the server removes it whatever happens here; this says so before send and
 * offers the credential store, which the agent's tools use without the model
 * ever seeing the value.
 */
export function PastedSecretDialog({ open, onSendWithout, onSaveAsCredential, onKeepEditing }: PastedSecretDialogProps) {
  const { t } = useTranslation();
  return (
    <AppDialog
      open={open}
      onOpenChange={(next) => !next && onKeepEditing()}
      title={
        <Flex align="center" gap="2">
          <MaterialIcon name="key" size={20} color="var(--amber-11)" />
          {t('chat.pastedSecret.title')}
        </Flex>
      }
      description={t('chat.pastedSecret.description')}
      footer={
        <>
          <Button intent="secondary" onClick={onKeepEditing}>
            {t('chat.pastedSecret.keepEditing')}
          </Button>
          <Button intent="secondary" onClick={onSaveAsCredential}>
            {t('chat.pastedSecret.saveAsCredential')}
          </Button>
          <Button onClick={onSendWithout}>{t('chat.pastedSecret.sendWithout')}</Button>
        </>
      }
    >
      <Text as="p" size="2" style={{ color: 'var(--text-secondary)' }}>
        {t('chat.pastedSecret.credentialHint')}
      </Text>
    </AppDialog>
  );
}
