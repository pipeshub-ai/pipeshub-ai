'use client';

import React from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';

/** The collections list could not be read: says so, with a way to ask again. The page's table error, at sidebar size. */
export function SidebarLoadError({ onRetry }: { onRetry: () => void }) {
  const { t } = useTranslation();
  const action = t('action.tryAgain');
  return (
    <Flex direction="column" align="start" gap="2" px="2" pb="4">
      <Text size="1" color="red" role="alert">
        {t('kb.collectionsLoadFailed', { action })}
      </Text>
      <Button intent="accent" size="sm" icon="refresh" type="button" onClick={onRetry}>
        {action}
      </Button>
    </Flex>
  );
}
