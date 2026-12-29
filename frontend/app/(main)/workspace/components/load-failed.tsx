'use client';

import React from 'react';
import { Box } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { EmptyState } from '@/app/components/ui/empty-state';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

/** In place of a settings page's content that could not be read: never the empty state, which would say there is none. */
export function LoadFailed({ title, message, onRetry }: {
  title?: string;
  /** The server's own reason, in place of the general advice. */
  message?: string | null;
  onRetry: () => void;
}) {
  const { t } = useTranslation();
  return (
    <Box role="alert" style={{ width: '100%', flex: 1, display: 'flex' }}>
      <EmptyState
        icon={<MaterialIcon name="error_outline" size={32} color="var(--red-11)" />}
        title={title ?? t('common.loadFailed')}
        description={message || t('errorToast.somethingWentWrongDescription')}
        action={
          <Button intent="secondary" onClick={onRetry}>
            {t('action.tryAgain')}
          </Button>
        }
      />
    </Box>
  );
}
