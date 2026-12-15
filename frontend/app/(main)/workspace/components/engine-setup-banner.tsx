'use client';

import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, IconButton, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Link } from '@/lib/navigation';
import { selectAgentHarnessOn, useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { selectIsAdmin, selectIsProfileInitialized, useUserStore } from '@/lib/store/user-store';
import { getOrgIdFromToken } from '@/lib/utils/jwt';
import { ModelAccountsApi } from '../ai-accounts/api';
import {
  AI_SETTINGS_PAGE,
  ENGINE_SETUP_READ,
  bannerDismissed,
  failingChecks,
  readDismissed,
  writeDismissed,
} from '../ai-accounts/engine-setup';
import type { CodingEngineView, SetupCheckId } from '../ai-accounts/types';

const lineStyle = (hue: 'amber' | 'accent'): React.CSSProperties => ({
  backgroundColor: hue === 'amber' ? 'var(--amber-a2)' : 'var(--accent-a2)',
  border: `1px solid ${hue === 'amber' ? 'var(--amber-a5)' : 'var(--accent-a5)'}`,
  borderRadius: 'var(--radius-2)',
  padding: 'var(--space-2) var(--space-3)',
  minHeight: 44,
});

/**
 * For org admins while the harness is on (ADR-OPS-08): one line when no coding engine is ready, linking to the setup
 * checklist in AI settings. Dismissed, it stays away until a check fails that was not failing then (kept per org in
 * this browser). While the install runs engines below gVisor (the dev/test override), a weaker-isolation line stays.
 */
export function EngineSetupBanner() {
  const { t } = useTranslation();
  const isAdmin = useUserStore(selectIsAdmin);
  const profileReady = useUserStore(selectIsProfileInitialized);
  const harnessOn = useFeatureFlagsStore(selectAgentHarnessOn);
  const [view, setView] = useState<CodingEngineView | null>(null);
  const [dismissed, setDismissed] = useState<SetupCheckId[] | null>(null);
  const orgId = getOrgIdFromToken() ?? 'org';
  const shown = profileReady && isAdmin === true && harnessOn;

  useEffect(() => {
    if (!shown) return;
    let live = true;
    // A view AI settings announced is newer than this read, which may still be in flight: it is not overwritten.
    let superseded = false;
    setDismissed(readDismissed(orgId));
    ModelAccountsApi.codingEngine()
      .then((read) => {
        if (live && !superseded) setView(read);
      })
      // Unknown: no banner; AI settings says why when it is opened.
      .catch(() => undefined);
    const follow = (event: Event) => {
      const read = (event as CustomEvent<CodingEngineView>).detail;
      if (!read) return;
      superseded = true;
      setView(read);
    };
    window.addEventListener(ENGINE_SETUP_READ, follow);
    return () => {
      live = false;
      window.removeEventListener(ENGINE_SETUP_READ, follow);
    };
  }, [shown, orgId]);

  if (!shown || view === null) return null;
  const setup = view.setup;
  const failing = setup ? failingChecks(setup) : [];
  const notReady = setup !== null && !setup.ready && !bannerDismissed(failing, dismissed);
  if (!notReady && !view.withoutGvisor) return null;

  const dismiss = () => {
    writeDismissed(orgId, failing);
    setDismissed(failing);
  };

  return (
    <Box style={{ padding: 'var(--space-4) var(--space-6) 0' }}>
      <Flex direction="column" gap="2">
        {notReady && (
          <Flex align="center" justify="between" gap="3" role="status" data-testid="engine-setup-banner" style={lineStyle('accent')}>
            <Flex align="center" gap="2" wrap="wrap" style={{ minWidth: 0 }}>
              <MaterialIcon name="build" size={16} color="var(--accent-11)" />
              <Text size="2">{t('aiAccounts.codingEngine.banner.notReady')}</Text>
              <Link href={`${AI_SETTINGS_PAGE}#engine-setup`} style={{ color: 'var(--accent-11)', fontSize: 'var(--font-size-2)' }}>
                {t('aiAccounts.codingEngine.banner.openChecklist')}
              </Link>
            </Flex>
            <IconButton
              variant="ghost"
              size="1"
              color="gray"
              onClick={dismiss}
              aria-label={t('aiAccounts.codingEngine.banner.dismiss')}
            >
              <MaterialIcon name="close" size={16} />
            </IconButton>
          </Flex>
        )}
        {view.withoutGvisor && (
          <Flex align="center" gap="2" role="status" data-testid="engine-weaker-isolation" style={lineStyle('amber')}>
            <MaterialIcon name="warning" size={16} color="var(--amber-11)" />
            <Text size="2">{t('aiAccounts.codingEngine.isolation.weaker')}</Text>
          </Flex>
        )}
      </Flex>
    </Box>
  );
}
