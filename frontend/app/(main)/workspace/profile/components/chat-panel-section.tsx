'use client';

import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Switch, Text } from '@radix-ui/themes';
import {
  loadPanelPreference,
  setOpenByDefault,
  usePanelPreferenceStore,
} from '@/app/(main)/chat/components/answer-panel/panel-preference';
import { SettingsRow } from './settings-row';
import { SettingsSection } from './settings-section';

/** The person's own switch for the chat's context panel: shut by default, or open in every chat. */
export function ChatPanelSection() {
  const { t } = useTranslation();
  const pref = usePanelPreferenceStore((s) => s.pref);
  const [saving, setSaving] = useState(false);
  const [failed, setFailed] = useState(false);
  const label = t('workspace.profile.chatPanel.label');

  useEffect(() => {
    void loadPanelPreference();
  }, []);

  const change = async (next: boolean) => {
    setSaving(true);
    setFailed(false);
    try {
      await setOpenByDefault(next);
    } catch {
      setFailed(true);
    } finally {
      setSaving(false);
    }
  };

  return (
    <Box style={{ marginBottom: 'var(--space-5)' }}>
      <SettingsSection title={t('workspace.profile.chatPanel.title')}>
        <SettingsRow label={label} description={t('workspace.profile.chatPanel.description')}>
          {/* At the row's end, as the page's other switches are. */}
          <Flex justify="end">
            <Switch
              checked={pref?.openByDefault === true}
              disabled={pref === null || saving}
              onCheckedChange={(next) => void change(next)}
              aria-label={label}
              data-testid="chat-panel-default-switch"
              style={{ cursor: 'pointer' }}
            />
          </Flex>
        </SettingsRow>
        {failed && (
          <Text size="1" as="p" role="alert" style={{ color: 'var(--red-11)', marginTop: 'var(--space-2)' }}>
            {t('workspace.profile.chatPanel.failed')}
          </Text>
        )}
      </SettingsSection>
    </Box>
  );
}
