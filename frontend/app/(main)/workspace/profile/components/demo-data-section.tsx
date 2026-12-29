'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Separator } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { useDemoDataStatus } from '@/app/(main)/workspace/connectors/demo-data/use-demo-data';
import { useDemoSwitch } from '@/app/(main)/workspace/connectors/demo-data/use-demo-switch';
import { AboutDemoDataLink } from '@/app/(main)/workspace/connectors/demo-data/components';
import { SwitchRow } from './settings-row';
import { SettingsSection } from './settings-section';

export interface DemoDataSectionProps {
  isAdmin: boolean;
}

/** Each person's switch for the Acme Corp demo data, and an admin's for everyone; shown only while the demo exists. */
export function DemoDataSection({ isAdmin }: DemoDataSectionProps) {
  const { t } = useTranslation();
  const status = useDemoDataStatus();
  const { setInclude, setEnabledForEveryone, busy } = useDemoSwitch();

  if (!status?.hasDemo) return null;

  let personalHint: React.ReactNode = t('workspace.profile.demoData.followingDefault');
  if (status.offForEveryone) {
    personalHint = t('workspace.profile.demoData.offForEveryone');
  } else if (status.chosen !== null) {
    personalHint = (
      <>
        {t('workspace.profile.demoData.yourChoice')}{' '}
        <Button intent="link" size="sm" type="button" disabled={busy} onClick={() => void setInclude(null)}>
          {t('workspace.profile.demoData.useDefault')}
        </Button>
      </>
    );
  }

  return (
    <Box style={{ marginBottom: 'var(--space-5)' }}>
      <SettingsSection title={t('workspace.profile.demoData.title')} description={t('workspace.profile.demoData.description')}>
        <SwitchRow
          label={t('workspace.profile.demoData.label')}
          description={personalHint}
          checked={status.include}
          disabled={busy || status.offForEveryone}
          onChange={(checked) => void setInclude(checked)}
        />
        {isAdmin && (
          <>
            <Separator size="4" />
            <SwitchRow
              label={t('workspace.profile.demoData.everyoneLabel')}
              description={t('workspace.profile.demoData.everyoneDescription')}
              checked={!status.offForEveryone}
              disabled={busy}
              onChange={(checked) => void setEnabledForEveryone(checked)}
            />
          </>
        )}
        <Separator size="4" />
        <AboutDemoDataLink isAdmin={isAdmin} size="2" />
      </SettingsSection>
    </Box>
  );
}
