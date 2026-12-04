/**
 * The onboarding AI mode step is shown only when the deployment offers private modes,
 * and it comes after the AI-model and embedding steps, whose local models it previews against.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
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

const getPrivateAiModesAvailable = vi.fn();
vi.mock('../api', () => ({
  getOnboardingStatus: () => Promise.resolve({ status: 'notConfigured' }),
  updateOnboardingStatus: () => Promise.resolve(),
  getPrivateAiModesAvailable: () => getPrivateAiModesAvailable(),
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

beforeEach(() => {
  replace.mockReset();
  push.mockReset();
  getPrivateAiModesAvailable.mockReset();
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
    getPrivateAiModesAvailable.mockResolvedValue(true);
    render(<Theme><OnboardingPage /></Theme>);

    expect(await screen.findByTestId('step-ai-mode')).toBeTruthy();
    expect(screen.getByTestId('step-tabs').textContent).toBe('ai-model,embedding-model,ai-mode,storage');
    expect(replace).not.toHaveBeenCalled();
  });

  it('hides the step and leaves its URL when private modes are off', async () => {
    getPrivateAiModesAvailable.mockResolvedValue(false);
    render(<Theme><OnboardingPage /></Theme>);

    await waitFor(() => expect(replace).toHaveBeenCalledWith('/onboarding?step=ai-model'));
    expect(screen.queryByTestId('step-ai-mode')).toBeNull();
    expect(useOnboardingStore.getState().steps.map((step) => step.id)).not.toContain('ai-mode');
  });

  it('does not judge the URL before it knows the steps', async () => {
    let answer: (value: boolean) => void = () => undefined;
    getPrivateAiModesAvailable.mockReturnValue(new Promise<boolean>((resolve) => { answer = resolve; }));
    render(<Theme><OnboardingPage /></Theme>);

    await waitFor(() => expect(getPrivateAiModesAvailable).toHaveBeenCalled());
    expect(replace).not.toHaveBeenCalled();
    answer(true);
    expect(await screen.findByTestId('step-ai-mode')).toBeTruthy();
    expect(replace).not.toHaveBeenCalled();
  });
});
