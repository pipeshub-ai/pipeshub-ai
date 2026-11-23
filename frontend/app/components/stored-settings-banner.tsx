'use client';

import React from 'react';
import { Button, Callout, Flex } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { storedSettingsMessageKey, type StoredSettingsErrorKind } from '@/lib/api/stored-settings-error';

/**
 * Says why a settings page has nothing to show or save. Its page also disables save while `kind` is 'unreadable'.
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
  if (!kind) return null;
  return (
    <Callout.Root color={kind === 'unreadable' ? 'red' : 'orange'} role="alert" data-testid="stored-settings-banner">
      <Callout.Icon>
        <MaterialIcon name="lock" size={16} />
      </Callout.Icon>
      <Callout.Text>
        <Flex as="span" direction="column" gap="2" align="start">
          <span>{t(storedSettingsMessageKey(kind))}</span>
          {kind === 'unreadable' && onReplace && (
            <>
              <span>{t(actionHintKey)}</span>
              <Button size="1" color="red" variant="soft" onClick={onReplace} data-testid="stored-settings-replace">
                {t(actionLabelKey)}
              </Button>
            </>
          )}
        </Flex>
      </Callout.Text>
    </Callout.Root>
  );
}
