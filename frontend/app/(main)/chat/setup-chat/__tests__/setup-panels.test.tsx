import React from 'react';
import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen, cleanup, act, fireEvent, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';

vi.mock('@/lib/store/toast-store', () => ({ toast: { success: vi.fn(), error: vi.fn() } }));
vi.mock('@/app/(main)/workspace/components/workspace-right-panel', () => ({
  WorkspaceRightPanel: ({ open, children }: { open: boolean; children: React.ReactNode }) =>
    open ? <div>{children}</div> : null,
}));
vi.mock('@/app/(main)/onboarding/components/step-storage', () => ({
  StepStorage: ({ onSuccess }: { onSuccess: () => void }) => <button onClick={onSuccess}>save storage</button>,
}));
vi.mock('@/app/(main)/workspace/mail/components/smtp-configure-panel', () => ({
  SmtpConfigurePanel: ({ open, initialConfig, onSaveSuccess }: { open: boolean; initialConfig: unknown; onSaveSuccess: () => void }) =>
    open ? <button onClick={onSaveSuccess}>{initialConfig ? 'save mail (loaded)' : 'save mail'}</button> : null,
}));
const api = vi.hoisted(() => ({ getSmtpConfig: vi.fn(), saveSmtpConfig: vi.fn() }));
vi.mock('@/app/(main)/workspace/mail/api', () => ({ SmtpApi: api }));
vi.mock('@/app/(main)/workspace/users/components', () => ({ InviteUsersSidebar: () => null }));

import { SetupPanels } from '../setup-panels';
import { SetupConversation } from '../setup-conversation';
import { useSetupChatStore } from '@/lib/store/setup-chat-store';

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useSetupChatStore.getState().openPanel(null);
});

describe('SetupPanels', () => {
  it('opens the storage form and, once saved, closes it and moves the chat on', () => {
    const onSaved = vi.fn();
    render(<SetupPanels mailDone={false} onSaved={onSaved} />);
    expect(screen.queryByText('save storage')).toBeNull();

    act(() => useSetupChatStore.getState().openPanel('storage'));
    fireEvent.click(screen.getByText('save storage'));

    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(useSetupChatStore.getState().panel).toBeNull();
  });

  it('loads the stored mail settings into the mail form, and an empty store still opens it', async () => {
    api.getSmtpConfig.mockResolvedValueOnce({ host: 'smtp.example.test' });
    const onSaved = vi.fn();
    const { unmount } = render(<SetupPanels mailDone onSaved={onSaved} />);
    act(() => useSetupChatStore.getState().openPanel('mail'));
    fireEvent.click(await screen.findByText('save mail (loaded)'));
    expect(onSaved).toHaveBeenCalledTimes(1);
    unmount();

    api.getSmtpConfig.mockRejectedValueOnce(new Error('none'));
    render(<SetupPanels mailDone={false} onSaved={onSaved} />);
    act(() => useSetupChatStore.getState().openPanel('mail'));
    await waitFor(() => expect(api.getSmtpConfig).toHaveBeenCalledTimes(2));
    expect(screen.getByText('save mail')).toBeTruthy();
  });

  it('closes an open panel when the chat page goes away', () => {
    const { unmount } = render(<SetupPanels mailDone={false} onSaved={vi.fn()} />);
    act(() => useSetupChatStore.getState().openPanel('storage'));
    unmount();
    expect(useSetupChatStore.getState().panel).toBeNull();
  });
});

describe('SetupConversation', () => {
  it('shows every line and closes from its button', () => {
    const onClose = vi.fn();
    render(
      <SetupConversation
        lines={[
          { id: 'hello', who: 'pipeshub', key: 'setupChat.lines.hello' },
          { id: 'mail-you', who: 'you', key: 'setupChat.notNow' },
        ]}
        onClose={onClose}
      />,
    );
    expect(screen.getByText(/Welcome to PipesHub/)).toBeTruthy();
    expect(screen.getByText('Not now')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Close setup' }));
    expect(onClose).toHaveBeenCalled();
  });
});
