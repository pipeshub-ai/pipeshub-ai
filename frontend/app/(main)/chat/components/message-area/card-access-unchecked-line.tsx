'use client';

import React from 'react';
import { Button, Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useChatStore } from '../../store';

/**
 * Shown when the last read hid question-card choices because access to their documents could not be checked (the
 * server's `recordAccessUnchecked`). One fixed line, whatever was hidden: it says nothing of which choices or how many.
 * Trying again reads the chat again, which asks the access check again.
 */
export function CardAccessUncheckedLine({ slotId }: { slotId: string }) {
  const { t } = useTranslation();
  const retry = () => {
    useChatStore.getState().updateSlot(slotId, { isInitialized: false });
  };
  return (
    <Flex
      align="center"
      gap="2"
      wrap="wrap"
      role="status"
      data-testid="card-access-unchecked"
      style={{ color: 'var(--slate-11)', minWidth: 0 }}
    >
      <MaterialIcon name="info" size={14} color="var(--slate-11)" />
      <Text size="2">{t('chat.cardChoicesUnchecked')}</Text>
      <Button size="1" variant="ghost" onClick={retry}>
        {t('action.tryAgain')}
      </Button>
    </Flex>
  );
}
