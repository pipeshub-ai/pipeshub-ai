'use client';

import React, { useEffect, useRef, useState } from 'react';
import { useRouter } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { Box, Button, Flex, Spinner, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ChoiceRows, defaultFirst, icon, logo, type Choice } from '@/app/(main)/components/choice-rows';
import { toast } from '@/lib/store/toast-store';
import { useSetupRequiredStore } from '@/lib/store/setup-required-store';
import { useAiModelsManager } from '@/app/(main)/workspace/ai-models/hooks/use-ai-models-manager';
import type { AIModelProvider } from '@/app/(main)/workspace/ai-models/types';
import type { ModelConfigSaveResult } from '@/app/(main)/workspace/ai-models/components/model-config-dialog';
import { useUsersStore } from '@/app/(main)/workspace/users/store';
import { useOnboardingStore } from '@/app/(main)/onboarding/store';
import type { StorageProviderType } from '@/app/components/storage-config/types';
import type { SetupStepId } from '@/app/(main)/components/setup-list/setup-status';
import { SKIPPABLE_STEPS } from './transcript';

const ACTION_ICON: Record<SetupStepId, string> = {
  model: 'memory',
  embeddings: 'hub',
  storage: 'folder',
  app: 'apps',
  mail: 'mail',
  invite: 'group_add',
};

type StorageChoice = Exclude<StorageProviderType, ''>;
const STORAGE_CHOICES: StorageChoice[] = ['local', 's3', 'azureBlob', 'gcs'];

const STORAGE_ICON: Record<StorageChoice, string> = { local: 'dns', s3: 'cloud', azureBlob: 'cloud', gcs: 'cloud' };

// A digit meant for a field, a shortcut or an open dialog is not a pick.
const typingElsewhere = (e: KeyboardEvent): boolean =>
  e.defaultPrevented ||
  e.ctrlKey ||
  e.metaKey ||
  e.altKey ||
  Boolean((e.target as HTMLElement | null)?.closest?.('input, textarea, select, [contenteditable="true"], [role="dialog"]')) ||
  document.querySelector('[role="dialog"]') !== null;

/**
 * The open setup step's question, above the composer. A choice opens the same form Settings uses; "Not now" puts
 * off a step the workspace works without. Hidden while the setup-required card is up, so the two never stack.
 */
