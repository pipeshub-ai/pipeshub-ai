'use client';

import React from 'react';
import { useRouter } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { Text } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';

/**
 * Shown when someone turns web search on before an admin has chosen a search provider.
 * An admin gets a way to the settings page; anyone else is told whom to ask.
 */
export function WebSearchSetupDialog({
  open,
  onOpenChange,
  switchedOff = false,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** An admin set web search up and then switched it off: say so, instead of that it was never set up. */
  switchedOff?: boolean;
}) {
  const { t } = useTranslation();
  const router = useRouter();
  const isAdmin = useUserStore(selectIsAdmin);
  const copy = switchedOff
    ? {
        title: t('chat.webSearchOff.title'),
        body: isAdmin ? t('chat.webSearchOff.adminBody') : t('chat.webSearchOff.memberBody'),
        action: t('chat.webSearchOff.openSettings'),
      }
    : {
        title: t('chat.webSearchSetup.title'),
        body: isAdmin ? t('chat.webSearchSetup.adminBody') : t('chat.webSearchSetup.memberBody'),
        action: t('chat.webSearchSetup.setUp'),
      };

  return (
    <AppDialog
      open={open}
      onOpenChange={onOpenChange}
      width="sm"
      data-testid="web-search-setup-dialog"
      title={copy.title}
      description={copy.body}
      footer={
        <>
          <Button intent="secondary" onClick={() => onOpenChange(false)}>
            {isAdmin ? t('chat.webSearchSetup.notNow') : t('chat.webSearchSetup.gotIt')}
          </Button>
          {isAdmin && (
            <Button
              onClick={() => {
                onOpenChange(false);
                router.push('/workspace/web-search');
              }}
            >
              {copy.action}
            </Button>
          )}
        </>
      }
    >
      {isAdmin || switchedOff ? null : (
        <Text as="p" size="1" style={{ color: 'var(--text-secondary)' }}>
          {t('chat.webSearchSetup.memberHint')}
        </Text>
      )}
    </AppDialog>
  );
}
