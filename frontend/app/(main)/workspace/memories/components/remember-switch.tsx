'use client';

import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Switch, Text } from '@radix-ui/themes';
import { SettingsRow } from '../../components/settings-row';
import { SettingsSection } from '../../components/settings-section';
import { failureText } from '../../ai-accounts/failure-text';
import { useMemoriesStore } from '../store';

/**
 * The person's own memory switch, at the top of their Memories page: on by
 * default; off, their chats neither use nor keep memories. Theirs alone,
 * whatever anyone else chose.
 */
export function RememberSwitch() {
  const { t } = useTranslation();
  const { remember, setRemember } = useMemoriesStore();
  const [saving, setSaving] = useState(false);
  // The server's reason for a refused change, else the switch's own copy.
  const [failed, setFailed] = useState<string | null>(null);

  const change = async (next: boolean) => {
    setSaving(true);
    setFailed(null);
    try {
      await setRemember(next);
    } catch (caught) {
      setFailed(failureText(t, caught, t('memories.remember.failed')));
    } finally {
      setSaving(false);
    }
  };

  return (
    <SettingsSection title={t('memories.remember.sectionTitle')}>
      <SettingsRow label={t('memories.remember.title')} description={t('memories.remember.description')}>
        <Flex justify="end">
          {remember.status === 'error' ? (
            // A setting that cannot be read is shown as unknown, never as a switch that looks off.
            <Text size="1" color="gray">
              {t('memories.remember.unknownState')}
            </Text>
          ) : (
            <Switch
              checked={remember.status === 'ready' ? remember.data : false}
              disabled={remember.status !== 'ready' || saving}
              onCheckedChange={(next) => void change(next)}
              aria-label={t('memories.remember.title')}
              style={{ cursor: 'pointer' }}
              size="1"
            />
          )}
        </Flex>
      </SettingsRow>
      {remember.status === 'error' && (
        <Text size="1" as="p" role="alert" style={{ color: 'var(--red-11)', marginTop: 'var(--space-2)' }}>
          {failureText(t, remember.error, t('memories.remember.unavailable'))}
        </Text>
      )}
      {failed !== null && (
        <Text size="1" as="p" role="alert" style={{ color: 'var(--red-11)', marginTop: 'var(--space-2)' }}>
          {failed}
        </Text>
      )}
    </SettingsSection>
  );
}
