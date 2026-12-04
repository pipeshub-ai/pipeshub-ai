'use client';

import React, { useEffect, useState } from 'react';
import { Box, Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { useOnboardingStore } from '../store';
import { AIModelsApi } from '@/app/(main)/workspace/ai-models/api';
import { ModeCardRow } from '@/app/(main)/workspace/ai-models/components/ai-mode';
import { useAiMode } from '@/app/(main)/workspace/ai-models/hooks/use-ai-mode';
import { AI_MODE_OVERRIDE_SPECS } from '@/app/(main)/workspace/ai-models/ai-mode-contract';

/**
 * Optional: cloud models stay in use unless the admin applies a private mode here. The models
 * from the AI-model and embedding steps exist by now, so the preview is the real one.
 */
export function StepAiMode() {
  const { t } = useTranslation();
  const { markStepCompleted } = useOnboardingStore();
  const aiMode = useAiMode();
  const [models, setModels] = useState<unknown>(undefined);

  useEffect(() => {
    markStepCompleted('ai-mode');
  }, [markStepCompleted]);

  useEffect(() => {
    let live = true;
    AIModelsApi.getAllModels()
      .then((data) => {
        if (live) setModels(data.models);
      })
      // Names are a nicety in the preview; the keys still show without them.
      .catch(() => undefined);
    return () => {
      live = false;
    };
  }, []);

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
        configuredModels={models}
        overrideSpecs={AI_MODE_OVERRIDE_SPECS}
        hideAdvanced
      />
    </Box>
  );
}
