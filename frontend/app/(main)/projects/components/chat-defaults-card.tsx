'use client';

import React, { useState } from 'react';
import { Flex } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Card } from '@/app/components/ui/card';
import { useTranslation } from 'react-i18next';
import {
  ModelSelectorPanel,
  getAppliedReasoningEffortLabel,
} from '@/chat/components/chat-panel/expansion-panels/model-selector/model-selector-panel';
import {
  useChatStore,
  ASSISTANT_CTX,
  isModelReasoningCapable,
  getModelDefaultReasoningEffort,
} from '@/chat/store';
import type { ModelOverride } from '@/chat/types';
import { PanelHeader, PanelRow } from './panel-section';

export function ChatDefaultsCard() {
  const { t } = useTranslation();
  const [isDialogOpen, setIsDialogOpen] = useState(false);

  const settings = useChatStore((s) => s.settings);
  const setSelectedModelForCtx = useChatStore((s) => s.setSelectedModelForCtx);
  const displayModel = settings.selectedModels[ASSISTANT_CTX] ?? settings.defaultModels[ASSISTANT_CTX] ?? null;
  const displayModelLabel = displayModel
    ? displayModel.modelFriendlyName || displayModel.modelName
    : t('chat.aiModelsTooltip', { defaultValue: 'AI model' });

  const supportsReasoning = isModelReasoningCapable(ASSISTANT_CTX, displayModel);
  const reasoningEffortOverride = settings.reasoningEffort[ASSISTANT_CTX] ?? null;
  const reasoningEffortLabel = supportsReasoning
    ? getAppliedReasoningEffortLabel(t, {
        picked: reasoningEffortOverride,
        modelDefault: getModelDefaultReasoningEffort(ASSISTANT_CTX, displayModel),
      })
    : null;

  const handleModelSelect = (model: ModelOverride) => {
    setSelectedModelForCtx(ASSISTANT_CTX, model);
  };

  return (
    <Card padding="none" surface="subtle" style={{ overflow: 'hidden' }}>
      <PanelHeader title={t('chat.projects.workspace.chatDefaultsTitle', { defaultValue: 'Chat defaults' })} />
      <PanelRow
        label={t('chat.projects.workspace.modelLabel', { defaultValue: 'Model' })}
        value={displayModelLabel}
        onClick={() => setIsDialogOpen(true)}
        isFirst
      />
      {reasoningEffortLabel && (
        <PanelRow
          label={t('chat.reasoningEffort.label', { defaultValue: 'Reasoning effort' })}
          value={reasoningEffortLabel}
          onClick={() => setIsDialogOpen(true)}
        />
      )}

      <AppDialog
        open={isDialogOpen}
        onOpenChange={setIsDialogOpen}
        title={t('chat.aiModelsTooltip', { defaultValue: 'AI model' })}
        hideTitle
      >
        <Flex direction="column" style={{ height: '60vh' }}>
          <ModelSelectorPanel selectedModel={displayModel} onModelSelect={handleModelSelect} allowExtraOptions={false} />
        </Flex>
      </AppDialog>
    </Card>
  );
}
