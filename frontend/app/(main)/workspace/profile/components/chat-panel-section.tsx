'use client';

import React, { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Button, Flex, Switch, Text } from '@radix-ui/themes';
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
  const saving = useRef(false);
  const [failed, setFailed] = useState(false);
  // The setting could not be read: the switch can't show it, so it stays off-limits and says why, with a way to retry.
  const [readFailed, setReadFailed] = useState(false);
  const label = t('workspace.profile.chatPanel.label');

  const read = useCallback(async () => {
    setReadFailed(false);
    await loadPanelPreference();
    if (usePanelPreferenceStore.getState().pref === null) setReadFailed(true);
  }, []);

  useEffect(() => {
    void read();
  }, [read]);

  // One save at a time. The switch is not disabled meanwhile: a disabled switch drops a keyboard user's focus.
  const change = async (next: boolean) => {
    if (saving.current) return;
    saving.current = true;
    setFailed(false);
    try {
      await setOpenByDefault(next);
    } catch {
      setFailed(true);
    } finally {
      saving.current = false;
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
              disabled={pref === null}
              onCheckedChange={(next) => void change(next)}
              aria-label={label}
              data-testid="chat-panel-default-switch"
              style={{ cursor: 'pointer' }}
            />
          </Flex>
        </SettingsRow>
        {readFailed && pref === null && (
          <Flex align="center" gap="2" wrap="wrap" style={{ marginTop: 'var(--space-2)' }}>
            <Text size="1" as="p" role="alert" style={{ color: 'var(--red-11)' }}>
              {t('workspace.profile.chatPanel.loadFailed')}
            </Text>
            <Button size="1" variant="soft" color="gray" onClick={() => void read()}>
              {t('action.tryAgain')}
            </Button>
          </Flex>
        )}
        {failed && (
          <Text size="1" as="p" role="alert" style={{ color: 'var(--red-11)', marginTop: 'var(--space-2)' }}>
            {t('workspace.profile.chatPanel.failed')}
          </Text>
        )}
      </SettingsSection>
    </Box>
  );
}
