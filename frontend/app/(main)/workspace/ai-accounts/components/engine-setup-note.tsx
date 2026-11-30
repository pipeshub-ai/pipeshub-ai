'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Text } from '@radix-ui/themes';
import { Link } from '@/lib/navigation';
import { AI_SETTINGS_PAGE } from '../engine-setup';

/**
 * Engines are not set up yet (ENGINE-SETUP not ready). A member reads one sentence that points at their admin: no
 * commands, no causes. An admin is sent to the checklist in AI settings, where each check carries its fix. The
 * sentence's key is the run ending's (`chatStream.runError`, where QA17-U1 looks for every ending's words), so a run
 * that fails on setup and the pickers say exactly the same.
 */
export function EngineSetupNote({ admin }: { admin: boolean }) {
  const { t } = useTranslation();
  if (!admin) {
    return (
      <Text size="1" color="gray" data-testid="engine-setup-member">
        {t('chatStream.runError.engineNotSetUp')}
      </Text>
    );
  }
  return (
    <Text size="1" color="gray" data-testid="engine-setup-admin">
      {t('aiAccounts.codingEngine.setup.adminNotReady')}{' '}
      <Link href={`${AI_SETTINGS_PAGE}#engine-setup`} style={{ color: 'var(--accent-11)' }}>
        {t('aiAccounts.codingEngine.setup.finishSetup')}
      </Link>
    </Text>
  );
}
