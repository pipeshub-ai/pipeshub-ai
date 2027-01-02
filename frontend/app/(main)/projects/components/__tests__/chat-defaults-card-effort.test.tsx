/**
 * The project's "Chat defaults" card names the reasoning effort a chat will use. While an admin has turned the
 * effort choice off in Labs, a pick made earlier no longer applies, so the row shows the model's own effort.
 */
import React from 'react';
import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

vi.mock('@/chat/components/chat-panel/expansion-panels/model-selector/model-selector-panel', async (importActual) => ({
  ...(await importActual<typeof import('@/chat/components/chat-panel/expansion-panels/model-selector/model-selector-panel')>()),
  ModelSelectorPanel: () => null,
}));

import { ChatDefaultsCard } from '../chat-defaults-card';
import { useChatStore, ASSISTANT_CTX } from '@/chat/store';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';

const MODEL = {
  modelKey: 'm1',
  modelName: 'gpt-5',
  provider: 'openai',
  isReasoning: true,
  isMultimodal: false,
  isDefault: true,
  modelFriendlyName: 'GPT-5',
  defaultReasoningEffort: 'low',
};

function seed(pick: 'high' | null, model: Record<string, unknown> = MODEL) {
  useChatStore.getState().setAvailableModelsForCtx(ASSISTANT_CTX, [model] as never);
  useChatStore.setState((state) => ({
    settings: {
      ...state.settings,
      defaultModels: { ...state.settings.defaultModels, [ASSISTANT_CTX]: { modelKey: 'm1', modelName: 'gpt-5', modelFriendlyName: 'GPT-5' } },
      reasoningEffort: { ...state.settings.reasoningEffort, [ASSISTANT_CTX]: pick },
    },
  }));
}

const show = () =>
  render(
    <Theme>
      <ChatDefaultsCard />
    </Theme>,
  );

describe('ChatDefaultsCard reasoning effort row', () => {
  beforeEach(() => {
    useFeatureFlagsStore.setState(useFeatureFlagsStore.getInitialState(), true);
  });
  afterEach(cleanup);

  it('shows the effort a person picked while the choice is on', () => {
    seed('high');
    show();
    expect(screen.getByText('High')).toBeTruthy();
  });

  it('shows the model default, not the earlier pick, while the choice is off in Labs', () => {
    seed('high');
    useFeatureFlagsStore.setState({ flags: { ENABLE_REASONING_EFFORT_CHOICE: false } } as never);
    show();
    expect(screen.queryByText('High')).toBeNull();
    expect(screen.getByText(/Default \(Low\)/)).toBeTruthy();
  });

  it('names a self-hosted model with no effort of its own "Off" while the choice is off', () => {
    seed('high', { ...MODEL, locality: 'local', defaultReasoningEffort: undefined });
    useFeatureFlagsStore.setState({ flags: { ENABLE_REASONING_EFFORT_CHOICE: false } } as never);
    show();
    expect(screen.queryByText('High')).toBeNull();
    expect(screen.getByText('Off')).toBeTruthy();
  });
});
