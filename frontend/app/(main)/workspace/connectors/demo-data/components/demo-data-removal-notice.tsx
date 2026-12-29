'use client';

import React, { useState } from 'react';
import { Flex } from '@radix-ui/themes';
import { Notice } from '@/app/components/ui/notice';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { useDemoDataActive, useDemoDataStatus, useDemoRemovalNotice } from '../use-demo-data';
import { useDemoSwitch } from '../use-demo-switch';
import { RemoveDemoDataDialog } from './remove-demo-data-dialog';
import { AboutDemoDataLink } from './about-demo-data-dialog';

interface DemoDataRemovalNoticeProps {
  isAdmin: boolean | null;
  /** Applied to the notice only, so no space is left behind while it is hidden. */
  style?: React.CSSProperties;
}

/**
 * Tells an admin that answers still include the Acme Corp demo data once the
 * company's own data has arrived. Offers to turn it off for everyone (undoable)
 * or remove it permanently. Nothing is removed without asking; "Keep for now"
 * hides the notice for a week in this browser.
 */
export function DemoDataRemovalNotice({ isAdmin, style }: DemoDataRemovalNoticeProps) {
  const { t } = useTranslation();
  useDemoDataActive();
  const { show: showRemoval, demoConnectors, snooze } = useDemoRemovalNotice(isAdmin);
  const offForEveryone = useDemoDataStatus()?.offForEveryone === true;
  const { setEnabledForEveryone, busy } = useDemoSwitch();
  const [dialogOpen, setDialogOpen] = useState(false);
  // Already off for everyone: nothing is mixing into answers any more.
  const show = showRemoval && !offForEveryone;

  if (!show && !dialogOpen) return null;

  const connectorIds = demoConnectors.map((c) => c._key).filter((id): id is string => !!id);

  return (
    <>
      {show && (
        <Notice
          tone="warning"
          icon="info"
          title={t('demoData.removalNotice.title')}
          style={{ width: '100%', ...style }}
          action={
            <Flex gap="2" wrap="wrap">
              <Button intent="secondary" size="sm" disabled={busy} onClick={() => void setEnabledForEveryone(false)}>
                {t('demoData.removalNotice.turnOff')}
              </Button>
              <Button intent="dangerQuiet" size="sm" onClick={() => setDialogOpen(true)}>
                {t('demoData.removalNotice.remove')}
              </Button>
              <Button intent="quiet" size="sm" onClick={snooze}>
                {t('demoData.removalNotice.keep')}
              </Button>
            </Flex>
          }
        >
          {t('demoData.removalNotice.description')}{' '}
          <AboutDemoDataLink isAdmin={isAdmin} size="2" />
        </Notice>
      )}
      <RemoveDemoDataDialog open={dialogOpen} onOpenChange={setDialogOpen} connectorIds={connectorIds} />
    </>
  );
}
