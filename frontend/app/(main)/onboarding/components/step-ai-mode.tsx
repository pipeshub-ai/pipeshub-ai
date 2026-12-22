'use client';

import React, { useEffect } from 'react';
import useSWR from 'swr';
import { Box, Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { useOnboardingStore } from '../store';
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
    <Box
      style={{
        backgroundColor: 'var(--gray-2)',
        border: '1px solid var(--gray-4)',
        borderRadius: 'var(--radius-3)',
        width: 'min(1100px, 100%)',
        maxHeight: '100%',
        overflowY: 'auto',
        padding: 'var(--space-5)',
      }}
      className="no-scrollbar"
    >
      <Flex direction="column" gap="2" mb="3">
        <Text size="4" weight="bold">{t('onboarding.stepAiMode.title')}</Text>
        <Text size="2" color="gray">{t('onboarding.stepAiMode.intro')}</Text>
      </Flex>
      <ModeCardRow
        status={aiMode.status}
        loading={aiMode.loading}
        error={aiMode.error}
        onReload={() => void aiMode.reload()}
        configuredModels={models.data?.models}
        overrideSpecs={AI_MODE_OVERRIDE_SPECS}
        hideAdvanced
      />
    </Box>
  );
}
