/**
 * The onboarding AI mode step is shown only when the deployment offers private modes,
 * and it comes after the AI-model and embedding steps, whose local models it previews against.
 * The other steps never wait for that read, and a failed read is not taken as "not offered" for good.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { useAuthStore } from '@/config';
import { useUserStore, type UserProfile } from '@/lib/store/user-store';
import { DEFAULT_ONBOARDING_STEPS, onboardingStepsFor, useOnboardingStore } from '../store';

const replace = vi.fn();
const push = vi.fn();
const router = { replace, push };
let search = 'step=ai-mode';
vi.mock('next/navigation', () => ({
  useRouter: () => router,
  useSearchParams: () => new URLSearchParams(search),
}));

vi.mock('../api', () => ({
  getOnboardingStatus: () => Promise.resolve({ status: 'notConfigured' }),
  updateOnboardingStatus: () => Promise.resolve(),
}));
// The page reads the mode through the real cached hook; only the HTTP read is stubbed.
const getStatus = vi.hoisted(() => vi.fn());
const getAllModels = vi.hoisted(() => vi.fn());
vi.mock('@/app/(main)/workspace/ai-models/api', async (original) => ({
  AI_MODEL_KEYS: (await original<typeof import('@/app/(main)/workspace/ai-models/api')>()).AI_MODEL_KEYS,
  AiModeApi: { getStatus },
  AIModelsApi: { getAllModels },
}));

vi.mock('../components', () => ({
  OnboardingHeader: () => null,
  OnboardingBrandFooter: () => null,
  OnboardingSteps: ({ steps }: { steps: { id: string }[] }) => (
    <div data-testid="step-tabs">{steps.map((s) => s.id).join(',')}</div>
  ),
  StepAiModel: () => null,
  StepAiMode: () => <div data-testid="step-ai-mode" />,
  StepEmbeddingModel: () => null,
  StepStorage: () => null,
}));

import OnboardingPage from '../onboardingPage';
import { clearSessionCache } from '@/lib/api/session-cache';
import { revalidateSwrNamespace, SWR_NS } from '@/lib/api/swr-cache';

const offers = (privateModesAvailable: boolean) => ({ privateModesAvailable });

beforeEach(() => {
  replace.mockReset();
  push.mockReset();
  getStatus.mockReset();
  getAllModels.mockReset().mockResolvedValue({ status: 'success', models: {} });
  clearSessionCache();
  search = 'step=ai-mode';
  useAuthStore.setState({ isHydrated: true, isAuthenticated: true });
  useUserStore.setState({ profile: { userId: 'u1', fullName: 'U', isAdmin: true } as UserProfile });
  useOnboardingStore.getState().reset();
});
afterEach(cleanup);

describe('onboardingStepsFor', () => {
  it('leaves the steps unchanged when private modes are off', () => {
    expect(onboardingStepsFor(false)).toEqual(DEFAULT_ONBOARDING_STEPS);
  });

  it('adds an optional ai-mode step right after the AI-model and embedding steps', () => {
    const ids = onboardingStepsFor(true).map((step) => step.id);
    expect(ids).toEqual(['ai-model', 'embedding-model', 'ai-mode', 'storage']);
    expect(ids.indexOf('ai-mode')).toBeGreaterThan(ids.indexOf('ai-model'));
    expect(ids.indexOf('ai-mode')).toBeGreaterThan(ids.indexOf('embedding-model'));
    expect(onboardingStepsFor(true).find((step) => step.id === 'ai-mode')?.required).toBe(false);
  });
});

describe('OnboardingPage AI mode step', () => {
  it('shows the step when the deployment offers private modes', async () => {
    getStatus.mockResolvedValue(offers(true));
    render(<Theme><OnboardingPage /></Theme>);

    expect(await screen.findByTestId('step-ai-mode')).toBeTruthy();
    expect(screen.getByTestId('step-tabs').textContent).toBe('ai-model,embedding-model,ai-mode,storage');
    expect(replace).not.toHaveBeenCalled();
  });

  it('hides the step and leaves its URL when private modes are off', async () => {
    getStatus.mockResolvedValue(offers(false));
    render(<Theme><OnboardingPage /></Theme>);

    await waitFor(() => expect(replace).toHaveBeenCalledWith('/onboarding?step=ai-model'));
    expect(screen.queryByTestId('step-ai-mode')).toBeNull();
    expect(useOnboardingStore.getState().steps.map((step) => step.id)).not.toContain('ai-mode');
  });

  it('does not judge an AI mode URL before it knows the steps', async () => {
    let answer: (value: unknown) => void = () => undefined;
    getStatus.mockReturnValue(new Promise((resolve) => { answer = resolve; }));
    render(<Theme><OnboardingPage /></Theme>);

    await waitFor(() => expect(getStatus).toHaveBeenCalled());
    expect(replace).not.toHaveBeenCalled();
    // The loading screen, not an empty step whose Next and Previous do nothing.
    expect(screen.queryByTestId('step-tabs')).toBeNull();
    await act(async () => answer(offers(true)));
    expect(await screen.findByTestId('step-ai-mode')).toBeTruthy();
    expect(replace).not.toHaveBeenCalled();
  });

  it('draws the other steps while the optional read is still out', async () => {
    search = 'step=ai-model';
    getStatus.mockReturnValue(new Promise(() => undefined));
    render(<Theme><OnboardingPage /></Theme>);

    expect(await screen.findByTestId('step-tabs')).toBeTruthy();
    expect(screen.getByTestId('step-tabs').textContent).toBe('ai-model,embedding-model,storage');
    expect(replace).not.toHaveBeenCalled();
  });

  it('leaves the step out after a failed read, and adds it when a later read says it is offered', async () => {
    search = 'step=ai-model';
    getStatus.mockRejectedValueOnce(new Error('down')).mockResolvedValue(offers(true));
    render(<Theme><OnboardingPage /></Theme>);

    await waitFor(() => expect(getStatus).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId('step-tabs').textContent).toBe('ai-model,embedding-model,storage');

    // A model saved in an earlier step refreshes the model-config reads, this one included.
    await act(async () => revalidateSwrNamespace(SWR_NS.aiModelConfig));
    await waitFor(() => expect(screen.getByTestId('step-tabs').textContent).toBe('ai-model,embedding-model,ai-mode,storage'));
  });
});

describe('OnboardingPage reloaded on the storage step', () => {
  beforeEach(() => {
    search = 'step=storage';
    getStatus.mockResolvedValue(offers(false));
  });

  it('counts the saved models, so the setup can be finished', async () => {
    getAllModels.mockResolvedValue({ status: 'success', models: { llm: [{ modelKey: 'k1', provider: 'openAI' }] } });
    render(<Theme><OnboardingPage /></Theme>);

    await waitFor(() => expect(useOnboardingStore.getState().completedStepIds).toEqual(['ai-model']));
  });

  it('without a saved AI model the step stays open', async () => {
    render(<Theme><OnboardingPage /></Theme>);

    await waitFor(() => expect(getAllModels).toHaveBeenCalled());
    expect(await screen.findByTestId('step-tabs')).toBeTruthy();
    expect(useOnboardingStore.getState().completedStepIds).toEqual([]);
  });
});
