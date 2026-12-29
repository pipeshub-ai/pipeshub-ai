'use client';

import React, { useEffect, useState } from 'react';
import { useRouter } from 'next/navigation';
import { useSWRConfig } from 'swr';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Text } from '@radix-ui/themes';
import { Spinner } from '@/app/components/ui/spinner';
import { toast } from '@/lib/store/toast-store';
import { WorkspaceRightPanel } from '@/app/(main)/workspace/components/workspace-right-panel';
import { StepStorage } from '@/app/(main)/onboarding/components/step-storage';
import { useAiModelsManager } from '@/app/(main)/workspace/ai-models/hooks/use-ai-models-manager';
import { SmtpConfigurePanel } from '@/app/(main)/workspace/mail/components/smtp-configure-panel';
import { SmtpApi } from '@/app/(main)/workspace/mail/api';
import type { SmtpConfig } from '@/app/(main)/workspace/mail/types';
import { InviteUsersSidebar } from '@/app/(main)/workspace/users/components';
import { useUsersStore } from '@/app/(main)/workspace/users/store';
import { ChoiceRows, defaultFirst, logo } from '@/app/(main)/components/choice-rows';
import { readSetupDone, SETUP_STATUS_KEY } from '@/app/(main)/components/setup-list/setup-status';
import { useSetupRequiredStore } from '@/lib/store/setup-required-store';

/** The providers as rows; picking one opens the same add-model form Settings uses, over this panel. */
function ModelChoices({ kind, onSaved }: { kind: 'llm' | 'embedding'; onSaved: () => void }) {
  const { t } = useTranslation();
  const embedding = kind === 'embedding';
  const [saved, setSaved] = useState(false);
  const manager = useAiModelsManager({
    registryCapability: embedding ? 'embedding' : 'text_generation',
    initialCapabilitySection: embedding ? 'embedding' : undefined,
    orderProviders: embedding ? defaultFirst : undefined,
    providerErrorKey: embedding ? 'onboarding.failedToLoadEmbeddingProviders' : 'onboarding.stepAiModel.loadProvidersError',
    modelsErrorKey: embedding ? 'onboarding.failedToLoadConfiguredModels' : 'onboarding.stepAiModel.loadModelsError',
    onModelSaved: (result) => {
      if (result.mode !== 'add') return;
      toast.success(t('setupChat.modelSaved', { name: result.modelName }));
      setSaved(true);
    },
  });
  // A partly failed batch keeps the add form open on its failures: leave only once it has closed.
  useEffect(() => {
    if (saved && !manager.dialogOpen) onSaved();
  }, [saved, manager.dialogOpen, onSaved]);
  const step = embedding ? 'embeddings' : 'model';
  return (
    <>
      <Flex direction="column" gap="1" mb="3">
        <Text size="3" weight="medium">
          {t(`setupChat.card.${step}.question`)}
        </Text>
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>
          {t(`setupChat.card.${step}.hint`)}
        </Text>
      </Flex>
      {manager.loadingProviders ? (
        <Flex justify="center" py="3">
          <Spinner size={16} />
        </Flex>
      ) : (
        <ChoiceRows
          rows={manager.providers.map((p) => ({
            id: p.providerId,
            label: embedding && p.providerId === 'default' ? t('setupChat.card.embeddings.default') : p.name,
            description: p.description,
            mark: logo(p),
            onPick: () => manager.openAdd(p, embedding ? 'embedding' : 'text_generation'),
          }))}
        />
      )}
      {manager.dialogs}
    </>
  );
}

function MailPanel({ onClose }: { onClose: () => void }) {
  const { t } = useTranslation();
  const router = useRouter();
  // Undefined until read: the form takes its starting values once, so it opens after them.
  const [config, setConfig] = useState<SmtpConfig | null | undefined>(undefined);

  useEffect(() => {
    let live = true;
    SmtpApi.getSmtpConfig()
      .then((stored) => {
        if (live) setConfig(stored);
      })
      // Nothing stored yet: the form starts empty.
      .catch(() => {
        if (live) setConfig(null);
      });
    return () => {
      live = false;
    };
  }, []);

  if (config === undefined) {
    return (
      <WorkspaceRightPanel
        open
        onOpenChange={(open) => {
          if (!open) onClose();
        }}
        title={t('setupRequired.smtp.action')}
        hideFooter
      >
        <Flex justify="center" py="3">
          <Spinner size={16} />
        </Flex>
      </WorkspaceRightPanel>
    );
  }
  return (
    <SmtpConfigurePanel
      open
      isConfigured={Boolean(config)}
      initialConfig={config}
      onClose={onClose}
      onSave={(next) => SmtpApi.saveSmtpConfig(next)}
      onSaveSuccess={() => {
        toast.success(t('workspace.mail.toasts.saved'));
        onClose();
        // A save never turns email back on: show the switch to whoever had turned it off.
        if (config?.enabled !== false) return;
        // The save took the card down, but nothing sends yet: it stays until email is turned on.
        useSetupRequiredStore.getState().show(['smtp']);
        router.push('/workspace/mail');
      }}
    />
  );
}

function InvitePanel({ onClose }: { onClose: () => void }) {
  const { mutate } = useSWRConfig();
  const open = useUsersStore((s) => s.isInvitePanelOpen);
  const [smtpReady, setSmtpReady] = useState(true);

  useEffect(() => {
    let live = true;
    readSetupDone()
      .then((done) => {
        if (live) setSmtpReady(done.mail);
      })
      .catch(() => undefined);
    return () => {
      live = false;
    };
  }, []);

  // The sidebar closes itself through the users store.
  useEffect(() => {
    if (!open) onClose();
  }, [open, onClose]);

  return <InviteUsersSidebar onInviteSuccess={() => void mutate(SETUP_STATUS_KEY)} isSmtpConfigured={smtpReady} />;
}

/** Every setup form, as a panel from the right over whatever page asked for it: nothing here changes the page. */
export function SetupPanel() {
  const { t } = useTranslation();
  const { mutate } = useSWRConfig();
  const panel = useSetupRequiredStore((s) => s.panel);

  // Whatever was saved while it was open is no longer missing.
  const close = React.useCallback(async () => {
    useSetupRequiredStore.getState().openPanel(null);
    void mutate(SETUP_STATUS_KEY);
    const before = useSetupRequiredStore.getState().missing;
    const done = await readSetupDone().catch(() => null);
    // A refusal that arrived during the read is newer than it.
    if (!done || useSetupRequiredStore.getState().missing !== before) return;
    useSetupRequiredStore
      .getState()
      .resolve([
        ...(done.model ? (['llm'] as const) : []),
        ...(done.embeddings ? (['embedding'] as const) : []),
        ...(done.storage ? (['storage'] as const) : []),
        ...(done.mail ? (['smtp'] as const) : []),
      ]);
  }, [mutate]);

  if (!panel) return null;
  if (panel === 'smtp') return <MailPanel onClose={() => void close()} />;
  if (panel === 'invite') return <InvitePanel onClose={close} />;
  return (
    <WorkspaceRightPanel
      open
      onOpenChange={(open) => {
        if (!open) void close();
      }}
      title={t(`setupRequired.${panel}.action`)}
      hideFooter
    >
      <Box>
        {panel === 'storage' ? (
          <StepStorage inSettings onSuccess={() => void close()} />
        ) : (
          <ModelChoices key={panel} kind={panel} onSaved={() => void close()} />
        )}
      </Box>
    </WorkspaceRightPanel>
  );
}
