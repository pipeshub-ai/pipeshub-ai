'use client';

import React, { useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import { useRouter } from 'next/navigation';
import { Box, Heading, Text } from '@radix-ui/themes';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import { SettingsPageContainer } from '@/app/(main)/workspace/components/settings-page-container';
import { StepStorage } from '@/app/(main)/onboarding/components/step-storage';

/** Settings → Storage: where uploaded files are kept. The same form the setup flow opens. */
export default function StoragePage() {
  const { t } = useTranslation();
  const router = useRouter();
  const isAdmin = useUserStore(selectIsAdmin);
  const isProfileInitialized = useUserStore(selectIsProfileInitialized);

  useEffect(() => {
    if (isProfileInitialized && isAdmin === false) router.replace('/workspace/general');
  }, [isProfileInitialized, isAdmin, router]);

  if (!isProfileInitialized || isAdmin !== true) return null;

  return (
    <Box style={{ height: '100%', overflowY: 'auto' }}>
      <SettingsPageContainer>
        <Box style={{ marginBottom: 'var(--space-6)' }}>
          <Heading size="5" weight="medium" style={{ color: 'var(--slate-12)' }}>
            {t('storageSettings.title')}
          </Heading>
          <Text size="2" style={{ color: 'var(--slate-11)', marginTop: 'var(--space-1)', display: 'block' }}>
            {t('storageSettings.subtitle')}
          </Text>
        </Box>
        {/* The form says when it saved (toast); the page stays where it is. */}
        <StepStorage inSettings onSuccess={() => undefined} />
      </SettingsPageContainer>
    </Box>
  );
}
