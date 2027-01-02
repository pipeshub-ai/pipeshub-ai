'use client';

import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Button, Flex, Switch, Text, TextField } from '@radix-ui/themes';
import { describeFailure, isUntoldFailure } from '@/lib/api/error-description';
import { useToastStore } from '@/lib/store/toast-store';
import { ConfirmationDialog, SettingsSection } from '../../components';
import { LabsApi, type DataRetentionPayload } from '../api';
import {
  CHAT_RETENTION_MAX_DAYS,
  CHAT_RETENTION_MIN_DAYS,
  needsConfirmation,
  parseChatRetentionDays,
  readChatRetention,
  withChatRetention,
  type ChatRetentionForm,
} from '../chat-retention';

interface ChatRetentionSectionProps {
  /** The retention settings the page loaded; null when the server does not send them (an older server): nothing is shown. */
  retention: DataRetentionPayload | null;
  /** False when this account may not change them: the section shows what is saved and says so. */
  editable?: boolean;
  /** The settings now saved, after a save went through. */
  onSaved: (next: DataRetentionPayload) => void;
}

/** Admin setting: delete chats that nobody has used for a number of days, for the whole organization. Off until turned on. */
export function ChatRetentionSection({ retention, editable = true, onSaved }: ChatRetentionSectionProps) {
  const { t } = useTranslation();
  const addToast = useToastStore((s) => s.addToast);
  const saved = retention ? readChatRetention(retention) : null;
  const [enabled, setEnabled] = useState(saved?.enabled ?? false);
  const [dryRun, setDryRun] = useState(saved?.dryRun ?? false);
  const [daysText, setDaysText] = useState(String(saved?.days ?? ''));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [confirmOpen, setConfirmOpen] = useState(false);

  // What is saved is what shows: after the page loads, and after a save.
  const savedEnabled = saved?.enabled;
  const savedDryRun = saved?.dryRun;
  const savedDays = saved?.days;
  useEffect(() => {
    if (savedEnabled === undefined || savedDryRun === undefined || savedDays === undefined) return;
    setEnabled(savedEnabled);
    setDryRun(savedDryRun);
    setDaysText(String(savedDays));
    setError(null);
  }, [savedEnabled, savedDryRun, savedDays]);

  if (!retention || !saved) return null;

  const days = parseChatRetentionDays(daysText);
  const daysInvalid = enabled && days === null;
  const next: ChatRetentionForm | null = days === null ? null : { enabled, dryRun, days };
  // The days can be left alone while the task is off: only the switches are saved then.
  const effective: ChatRetentionForm | null = next ?? (enabled ? null : { enabled, dryRun, days: saved.days });
  const dirty = !!effective && (effective.enabled !== saved.enabled || effective.dryRun !== saved.dryRun || effective.days !== saved.days);

  const turnOn = (value: boolean) => {
    setEnabled(value);
    // Turned on from off: always start by only counting what would go, whatever was chosen before; ending the preview
    // is a separate, deliberate step. Back on within the same edit of a task that is saved on: what is saved.
    if (value) setDryRun(saved.enabled ? saved.dryRun : true);
  };

  const save = async () => {
    if (!effective || saving) return;
    setSaving(true);
    setError(null);
    try {
      const sent = withChatRetention(retention, effective);
      await LabsApi.saveSettings({ dataRetention: sent });
      addToast({ variant: 'success', title: t('workspace.labs.chatRetention.saved') });
      onSaved(sent);
    } catch (failure) {
      if (isUntoldFailure(failure)) return;
      setError(describeFailure(failure, t('workspace.labs.chatRetention.saveError')));
    } finally {
      setSaving(false);
    }
  };

  const onSave = () => {
    if (effective && needsConfirmation(saved, effective)) setConfirmOpen(true);
    else void save();
  };

  // The preview only counts; the dialog says so, and only the real thing is worded as a deletion.
  const previewOnly = !!effective && effective.enabled && effective.dryRun;

  const rowStyle = { width: '100%' } as const;
  const titleStyle = { color: 'var(--slate-12)', display: 'block' } as const;
  const hintStyle = { color: 'var(--slate-11)', display: 'block', marginTop: 2, lineHeight: '16px', fontWeight: 300 } as const;

  return (
    <Box data-testid="labs-chat-retention" style={{ marginBottom: 'var(--space-5)' }}>
      <SettingsSection>
        <Flex direction="column" gap="4" style={rowStyle}>
          <Flex align="center" justify="between" gap="4" style={rowStyle}>
            <Box style={{ flex: 1 }}>
              <Text size="2" weight="medium" style={titleStyle}>
                {t('workspace.labs.chatRetention.title')}
              </Text>
              <Text size="1" style={hintStyle}>
                {t('workspace.labs.chatRetention.description')}
              </Text>
            </Box>
            <Switch
              checked={enabled}
              disabled={!editable || saving}
              onCheckedChange={turnOn}
              aria-label={t('workspace.labs.chatRetention.enabledLabel')}
              data-testid="chat-retention-enabled"
              style={{ cursor: 'pointer' }}
            />
          </Flex>

          {enabled && (
            <>
              <Flex align="center" justify="between" gap="4" style={rowStyle}>
                <Box style={{ flex: 1 }}>
                  <Text size="2" style={titleStyle}>
                    {t('workspace.labs.chatRetention.daysLabel')}
                  </Text>
                  {daysInvalid && (
                    <Text size="1" role="alert" style={{ color: 'var(--red-11)', display: 'block', marginTop: 2 }}>
                      {t('workspace.labs.chatRetention.daysInvalid', {
                        min: CHAT_RETENTION_MIN_DAYS,
                        max: CHAT_RETENTION_MAX_DAYS,
                      })}
                    </Text>
                  )}
                </Box>
                <TextField.Root
                  value={daysText}
                  onChange={(e) => setDaysText(e.target.value)}
                  inputMode="numeric"
                  readOnly={!editable || saving}
                  aria-label={t('workspace.labs.chatRetention.daysLabel')}
                  aria-invalid={daysInvalid}
                  data-testid="chat-retention-days"
                  style={{ width: 110, flexShrink: 0 }}
                />
              </Flex>

              <Flex align="center" justify="between" gap="4" style={rowStyle}>
                <Box style={{ flex: 1 }}>
                  <Text size="2" style={titleStyle}>
                    {t('workspace.labs.chatRetention.dryRunLabel')}
                  </Text>
                  <Text size="1" style={hintStyle}>
                    {t('workspace.labs.chatRetention.dryRunHint')}
                  </Text>
                </Box>
                <Switch
                  checked={dryRun}
                  disabled={!editable || saving}
                  onCheckedChange={setDryRun}
                  aria-label={t('workspace.labs.chatRetention.dryRunLabel')}
                  data-testid="chat-retention-dry-run"
                  style={{ cursor: 'pointer' }}
                />
              </Flex>

              <Text size="1" as="p" style={hintStyle}>
                {t('workspace.labs.chatRetention.keeps')}
              </Text>
              <Text size="1" as="p" style={hintStyle}>
                {t('workspace.labs.chatRetention.afterwards')}
              </Text>
            </>
          )}

          {!editable && (
            <Text size="1" as="p" role="note" data-testid="chat-retention-read-only" style={hintStyle}>
              {t('workspace.labs.chatRetention.readOnlyNote')}
            </Text>
          )}

          {error && (
            <Text size="1" as="p" role="alert" data-testid="chat-retention-error" style={{ color: 'var(--red-11)' }}>
              {error}
            </Text>
          )}

          {editable && (
            <Flex justify="end" style={rowStyle}>
              <Button size="2" onClick={onSave} disabled={!dirty || saving} data-testid="chat-retention-save">
                {t('workspace.labs.chatRetention.save')}
              </Button>
            </Flex>
          )}
        </Flex>
      </SettingsSection>

      <ConfirmationDialog
        open={confirmOpen}
        onOpenChange={setConfirmOpen}
        title={t(previewOnly ? 'workspace.labs.chatRetention.confirmPreviewTitle' : 'workspace.labs.chatRetention.confirmTitle')}
        message={t(previewOnly ? 'workspace.labs.chatRetention.confirmPreviewMessage' : 'workspace.labs.chatRetention.confirmMessage', {
          days: effective?.days ?? saved.days,
        })}
        confirmLabel={t(previewOnly ? 'workspace.labs.chatRetention.confirmPreviewButton' : 'workspace.labs.chatRetention.confirmButton')}
        confirmVariant={previewOnly ? 'primary' : 'danger'}
        isLoading={saving}
        onConfirm={async () => {
          await save();
          setConfirmOpen(false);
        }}
      />
    </Box>
  );
}
