'use client';

import React, { useEffect } from 'react';
import useSWR from 'swr';
import { Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { useOnboardingStore } from '../store';
import { StepCard } from './step-card';
import { SWR_POLICY } from '@/lib/api/swr-cache';
import { AI_MODEL_KEYS, AIModelsApi } from '@/app/(main)/workspace/ai-models/api';
import { ModeCardRow } from '@/app/(main)/workspace/ai-models/components/ai-mode';
import { useAiMode } from '@/app/(main)/workspace/ai-models/hooks/use-ai-mode';
import { AI_MODE_OVERRIDE_SPECS } from '@/app/(main)/workspace/ai-models/ai-mode-contract';

/**
 * Optional: nothing changes unless the admin applies a mode here. The models
 * from the AI-model and embedding steps exist by now, so the preview is the real one.
 */
export function StepAiMode() {
  const { t } = useTranslation();
  const { markStepCompleted } = useOnboardingStore();
  const aiMode = useAiMode();
  // Names are a nicety in the preview; without them the keys still show. Same cache entry as the model steps.
  const models = useSWR(AI_MODEL_KEYS.all, () => AIModelsApi.getAllModels(), SWR_POLICY.sessionStable);

  useEffect(() => {
    markStepCompleted('ai-mode');
  }, [markStepCompleted]);

  return (
    <StepCard title={t('onboarding.stepAiMode.title')}>
      <Text as="p" size="2" mb="4" style={{ color: 'var(--text-secondary)' }}>
        {t('onboarding.stepAiMode.intro')}
      </Text>
      <ModeCardRow
        status={aiMode.status}
        loading={aiMode.loading}
        error={aiMode.error}
        onReload={() => void aiMode.reload()}
        configuredModels={models.data?.models}
        overrideSpecs={AI_MODE_OVERRIDE_SPECS}
        hideAdvanced
      />
    </StepCard>
  );
}
