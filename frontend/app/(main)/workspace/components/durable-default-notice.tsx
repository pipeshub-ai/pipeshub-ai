'use client';

import React, { useEffect, useState } from 'react';
import { Box, Flex, Text } from '@radix-ui/themes';
import { Fold } from '@/app/components/ui/fold';
import { Notice } from '@/app/components/ui/notice';
import { PAGE_INSET } from '@/app/components/ui/responsive';
import { IconButton } from '@/app/components/ui/icon-button';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { BetaBadge } from '@/app/components/ui/beta-badge';
import { Link } from '@/lib/navigation';
import { LabsApi } from '../labs/api';

/** Fired after the notice changed the settings, so an open Labs page reloads them. */
export const LABS_SETTINGS_CHANGED = 'pipeshub:labs-settings-changed';

/** Kept in this browser too, so a dismissed notice stays closed after a reload even if the server answers pending. */
export const DURABLE_NOTICE_DISMISSED_KEY = 'pipeshub:durable-notice-dismissed';

function dismissedHere(): boolean {
  try {
    return window.localStorage.getItem(DURABLE_NOTICE_DISMISSED_KEY) === '1';
  } catch {
    return false;
  }
}

/**
 * Tells org admins that the agent harness can be turned on (BETA): the operator runs it, but it is in beta and off by
 * default, so the org uses the classic chat until an admin turns on "Agent harness" in Labs. Shown while the org has
 * it off and no admin has answered; turning the flag on or off in Labs, or dismissing this, answers it for good (the
 * server records the answer). Members never see it: for them the product is the classic one.
 */
export function DurableDefaultNotice() {
  const { t } = useTranslation();
  const isAdmin = useUserStore(selectIsAdmin);
  const ready = useUserStore(selectIsProfileInitialized);
  const orgOff = useFeatureFlagsStore((s) => s.agentHarness?.reason === 'org_disabled');
  const [unanswered, setUnanswered] = useState(false);
  const [sending, setSending] = useState(false);
  const [failed, setFailed] = useState(false);
  const [open, setOpen] = useState(false);

  useEffect(() => {
    if (!ready || isAdmin !== true || !orgOff || dismissedHere()) return;
    let live = true;
    LabsApi.getSettings()
      .then((settings) => {
        const notice = settings?.notices?.durableAgentDefault;
        if (live) setUnanswered(notice === undefined || notice === 'pending');
      })
      .catch(() => undefined);
    return () => {
      live = false;
    };
  }, [ready, isAdmin, orgOff]);

  if (!orgOff || !unanswered) return null;

  const dismiss = async () => {
    setSending(true);
    setFailed(false);
    try {
      await LabsApi.saveSettings({ notices: { durableAgentDefault: 'dismissed' } });
      try {
        window.localStorage.setItem(DURABLE_NOTICE_DISMISSED_KEY, '1');
      } catch {
        /* private mode: the server still holds the answer */
      }
      setUnanswered(false);
      window.dispatchEvent(new Event(LABS_SETTINGS_CHANGED));
    } catch {
      setFailed(true);
    } finally {
      setSending(false);
    }
  };

  return (
    <Box style={{ padding: `var(--space-4) ${PAGE_INSET} 0` }}>
      <Notice
        tone="accent"
        icon="science"
        role="region"
        aria-labelledby="durable-default-notice-title"
        data-testid="durable-default-notice"
      >
        {/* The buttons are taller than the line of text; the margin keeps the text on the icon's line. */}
        <Flex align="center" justify="between" wrap="wrap" gap="2" style={{ marginBlock: -4 }}>
          <Flex align="center" gap="2" wrap="wrap">
            <Text id="durable-default-notice-title" size="2" weight="medium">
              {t('workspace.labs.durableNotice.title')}
            </Text>
            <BetaBadge />
          </Flex>
          <Flex align="center" gap="2">
            <Button
              intent="quiet"
              size="sm"
              iconEnd={open ? 'expand_less' : 'expand_more'}
              aria-expanded={open}
              aria-controls="durable-default-notice-details"
              onClick={() => setOpen(!open)}
            >
              {t(open ? 'workspace.connectors.progress.records.hideDetails' : 'workspace.connectors.progress.records.showDetails')}
            </Button>
            <Button asChild intent="secondary" size="sm">
              <Link href="/workspace/labs/">{t('workspace.labs.durableNotice.openLabs')}</Link>
            </Button>
            <IconButton
              icon="close"
              disabled={sending}
              onClick={() => void dismiss()}
              aria-label={t('workspace.labs.durableNotice.dismiss')}
            />
          </Flex>
        </Flex>
        <Fold id="durable-default-notice-details" open={open} keepMounted>
          <Flex direction="column" gap="2" pt="3" style={{ maxWidth: '80ch' }}>
            <Text as="p" size="2">{t('workspace.labs.durableNotice.body')}</Text>
            {/* What people will notice besides surviving restarts (UX3, R1 F18). */}
            <ul style={{ margin: 0, paddingInlineStart: 'var(--space-4)' }}>
              <li><Text size="2">{t('workspace.labs.durableNotice.changes.asks')}</Text></li>
              <li><Text size="2">{t('workspace.labs.durableNotice.changes.steering')}</Text></li>
              <li><Text size="2">{t('workspace.labs.durableNotice.changes.screens')}</Text></li>
              <li><Text size="2">{t('workspace.labs.durableNotice.changes.legacy')}</Text></li>
            </ul>
          </Flex>
        </Fold>
        {failed ? (
          <Text as="p" size="2" color="red" role="alert" mt="2">
            {t('workspace.labs.durableNotice.failed')}
          </Text>
        ) : null}
      </Notice>
    </Box>
  );
}
