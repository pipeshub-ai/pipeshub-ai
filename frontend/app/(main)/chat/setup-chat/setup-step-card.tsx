'use client';

import React from 'react';
import { useRouter } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { Box, Button, Flex, Spinner, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { toast } from '@/lib/store/toast-store';
import { useSetupRequiredStore } from '@/lib/store/setup-required-store';
import { useSetupChatStore } from '@/lib/store/setup-chat-store';
import { useAiModelsManager } from '@/app/(main)/workspace/ai-models/hooks/use-ai-models-manager';
import type { AIModelProvider } from '@/app/(main)/workspace/ai-models/types';
import type { ModelConfigSaveResult } from '@/app/(main)/workspace/ai-models/components/model-config-dialog';
import { useUsersStore } from '@/app/(main)/workspace/users/store';
import { useOnboardingStore } from '@/app/(main)/onboarding/store';
import type { StorageProviderType } from '@/app/(main)/onboarding/types';
import type { SetupStepId } from '@/app/(main)/components/setup-list/setup-status';
import { SKIPPABLE_STEPS } from './transcript';

const ICON: Record<SetupStepId, string> = {
  model: 'memory',
  embeddings: 'hub',
  storage: 'folder',
  app: 'apps',
  mail: 'mail',
  invite: 'group_add',
};

const STORAGE_CHOICES: StorageProviderType[] = ['local', 's3'];

// The system-provided embedding model first, as onboarding lists it.
function defaultFirst(providers: AIModelProvider[]): AIModelProvider[] {
  return [...providers].sort((a, b) => Number(b.providerId === 'default') - Number(a.providerId === 'default'));
}

interface Choice {
  id: string;
  label: string;
  onPick: () => void;
}

/**
 * The open setup step's question, above the composer. A choice opens the same form Settings uses; "Not now" puts
 * off a step the workspace works without. Hidden while the setup-required card is up, so the two never stack.
 */
export function SetupStepCard({
  step,
  mailDone,
  onSkip,
  onSaved,
}: {
  step: SetupStepId;
  mailDone: boolean;
  onSkip: (step: SetupStepId) => void;
  /** A form saved: read what is set up again. */
  onSaved: () => void;
}) {
  const { t } = useTranslation();
  const router = useRouter();
  const blocked = useSetupRequiredStore((s) => s.missing.length > 0);
  const onModelSaved = (result: ModelConfigSaveResult) => {
    if (result.mode === 'add') toast.success(t('setupChat.modelSaved', { name: result.modelName }));
    onSaved();
  };
  const llm = useAiModelsManager({
    enabled: step === 'model',
    registryCapability: 'text_generation',
    providerErrorKey: 'onboarding.stepAiModel.loadProvidersError',
    modelsErrorKey: 'onboarding.stepAiModel.loadModelsError',
    onModelSaved,
  });
  const embedding = useAiModelsManager({
    enabled: step === 'embeddings',
    registryCapability: 'embedding',
    initialCapabilitySection: 'embedding',
    orderProviders: defaultFirst,
    providerErrorKey: 'onboarding.failedToLoadEmbeddingProviders',
    modelsErrorKey: 'onboarding.failedToLoadConfiguredModels',
    onModelSaved,
  });

  const choices = (): Choice[] => {
    switch (step) {
      case 'model':
        return llm.providers.map((p) => ({ id: p.providerId, label: p.name, onPick: () => llm.openAdd(p, 'text_generation') }));
      case 'embeddings':
        return embedding.providers.map((p) => ({
          id: p.providerId,
          label: p.providerId === 'default' ? t('setupChat.card.embeddings.default') : p.name,
          onPick: () => embedding.openAdd(p, 'embedding'),
        }));
      case 'storage':
        return STORAGE_CHOICES.map((type) => ({
          id: type,
          label: t(`setupChat.card.storage.${type}`),
          onPick: () => {
            useOnboardingStore.getState().setStorage({ providerType: type });
            useSetupChatStore.getState().openPanel('storage');
          },
        }));
      case 'app':
        return [{ id: 'app', label: t('setupChat.card.app.action'), onPick: () => router.push('/workspace/connectors/team') }];
      case 'mail':
        return [{ id: 'mail', label: t('setupChat.card.mail.action'), onPick: () => useSetupChatStore.getState().openPanel('mail') }];
      case 'invite':
        return [{ id: 'invite', label: t('setupChat.card.invite.action'), onPick: () => useUsersStore.getState().openInvitePanel() }];
    }
  };

  const loading = (step === 'model' && llm.loadingProviders) || (step === 'embeddings' && embedding.loadingProviders);
  const hint = step === 'invite' && !mailDone ? t('setupChat.card.invite.hintNoMail') : t(`setupChat.card.${step}.hint`);

  return (
    <>
      {!blocked && (
        <Box
          role="group"
          aria-label={t(`setupChat.card.${step}.question`)}
          style={{
            marginBottom: 'var(--space-2)',
            width: '100%',
            boxSizing: 'border-box',
            padding: 'var(--space-3)',
            background: 'var(--color-panel-solid)',
            border: '1px solid var(--olive-6)',
            borderRadius: 'var(--radius-3)',
            boxShadow: 'var(--shadow-4)',
          }}
        >
          <Flex align="start" gap="3">
            <Flex
              align="center"
              justify="center"
              style={{ width: 32, height: 32, flexShrink: 0, borderRadius: 'var(--radius-2)', background: 'var(--olive-3)' }}
            >
              <MaterialIcon name={ICON[step]} size={18} color="var(--accent-11)" />
            </Flex>
            <Flex direction="column" gap="1" style={{ flex: 1, minWidth: 0 }}>
              <Text size="1" color="gray">
                {t('setupChat.card.eyebrow')}
              </Text>
              <Text size="2" weight="medium">
                {t(`setupChat.card.${step}.question`)}
              </Text>
              <Text size="1" color="gray">
                {hint}
              </Text>
              <Flex gap="2" wrap="wrap" mt="2" style={{ maxHeight: '40vh', overflowY: 'auto' }}>
                {loading ? (
                  <Spinner size="2" />
                ) : (
                  choices().map((c) => (
                    <Button key={c.id} size="3" variant="outline" color="gray" style={{ minHeight: 44 }} onClick={c.onPick}>
                      {c.label}
                    </Button>
                  ))
                )}
                {SKIPPABLE_STEPS.includes(step) && (
                  <Button size="3" variant="soft" color="gray" style={{ minHeight: 44 }} onClick={() => onSkip(step)}>
                    {t('setupChat.notNow')}
                  </Button>
                )}
              </Flex>
            </Flex>
          </Flex>
        </Box>
      )}
      {llm.dialogs}
      {embedding.dialogs}
    </>
  );
}
