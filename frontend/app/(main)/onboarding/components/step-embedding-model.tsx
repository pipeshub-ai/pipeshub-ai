'use client';

import React, { useCallback, useEffect } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { useOnboardingStore } from '../store';
import { StepCard } from './step-card';
import { toast } from '@/lib/store/toast-store';
import { ProviderGrid } from '@/app/(main)/workspace/ai-models/components';
import type { AIModelProvider } from '@/app/(main)/workspace/ai-models/types';
import { useAiModelsManager } from '@/app/(main)/workspace/ai-models/hooks/use-ai-models-manager';

const MODEL_ADDED_TOAST_DURATION_MS = 6000;

function orderDefaultEmbeddingProviderFirst(providers: AIModelProvider[]): AIModelProvider[] {
  const list = [...providers];
  const idx = list.findIndex((p) => p.providerId === 'default');
  if (idx <= 0) return list;
  const [row] = list.splice(idx, 1);
  list.unshift(row);
  return list;
}

interface StepEmbeddingModelProps {
  embeddingDefaultDialog: boolean;
  setEmbeddingDefaultDialog: React.Dispatch<React.SetStateAction<boolean>>;
  onRegistryHasSystemDefaultEmbedding?: (hasDefault: boolean) => void;
}

export function StepEmbeddingModel({
  embeddingDefaultDialog,
  setEmbeddingDefaultDialog,
  onRegistryHasSystemDefaultEmbedding,
}: StepEmbeddingModelProps) {
  const { t } = useTranslation();
  const { markStepCompleted, unmarkStepCompleted } = useOnboardingStore();
  const onProvidersLoaded = useCallback((providers: AIModelProvider[]) => {
    onRegistryHasSystemDefaultEmbedding?.(providers.some((provider) => provider.providerId === 'default'));
  }, [onRegistryHasSystemDefaultEmbedding]);

  const manager = useAiModelsManager({
    registryCapability: 'embedding',
    initialCapabilitySection: 'embedding',
    orderProviders: orderDefaultEmbeddingProviderFirst,
    onProvidersLoaded,
    providerErrorKey: 'onboarding.failedToLoadEmbeddingProviders',
    modelsErrorKey: 'onboarding.failedToLoadConfiguredModels',
    onModelSaved: (result) => {
      if (result.mode === 'add') {
        toast.success(t('onboarding.toastModelAddedEmbedding', { name: result.modelName }), {
          duration: MODEL_ADDED_TOAST_DURATION_MS,
        });
      }
      setEmbeddingDefaultDialog(false);
    },
  });

  useEffect(() => {
    if (!embeddingDefaultDialog || manager.loadingProviders) return;
    const defaultFromRegistry = manager.providers.find((provider) => provider.providerId === 'default');
    if (!defaultFromRegistry) {
      toast.error(t('onboarding.embeddingDefaultNotInRegistry'));
      setEmbeddingDefaultDialog(false);
      return;
    }
    manager.openAdd(defaultFromRegistry, 'embedding');
    setEmbeddingDefaultDialog(false);
  }, [
    embeddingDefaultDialog,
    manager.loadingProviders,
    manager.openAdd,
    manager.providers,
    setEmbeddingDefaultDialog,
    t,
  ]);

  useEffect(() => {
    if (!manager.modelsLoaded) return;
    const embeddings = manager.configuredModels.embedding ?? [];
    if (embeddings.length > 0) markStepCompleted('embedding-model');
    else unmarkStepCompleted('embedding-model');
  }, [manager.configuredModels, manager.modelsLoaded, markStepCompleted, unmarkStepCompleted]);

  const embedCount = manager.configuredModels.embedding?.length ?? 0;
  const registryHasSystemDefaultEmbedding = manager.providers.some((provider) => provider.providerId === 'default');

  return (
    <>
      <StepCard title={t('onboarding.stepHeading', { name: t('onboarding.steps.embeddingModel.title') })}>
        <Flex direction="column" gap="5">
          {!manager.isLoading && embedCount === 0 && (
            <Text size="2" style={{ color: 'var(--text-secondary)', display: 'block' }}>
              {registryHasSystemDefaultEmbedding
                ? t('onboarding.embeddingStepHint')
                : t('onboarding.embeddingStepHintNoRegistryDefault')}
            </Text>
          )}
          <ProviderGrid
            layout="embedded"
            hideCapabilityBadges
            showEmbeddingBuiltinPlaceholder={false}
            providers={manager.providers}
            configuredModels={manager.configuredModels}
            searchQuery={manager.searchQuery}
            onSearchChange={manager.setSearchQuery}
            mainSection={manager.mainSection}
            onMainSectionChange={manager.setMainSection}
            capabilitySection={manager.capabilitySection}
            onCapabilitySectionChange={manager.setCapabilitySection}
            onAdd={manager.openAdd}
            onEdit={manager.openEdit}
            onSetDefault={manager.handleSetDefault}
            onDelete={manager.openDelete}
            onRotate={manager.openRotate}
            isLoading={manager.isLoading}
            onRefresh={() => {
              void manager.loadProviders();
              void manager.loadModels();
            }}
          />
        </Flex>
      </StepCard>
      {manager.dialogs}
    </>
  );
}
