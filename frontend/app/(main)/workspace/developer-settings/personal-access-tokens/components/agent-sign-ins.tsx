'use client';

import React, { useCallback, useEffect, useState } from 'react';
import { Box } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Notice } from '@/app/components/ui/notice';
import { SettingsItem, SettingsSection } from '../../../components/settings-section';
import { useTranslation } from 'react-i18next';
import { useToastStore } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { loadFailureText } from '@/app/(main)/workspace/components/load-failure-text';
import { AgentSignInApi, type AgentSignIn } from '../api';

/** The agents the user approved, each revocable. Renders nothing when there are none; a failed load offers a retry. */
export function AgentSignIns() {
  const { t, i18n } = useTranslation();
  const addToast = useToastStore((s) => s.addToast);
  const [items, setItems] = useState<AgentSignIn[]>([]);
  // The caught error, worded at render: depending on `t` in `load` would ask
  // again on every language switch. Boxed, as a caught value can itself be falsy.
  const [loadFailure, setLoadFailure] = useState<{ error: unknown } | null>(null);
  const [loading, setLoading] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      setItems(await AgentSignInApi.list());
      setLoadFailure(null);
    } catch (err: unknown) {
      setLoadFailure({ error: err });
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const revoke = async (id: string) => {
    try {
      await AgentSignInApi.revoke(id);
      addToast({ variant: 'success', title: t('workspace.agentSignIns.revokedTitle'), duration: 3000 });
      void load();
    } catch (err: unknown) {
      toastApiFailure(err, t('workspace.agentSignIns.errorTitle'));
    }
  };

  if (loadFailure) {
    return (
      <Notice
        tone="danger"
        role="alert"
        mt="5"
        action={
          <Button intent="secondary" size="sm" type="button" loading={loading} onClick={() => void load()}>
            {t('action.tryAgain')}
          </Button>
        }
      >
        {loadFailureText(t('workspace.agentSignIns.loadError'), loadFailure.error)}
      </Notice>
    );
  }
  if (items.length === 0) return null;

  return (
    <Box mt="5" flexShrink="0">
      <SettingsSection
        title={t('workspace.agentSignIns.title')}
        description={t('workspace.agentSignIns.subtitle')}
        gap="2"
      >
        {items.map((item) => (
          <SettingsItem
            key={item.id}
            title={<span style={{ overflowWrap: 'anywhere' }}>{item.id}</span>}
            description={`${t('workspace.agentSignIns.columnApproved')} ${new Date(item.created_at).toLocaleDateString(
              i18n.language,
              { year: 'numeric', month: 'short', day: 'numeric' },
            )}`}
          >
            <Button
              intent="dangerQuiet"
              type="button"
              aria-label={t('workspace.agentSignIns.revokeAria', { id: item.id })}
              onClick={() => void revoke(item.id)}
            >
              {t('workspace.agentSignIns.revoke')}
            </Button>
          </SettingsItem>
        ))}
      </SettingsSection>
    </Box>
  );
}