export function SetupStepCard({
  step,
  mailDone,
  locked = false,
  onSkip,
  onSaved,
}: {
  step: SetupStepId;
  mailDone: boolean;
  /** This admin cannot do the step: it says who can, and offers only "Not now". */
  locked?: boolean;
  onSkip: (step: SetupStepId) => void;
  /** A form saved: read what is set up again. */
  onSaved: () => void;
}) {
  const { t } = useTranslation();
  const router = useRouter();
  const blocked = useSetupRequiredStore((s) => s.missing.length > 0);
  const [saved, setSaved] = useState(false);
  const onModelSaved = (result: ModelConfigSaveResult) => {
    if (result.mode === 'add') toast.success(t('setupChat.modelSaved', { name: result.modelName }));
    setSaved(true);
  };
  const llm = useAiModelsManager({
    enabled: step === 'model',
    registryCapability: 'text_generation',
    providerErrorKey: 'onboarding.stepAiModel.loadProvidersError',
    modelsErrorKey: 'onboarding.stepAiModel.loadModelsError',
    onModelSaved,
  });
  const embedding = useAiModelsManager({
    enabled: step === 'embeddings' && !locked,
    registryCapability: 'embedding',
    initialCapabilitySection: 'embedding',
    orderProviders: defaultFirst,
    providerErrorKey: 'onboarding.failedToLoadEmbeddingProviders',
    modelsErrorKey: 'onboarding.failedToLoadConfiguredModels',
    onModelSaved,
  });

  // A partly failed batch keeps the add form open on its failures: move on only once it has closed.
  const dialogOpen = llm.dialogOpen || embedding.dialogOpen;
  useEffect(() => {
    if (!saved || dialogOpen) return;
    setSaved(false);
    onSaved();
  }, [saved, dialogOpen, onSaved]);

  const action = (label: string, onPick: () => void): Choice[] => [
    { id: step, label, mark: icon(ACTION_ICON[step]), onPick },
  ];

  const choices = (): Choice[] => {
    if (locked) return [];
    switch (step) {
      case 'model':
        return llm.providers.map((p) => ({
          id: p.providerId,
          label: p.name,
          description: p.description,
          mark: logo(p),
          onPick: () => llm.openAdd(p, 'text_generation'),
        }));
      case 'embeddings':
        return embedding.providers.map((p) => ({
          id: p.providerId,
          label: p.providerId === 'default' ? t('setupChat.card.embeddings.default') : p.name,
          description: p.description,
          mark: logo(p),
          onPick: () => embedding.openAdd(p, 'embedding'),
        }));
      case 'storage':
        return STORAGE_CHOICES.map((type) => ({
          id: type,
          label: t(`setupChat.card.storage.${type}`),
          description: t(`setupChat.card.storage.${type}Note`),
          mark: icon(STORAGE_ICON[type]),
          onPick: () => {
            useOnboardingStore.getState().setStorage({ providerType: type });
            useSetupRequiredStore.getState().openPanel('storage');
          },
        }));
      case 'app':
        return action(t('setupChat.card.app.action'), () => router.push('/workspace/connectors/team'));
      case 'mail':
        return action(t('setupChat.card.mail.action'), () => useSetupRequiredStore.getState().openPanel('smtp'));
      case 'invite':
        return action(t('setupChat.card.invite.action'), () => {
          useUsersStore.getState().openInvitePanel();
          useSetupRequiredStore.getState().openPanel('invite');
        });
    }
  };

  const rows = choices();
  const rowsRef = useRef(rows);
  rowsRef.current = rows;

  // 1-9 picks that row, as the number beside it says.
  useEffect(() => {
    if (blocked) return;
    const onKey = (e: KeyboardEvent) => {
      const row = /^[1-9]$/.test(e.key) ? rowsRef.current[Number(e.key) - 1] : undefined;
      if (!row || typingElsewhere(e)) return;
      e.preventDefault();
      row.onPick();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [blocked]);

  const loading =
    !locked && ((step === 'model' && llm.loadingProviders) || (step === 'embeddings' && embedding.loadingProviders));
  const lockedScope = step === 'embeddings' ? 'embedding.locked' : null;
  const question = locked
    ? t(lockedScope ? `setupRequired.${lockedScope}Title` : 'setupRequired.managed.title')
    : t(`setupChat.card.${step}.question`);
  const hint = locked
    ? t(lockedScope ? `setupRequired.${lockedScope}Body` : 'setupRequired.managed.body')
    : step === 'invite' && !mailDone
      ? t('setupChat.card.invite.hintNoMail')
      : t(`setupChat.card.${step}.hint`);

  return (
    <>
      {!blocked && (
        <Box
          role="group"
          aria-label={question}
          style={{
            marginBottom: 'var(--space-2)',
            width: '100%',
            boxSizing: 'border-box',
            background: 'var(--color-panel-solid)',
            border: '1px solid var(--olive-6)',
            borderRadius: 'var(--radius-3)',
            boxShadow: 'var(--shadow-4)',
            overflow: 'hidden',
          }}
        >
          <Flex direction="column" gap="1" px="4" py="2" style={{ borderBottom: '1px solid var(--olive-4)' }}>
            <Text size="1" color="gray">
              {t('setupChat.card.eyebrow')}
            </Text>
            <Text size="2" weight="medium">
              {question}
            </Text>
            <Text size="1" color="gray">
              {hint}
            </Text>
          </Flex>
          <Box px="4" style={{ maxHeight: '28vh', overflowY: 'auto' }}>
            {loading ? (
              <Flex justify="center" py="3">
                <Spinner size="2" />
              </Flex>
            ) : (
              <ChoiceRows rows={rows} numbered />
            )}
          </Box>
          {(locked || SKIPPABLE_STEPS.includes(step)) && (
            <Flex justify="end" px="4" py="2" style={{ borderTop: '1px solid var(--olive-4)' }}>
              <Button size="2" variant="soft" color="gray" onClick={() => onSkip(step)}>
                {t('setupChat.notNow')}
              </Button>
            </Flex>
          )}
        </Box>
      )}
      {llm.dialogs}
      {embedding.dialogs}
    </>
  );
}
