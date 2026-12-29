'use client';

import { Flex, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useJobAskFloat } from './job-asks';

/**
 * Where a job's ask was asked, while the card over the message box holds it (design Activity row: "Answer it in the
 * card over the chat"): one quiet line, so the transcript says something waits here without a second set of
 * buttons. "Show it" turns the floating card to this ask and focuses it. The stamp replaces it once answered.
 */
export function FloatedAskPointer({ askKey }: { askKey: string }) {
  const { t } = useTranslation();
  return (
    <Flex align="center" gap="2" wrap="wrap" data-testid="job-ask-pointer" data-ask-key={askKey} style={{ marginTop: 'var(--space-1)' }}>
      <MaterialIcon name="pan_tool" size={14} color="var(--amber-11)" />
      <Text size="1" style={{ color: 'var(--text-secondary)' }}>
        {t('jobAsk.pointer')}
      </Text>
      <Button
        intent="quiet"
        size="sm"
        onClick={() => useJobAskFloat.getState().show(askKey)}
      >
        {t('jobAsk.showIt')}
      </Button>
    </Flex>
  );
}
