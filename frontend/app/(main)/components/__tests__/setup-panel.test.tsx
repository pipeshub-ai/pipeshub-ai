import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/i18n';
import { SetupPanel } from '../setup-panel';
import { useSetupRequiredStore } from '@/lib/store/setup-required-store';

vi.mock('@/app/(main)/onboarding/components/step-storage', () => ({ StepStorage: () => <p>storage form</p> }));
vi.mock('@/app/(main)/components/setup-list/setup-status', () => ({
  SETUP_STATUS_KEY: 'setup-list/status',
  readSetupDone: async () => ({ model: false, embeddings: false, storage: false, mail: false }),
}));

const push = vi.fn();
vi.mock('next/navigation', () => ({ useRouter: () => ({ push }) }));
vi.mock('@/app/(main)/workspace/mail/api', () => ({
  SmtpApi: { getSmtpConfig: async () => ({ enabled: false }), saveSmtpConfig: vi.fn() },
}));
vi.mock('@/app/(main)/workspace/mail/components/smtp-configure-panel', () => ({
  SmtpConfigurePanel: ({ onSaveSuccess }: { onSaveSuccess: () => void }) => <button onClick={onSaveSuccess}>save mail</button>,
}));

afterEach(() => {
  cleanup();
  useSetupRequiredStore.getState().openPanel(null);
});

describe('SetupPanel', () => {
  it('takes the admin to the mail page after saving while email is turned off', async () => {
    useSetupRequiredStore.getState().openPanel('smtp');
    render(
      <Theme>
        <SetupPanel />
      </Theme>,
    );
    fireEvent.click(await screen.findByText('save mail'));
    expect(push).toHaveBeenCalledWith('/workspace/mail');
    expect(useSetupRequiredStore.getState().missing).toEqual(['smtp']);
    useSetupRequiredStore.getState().dismiss();
  });

  it('shows the asked form in a dialog and closes on Escape', () => {
    useSetupRequiredStore.getState().openPanel('storage');
    render(
      <Theme>
        <SetupPanel />
      </Theme>,
    );
    expect(screen.getByRole('dialog').textContent).toContain('storage form');
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
    expect(useSetupRequiredStore.getState().panel).toBeNull();
  });
});
