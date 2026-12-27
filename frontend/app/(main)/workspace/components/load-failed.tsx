'use client';

import React from 'react';
import { Box, Button } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { EmptyState } from '@/app/components/ui/empty-state';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

/** In place of a settings page's content that could not be read: never the empty state, which would say there is none. */
export function LoadFailed({ title, onRetry }: { title?: string; onRetry: () => void }) {
  const { t } = useTranslation();
  return (
    <Box role="alert" style={{ width: '100%' }}>
      <EmptyState
        icon={<MaterialIcon name="error_outline" size={32} color="var(--red-11)" />}
        title={title ?? t('common.loadFailed')}
        description={t('errorToast.somethingWentWrongDescription')}
        action={
          <Button size="2" variant="soft" color="gray" onClick={onRetry}>
            {t('action.tryAgain')}
          </Button>
        }
      />
    </Box>
  );
}
