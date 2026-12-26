/** The model picker asks which models are limited only where the server serves that answer. */
import React from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { ChatApi } from '@/chat/api';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';

const MODELS = vi.hoisted(() => [
  { modelType: 'llm', provider: 'openAI', modelName: 'gpt-5', modelKey: 'm1', isMultimodal: false, isReasoning: false, isDefault: true, modelFriendlyName: 'GPT-5' },
]);
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('@/chat/utils/fetch-models-for-context', () => ({
  fetchModelsForContext: vi.fn(() => Promise.resolve(MODELS)),
  OrgModelsFetchError: class extends Error {},
}));

import { ASSISTANT_CTX, useChatStore } from '@/chat/store';
import { ModelSelectorPanel } from '../chat-panel/expansion-panels/model-selector/model-selector-panel';

const ORG_OFF = { useHarness: false, harnessMajor: 1, reason: 'org_disabled', resumeInFlightRuns: false, harnessOn: false };
const PAUSED = { useHarness: false, harnessMajor: 1, reason: 'kill_switch', resumeInFlightRuns: false, harnessOn: true };

const open = async () => {
  render(<Theme><ModelSelectorPanel selectedModel={null} onModelSelect={vi.fn()} /></Theme>);
  await screen.findByText('GPT-5');
};

describe('model picker: which models are limited', () => {
  const ask = vi.spyOn(ChatApi, 'fetchUnavailableModels');
  beforeEach(() => {
    ask.mockReset().mockResolvedValue({ group: new Set(), reasons: new Map() });
    useChatStore.setState((s) => ({
      settings: { ...s.settings, availableModels: { ...s.settings.availableModels, [ASSISTANT_CTX]: { models: MODELS, fetchedAt: Date.now() } } },
    }));
  });

  it.each([
    ['the server has the harness off', { flags: {}, readFailed: false, agentHarness: null }],
    ['the org has its switch off', { flags: {}, readFailed: false, agentHarness: ORG_OFF }],
  ])('is not asked when %s', async (_name, state) => {
    useFeatureFlagsStore.setState(state);
    await open();
    expect(ask).not.toHaveBeenCalled();
  });

  it.each([
    ['the harness is on for the org but paused', { flags: {}, readFailed: false, agentHarness: PAUSED }],
    ['the flags are not loaded yet', { flags: null, readFailed: false, agentHarness: null }],
    ['the flags could not be read', { flags: {}, readFailed: true, agentHarness: null }],
  ])('is asked when %s', async (_name, state) => {
    useFeatureFlagsStore.setState(state);
    await open();
    expect(ask).toHaveBeenCalledTimes(1);
  });
});
