import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/i18n';

const push = vi.fn();
vi.mock('next/navigation', () => ({ useRouter: () => ({ push }) }));
const openAdd = vi.hoisted(() => vi.fn());
vi.mock('@/app/(main)/workspace/ai-models/hooks/use-ai-models-manager', () => ({
  useAiModelsManager: ({ registryCapability }: { registryCapability: string }) => ({
    providers:
      registryCapability === 'embedding'
        ? [{ providerId: 'default', name: 'Default' }, { providerId: 'openAI', name: 'OpenAI' }]
        : [{ providerId: 'anthropic', name: 'Anthropic' }],
    loadingProviders: false,
    openAdd,
    dialogs: null,
  }),
}));

import { SetupStepCard } from '../setup-step-card';
import { useSetupRequiredStore } from '@/lib/store/setup-required-store';
import { useUsersStore } from '@/app/(main)/workspace/users/store';
import type { SetupStepId } from '@/app/(main)/components/setup-list/setup-status';

const onSkip = vi.fn();
const card = (step: SetupStepId, mailDone = true) =>
  render(
    <Theme>
      <SetupStepCard step={step} mailDone={mailDone} onSkip={onSkip} onSaved={() => undefined} />
    </Theme>,
  );

beforeEach(() => {
  push.mockReset();
  openAdd.mockReset();
  onSkip.mockReset();
  useSetupRequiredStore.setState({ missing: [], held: null, composers: 0 });
  useSetupRequiredStore.setState({ panel: null });
  useUsersStore.getState().closeInvitePanel();
});
afterEach(() => cleanup());

describe('SetupStepCard', () => {
  it('opens the add-model form for the provider picked', () => {
    card('model');
    fireEvent.click(screen.getByRole('button', { name: 'Anthropic' }));
    expect(openAdd).toHaveBeenCalledWith({ providerId: 'anthropic', name: 'Anthropic' }, 'text_generation');
    // A model is needed: it cannot be put off.
    expect(screen.queryByRole('button', { name: 'Not now' })).toBeNull();
  });

  it('offers the system-provided embedding model', () => {
    card('embeddings');
    fireEvent.click(screen.getByRole('button', { name: 'Default (system provided)' }));
    expect(openAdd).toHaveBeenCalledWith(expect.objectContaining({ providerId: 'default' }), 'embedding');
  });

  it('opens the storage and mail forms as panels', () => {
    card('storage');
    fireEvent.click(screen.getByRole('button', { name: 'Amazon S3' }));
    expect(useSetupRequiredStore.getState().panel).toBe('storage');
    cleanup();
    useSetupRequiredStore.setState({ panel: null });
    card('mail');
    fireEvent.click(screen.getByRole('button', { name: 'Set up email' }));
    expect(useSetupRequiredStore.getState().panel).toBe('smtp');
  });

  it('sends an app to Connectors and opens the invite form', () => {
    card('app');
    fireEvent.click(screen.getByRole('button', { name: 'Choose an app' }));
    expect(push).toHaveBeenCalledWith('/workspace/connectors/team');
    cleanup();
    card('invite');
    fireEvent.click(screen.getByRole('button', { name: 'Invite people' }));
    expect(useUsersStore.getState().isInvitePanelOpen).toBe(true);
  });

  it('picks a row by its number, but not while something is being typed', () => {
    card('model');
    const field = document.body.appendChild(document.createElement('textarea'));
    fireEvent.keyDown(field, { key: '1' });
    expect(openAdd).not.toHaveBeenCalled();
    field.remove();
    fireEvent.keyDown(document.body, { key: '1' });
    expect(openAdd).toHaveBeenCalledWith({ providerId: 'anthropic', name: 'Anthropic' }, 'text_generation');
  });

  it('"Not now" puts the step off', () => {
    card('mail');
    fireEvent.click(screen.getByRole('button', { name: 'Not now' }));
    expect(onSkip).toHaveBeenCalledWith('mail');
  });

  it('says invites wait for email while it is off', () => {
    card('invite', false);
    expect(screen.getByText("Email isn't on yet, so invites can't be sent until it is.")).toBeTruthy();
  });

  it('steps aside while the setup-required card is up', () => {
    useSetupRequiredStore.setState({ missing: ['llm'] });
    card('model');
    expect(screen.queryByRole('group')).toBeNull();
  });
});

describe('a step this admin cannot do', () => {
  it('says who can, offers no provider, and can be put off', () => {
    render(
      <Theme>
        <SetupStepCard step="embeddings" mailDone locked onSkip={onSkip} onSaved={() => undefined} />
      </Theme>,
    );
    expect(screen.getByText("Embedding model isn't set up")).toBeTruthy();
    expect(screen.queryByText('OpenAI')).toBeNull();
    fireEvent.keyDown(window, { key: '1' });
    expect(openAdd).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Not now' }));
    expect(onSkip).toHaveBeenCalledWith('embeddings');
  });
});
