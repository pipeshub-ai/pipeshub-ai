'use client';

import { useTranslation } from 'react-i18next';
import { Box } from '@radix-ui/themes';
import { EnterpriseFeatureNotice } from '@/config';
import { useEnterprisePrompt } from '@/lib/hooks/use-enterprise-prompt';

/** More sections on the Labs page, after the feature flags. Editions plug in via config.ts. */
export function LabsExtras() {
  const { t } = useTranslation();
  // The notice shows only to admins; without it there is nothing to space.
  if (!useEnterprisePrompt()) return null;
  return (
    <Box style={{ marginBottom: 'var(--space-5)' }}>
      <EnterpriseFeatureNotice availableIn="enterprise"
        title={t('workspace.labs.semanticCacheNotice.title')}
        description={t('workspace.labs.semanticCacheNotice.description')}
      />
    </Box>
  );
}
