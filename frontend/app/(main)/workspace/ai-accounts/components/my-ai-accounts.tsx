'use client';

import React, { useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Text } from '@radix-ui/themes';
import { BetaBadge } from '@/app/components/ui/beta-badge';
import { MyAiAccountsNotice, MyAiAccountsSections } from '@/config';
import { selectEngineRunsEnabled, useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { SettingsSection } from '../../components/settings-section';
import { SettingsPageContainer } from '../../components/settings-page-container';
import { SettingsPageHeader } from '../../components/settings-page-header';
import { offeringKey } from '../access-copy';
import { useMyAccountsStore } from '../store';
import { AccessRulesTable } from './access-rules-table';
import { LoadState } from './load-state';
import { EngineSignInSection } from './engine-signin-section';
import { MyCodingEngine } from './my-coding-engine';

/** "My AI accounts": the person's own Claude sign-in, their coding engine, and what the org lets them use. */
export function MyAiAccounts() {
  const { t } = useTranslation();
  const engineRuns = useFeatureFlagsStore(selectEngineRunsEnabled);
  const { access, loadAccess } = useMyAccountsStore();

  useEffect(() => {
    void loadAccess();
  }, [loadAccess]);

  return (
    <Box style={{ height: '100%', overflowY: 'auto' }}>
      <SettingsPageContainer>
        <SettingsPageHeader title={t('aiAccounts.my.title')} badge={<BetaBadge />} subtitle={t('aiAccounts.my.subtitle')} />
        <Flex direction="column" gap="5">
          <MyAiAccountsNotice />
          {engineRuns && <EngineSignInSection />}

          <MyAiAccountsSections />

          <MyCodingEngine />

          <SettingsSection title={t('aiAccounts.my.accessTitle')} description={t('aiAccounts.my.accessDescription')}>
            <LoadState load={access} onRetry={() => void loadAccess()}>
              {(view) => (
                <Flex direction="column" gap="3">
                  <Text size="2" style={{ color: 'var(--text-secondary)' }}>
                    {t('aiAccounts.common.offering', { offering: t(offeringKey(view.offering)) })}
                    {view.version ? ` · ${t('aiAccounts.common.rulesVersion', { version: view.version })}` : ''}
                  </Text>
                  <AccessRulesTable rules={view.rules} label={t('aiAccounts.my.accessTitle')} />
                </Flex>
              )}
            </LoadState>
          </SettingsSection>
        </Flex>
      </SettingsPageContainer>
    </Box>
  );
}
