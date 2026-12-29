'use client';

import { useTranslation } from 'react-i18next';
import { Button } from '@/app/components/ui/button';
import { Notice } from '@/app/components/ui/notice';

/** A sidebar's chats did not load: says so, in place of the rows, with a way to try again. */
export function ListFailed({ onRetry }: { onRetry: () => void }) {
  const { t } = useTranslation();
  return (
    <Notice
      tone="danger"
      role="alert"
      style={{ margin: 'var(--space-2) var(--space-3)' }}
      action={
        <Button intent="secondary" size="sm" type="button" onClick={onRetry}>
          {t('common.retry')}
        </Button>
      }
    >
      {t('chat.failedToLoad')}
    </Notice>
  );
}
