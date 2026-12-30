'use client';

import React from 'react';
import { Button, Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

/** The collections list could not be read: says so, with a way to ask again. The page's table error, at sidebar size. */
export function SidebarLoadError({ onRetry }: { onRetry: () => void }) {
  const { t } = useTranslation();
  const action = t('action.tryAgain');
  return (
    <Flex direction="column" align="start" gap="2" px="2" pb="4">
      <Text size="1" color="red" role="alert">
        {t('kb.collectionsLoadFailed', { action })}
      </Text>
      <Button type="button" size="1" variant="soft" className="touch-hit" onClick={onRetry}>
        <MaterialIcon name="refresh" size={14} />
        {action}
      </Button>
    </Flex>
  );
}
