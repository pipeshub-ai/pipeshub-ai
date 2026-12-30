import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { CONFIG_SECRET_PLACEHOLDER } from '@/lib/constants/config-secret-placeholder';

vi.mock('@/app/(main)/workspace/components/workspace-right-panel', () => ({
  WorkspaceRightPanel: ({ children, onPrimaryClick }: { children: React.ReactNode; onPrimaryClick: () => void }) => (
    <div>
      {children}
      <button onClick={onPrimaryClick}>Save</button>
    </div>
  ),
}));
vi.mock('@/lib/hooks/use-secret-reveal-available', () => ({
  useSecretRevealAvailable: () => false,
  useRevealScope: () => () => () => true,
}));
vi.mock('../api', () => ({ SmtpApi: { revealSmtpConfig: vi.fn() } }));

import { SmtpConfigurePanel } from '../components/smtp-configure-panel';
import type { SmtpConfig } from '../types';

const MASKED = {
  host: CONFIG_SECRET_PLACEHOLDER,
  port: 587,
  username: CONFIG_SECRET_PLACEHOLDER,
  password: CONFIG_SECRET_PLACEHOLDER,
  fromEmail: CONFIG_SECRET_PLACEHOLDER,
};

function renderPanel(fromEmail: string, stored: Partial<SmtpConfig> = {}, beforeSave?: () => void) {
  const onSave = vi.fn().mockResolvedValue(undefined);
  render(
    <Theme>
      <SmtpConfigurePanel
        open
        onClose={vi.fn()}
        onSaveSuccess={vi.fn()}
        initialConfig={{ ...MASKED, fromEmail, ...stored }}
        onSave={onSave}
      />
    </Theme>,
  );
  beforeSave?.();
  fireEvent.click(screen.getByRole('button', { name: 'Save' }));
  return onSave;
}

afterEach(cleanup);

describe('SMTP settings whose stored values are hidden', () => {
  it('saves them back as they are', async () => {
    const onSave = renderPanel(CONFIG_SECRET_PLACEHOLDER);
    await waitFor(() => expect(onSave).toHaveBeenCalledWith({ ...MASKED, allowUnencrypted: false }));
  });

  it('still refuses a from address that is not an email address', async () => {
    const onSave = renderPanel('not-an-address');
    await waitFor(() => expect(screen.getByText(/valid email/i)).toBeTruthy());
    expect(onSave).not.toHaveBeenCalled();
  });
});

describe('allowing an unencrypted SMTP connection', () => {
  const allow = () => screen.queryByRole('switch');

  it('is sent once the admin turns it on', async () => {
    const onSave = renderPanel(CONFIG_SECRET_PLACEHOLDER, {}, () => fireEvent.click(allow()!));
    await waitFor(() => expect(onSave).toHaveBeenCalledWith({ ...MASKED, allowUnencrypted: true }));
  });

  it('is kept by a later save', async () => {
    const onSave = renderPanel(CONFIG_SECRET_PLACEHOLDER, { allowUnencrypted: true });
    await waitFor(() => expect(onSave).toHaveBeenCalledWith({ ...MASKED, allowUnencrypted: true }));
  });

  it('is not taken over from the parent organization', async () => {
    const onSave = renderPanel(CONFIG_SECRET_PLACEHOLDER, { allowUnencrypted: true, inherited: true });
    await waitFor(() => expect(onSave).toHaveBeenCalledWith({ ...MASKED, allowUnencrypted: false }));
  });

  it('is not offered on port 465, which is always encrypted', async () => {
    const onSave = renderPanel(CONFIG_SECRET_PLACEHOLDER, { port: 465, allowUnencrypted: true });
    expect(allow()).toBeNull();
    await waitFor(() => expect(onSave).toHaveBeenCalledWith({ ...MASKED, port: 465, allowUnencrypted: false }));
  });

  it('says so when the settings were saved before the choice existed, and only then', () => {
    const note = () => screen.queryByRole('note');
    renderPanel(CONFIG_SECRET_PLACEHOLDER);
    expect(note()).toBeTruthy();
    for (const stored of [{ allowUnencrypted: false }, { allowUnencrypted: true }, { port: 465 }, { inherited: true }]) {
      cleanup();
      renderPanel(CONFIG_SECRET_PLACEHOLDER, stored);
      expect(note(), JSON.stringify(stored)).toBeNull();
    }
  });
});
