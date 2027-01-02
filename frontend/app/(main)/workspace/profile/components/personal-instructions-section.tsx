'use client';

import React, { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Button, Flex, Text, TextArea } from '@radix-ui/themes';
import { useUserStore } from '@/lib/store/user-store';
import { ProfileApi } from '../api';
import { SettingsSection } from './settings-section';

export const PERSONAL_INSTRUCTIONS_MAX = 1000;

/** The person's own instructions for the assistant: saved on their account, read by the chat prompt. */
export function PersonalInstructionsSection({ userId }: { userId: string | null }) {
  const { t } = useTranslation();
  // The profile read the app made when it opened (every page needs it): used as it is, so this page asks again only when
  // that read did not give the text.
  // A string, or null for "the account has none"; undefined while the read did not give it.
  const known = useUserStore((s) => (s.profile?.userId === userId ? s.profile?.personalInstructions : undefined));
  const [saved, setSaved] = useState<string | null>(known === undefined ? null : (known ?? ''));
  const [text, setText] = useState(known === undefined ? '' : (known ?? ''));
  const [saving, setSaving] = useState(false);
  const [status, setStatus] = useState<'idle' | 'saved' | 'failed' | 'loadFailed'>('idle');

  // Only the latest read counts: an earlier one answering late must not replace what the person has typed since.
  const reads = useRef(0);
  const read = useCallback(async () => {
    if (!userId) return;
    const mine = ++reads.current;
    setStatus('idle');
    try {
      const user = await ProfileApi.getUser(userId);
      if (mine !== reads.current) return;
      const value = user.personalInstructions ?? '';
      setSaved(value);
      setText(value);
    } catch {
      if (mine === reads.current) setStatus('loadFailed');
    }
  }, [userId]);

  const haveIt = known !== undefined;
  useEffect(() => {
    if (!haveIt) void read();
    // A read still on its way when this effect is undone (React runs effects twice in development) is dropped.
    return () => {
      reads.current += 1;
    };
  }, [haveIt, read]);

  const save = async () => {
    if (!userId || saving) return;
    setSaving(true);
    setStatus('idle');
    try {
      const value = await ProfileApi.updatePersonalInstructions(userId, text);
      setSaved(value);
      setText(value);
      useUserStore.getState().updateProfile({ personalInstructions: value === '' ? null : value });
      setStatus('saved');
    } catch {
      setStatus('failed');
    } finally {
      setSaving(false);
    }
  };

  const label = t('workspace.profile.personalInstructions.label');
  return (
    <Box style={{ marginBottom: 'var(--space-5)' }}>
      <SettingsSection title={t('workspace.profile.personalInstructions.title')}>
        <Text size="2" as="p" style={{ color: 'var(--gray-11)', marginBottom: 'var(--space-2)' }}>
          {t('workspace.profile.personalInstructions.description')}
        </Text>
        <TextArea
          value={text}
          onChange={(e) => {
            setText(e.target.value);
            if (status === 'saved') setStatus('idle');
          }}
          maxLength={PERSONAL_INSTRUCTIONS_MAX}
          // Read-only while saving, so the answer cannot replace text typed after Save.
          disabled={saved === null || saving}
          rows={4}
          aria-label={label}
          placeholder={t('workspace.profile.personalInstructions.placeholder')}
          data-testid="personal-instructions-input"
        />
        <Flex align="center" justify="between" gap="2" wrap="wrap" style={{ marginTop: 'var(--space-2)' }}>
          <Text size="1" style={{ color: 'var(--gray-11)' }}>
            {text.length}/{PERSONAL_INSTRUCTIONS_MAX}
          </Text>
          <Button
            size="2"
            onClick={() => void save()}
            disabled={saved === null || saving || text === saved}
            data-testid="personal-instructions-save"
          >
            {t('action.save')}
          </Button>
        </Flex>
        {status === 'saved' && (
          <Text size="1" as="p" role="status" style={{ color: 'var(--green-11)', marginTop: 'var(--space-2)' }}>
            {t('workspace.profile.personalInstructions.saved')}
          </Text>
        )}
        {status === 'failed' && (
          <Text size="1" as="p" role="alert" style={{ color: 'var(--red-11)', marginTop: 'var(--space-2)' }}>
            {t('workspace.profile.personalInstructions.failed')}
          </Text>
        )}
        {status === 'loadFailed' && (
          <Flex align="center" gap="2" wrap="wrap" style={{ marginTop: 'var(--space-2)' }}>
            <Text size="1" as="p" role="alert" style={{ color: 'var(--red-11)' }}>
              {t('workspace.profile.personalInstructions.loadFailed')}
            </Text>
            <Button size="1" variant="soft" color="gray" onClick={() => void read()}>
              {t('action.tryAgain')}
            </Button>
          </Flex>
        )}
      </SettingsSection>
    </Box>
  );
}
