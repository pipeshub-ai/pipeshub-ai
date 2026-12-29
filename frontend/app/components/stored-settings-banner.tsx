'use client';

import React, { useEffect, useRef } from 'react';
import { Box, Flex } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { FootNote } from '@/app/components/ui/foot-note';
import { selectIsAdmin, useUserStore } from '@/lib/store/user-store';
import {
  registerStoredSettingsSurface,
  storedSettingsMessageKey,
  type StoredSettingsErrorKind,
} from '@/lib/api/stored-settings-error';

/** For a screen that shows every stored-settings error in place but reads through SWR, too late to claim each error. */
export function useStoredSettingsShownInline(enabled = true): void {
  useEffect(() => (enabled ? registerStoredSettingsSurface() : undefined), [enabled]);
}

/**
 * Says why a settings page has nothing to show or save, as a danger note (a conflict is a caution). Its page also
 * disables save while `kind` is 'unreadable'. The page claims the error (claimStoredSettingsError), so no toast repeats it.
 * `onReplace` (given only by a page that supports it, for admins) offers the one supported recovery from a lost
 * SECRET_KEY: open the page's full form, every secret field empty, and save it as an explicit replacement. A page whose
 * records cannot be replaced (an id the server generates) passes `actionLabelKey`/`actionHintKey` for its delete.
 */
export function StoredSettingsBanner({
  kind,
  onReplace,
  actionLabelKey = 'storedSettings.replace',
  actionHintKey = 'storedSettings.replaceHint',
}: {
  kind: StoredSettingsErrorKind | null;
  onReplace?: () => void;
  actionLabelKey?: string;
  actionHintKey?: string;
}) {
  const { t } = useTranslation();
  const isAdmin = useUserStore(selectIsAdmin);
  if (!kind) return null;
  // Only an admin can change SECRET_KEY, so a member is told who can fix it.
  const messageKey =
    kind === 'unreadable' && isAdmin !== true ? 'storedSettings.unreadableMember' : storedSettingsMessageKey(kind);
  const replace = kind === 'unreadable' && onReplace;
  return (
    <Box role="alert" data-testid="stored-settings-banner" style={{ width: '100%' }}>
      <FootNote
        tone={kind === 'unreadable' ? 'danger' : 'caution'}
        action={
          replace ? (
            <Button intent="dangerQuiet" size="sm" onClick={onReplace} data-testid="stored-settings-replace">
              {t(actionLabelKey)}
            </Button>
          ) : undefined
        }
      >
        <Flex as="span" direction="column" gap="1">
          <span>{t(messageKey)}</span>
          {replace && <span>{t(actionHintKey)}</span>}
        </Flex>
      </FootNote>
    </Box>
  );
}

/**
 * The one notice for a form that is replacing unreadable stored settings. It takes focus when it appears, because it
 * replaces the button that opened it. A form that holds no secrets passes its own `messageKey`.
 */
export function StoredSettingsReplacingNote({ messageKey = 'storedSettings.replacing' }: { messageKey?: string }) {
  const { t } = useTranslation();
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    ref.current?.focus({ preventScroll: true });
  }, []);
  return (
    <Box
      ref={ref}
      tabIndex={-1}
      role="status"
      data-testid="stored-settings-replacing"
      style={{ width: '100%', outline: 'none' }}
    >
      <FootNote tone="caution" icon="lock_reset">
        {t(messageKey)}
      </FootNote>
    </Box>
  );
}
