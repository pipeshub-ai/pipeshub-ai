'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { EnterpriseFeatureNotice } from '@/config';
import { useEnterprisePrompt } from '@/lib/hooks/use-enterprise-prompt';

/**
 * More sections on the Labs page, after the feature flags. Editions plug in via config.ts.
 * This build adds notices only: none has a setting here, and nothing they say is turned on.
 */
export function LabsExtras() {
  const { t } = useTranslation();
  // The capability notice shows only to admins.
  const prompt = useEnterprisePrompt();
  return (
    <>
      {prompt && (
        <Box style={{ marginBottom: 'var(--space-5)' }}>
          <EnterpriseFeatureNotice availableIn="enterprise"
            title={t('workspace.labs.semanticCacheNotice.title')}
            description={t('workspace.labs.semanticCacheNotice.description')}
          />
        </Box>
      )}
      <Flex align="center" gap="2" data-testid="labs-document-choice-notice" style={{ marginBottom: 'var(--space-5)' }}>
        <MaterialIcon name="info" size={14} color="var(--slate-11)" />
        <Text size="1" style={{ color: 'var(--slate-11)' }}>
          {t('workspace.labs.documentChoiceNotice')}
        </Text>
      </Flex>
    </>
  );
}
