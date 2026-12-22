import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

const api = vi.hoisted(() => ({ getSmtpConfig: vi.fn(), saveSmtpConfig: vi.fn() }));
const panel = vi.hoisted(() => ({ props: null as null | Record<string, any> }));
vi.mock('../api', () => ({ SmtpApi: api }));
vi.mock('@/lib/store/toast-store', () => ({ useToastStore: (select: (s: unknown) => unknown) => select({ addToast: vi.fn() }) }));
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn(), replace: vi.fn() }) }));
vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (select: (s: unknown) => unknown) => select({}),
  selectIsAdmin: () => true,
  selectIsProfileInitialized: () => true,
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => null }));
vi.mock('@/app/(main)/workspace/components/settings-page-container', () => ({
  SettingsPageContainer: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
}));
vi.mock('../components/smtp-configure-panel', () => ({
  SmtpConfigurePanel: (props: Record<string, any>) => {
    panel.props = props;
    return props.open ? <div data-testid="panel" data-configured={String(props.isConfigured)} data-initial={String(props.initialConfig)} /> : null;
  },
}));

import MailPage from '../page';

const unreadable = {
  type: 'SERVER_ERROR',
  statusCode: 503,
  originalError: { response: { status: 503, data: { error: { code: 'CONFIG_UNREADABLE' } } } },
};
const FORM = { host: 'h', port: 587, fromEmail: 'a@b.c', username: '', password: 'pw' };
const page = () => render(<Theme><MailPage /></Theme>);

beforeEach(() => {
  globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} } as unknown as typeof ResizeObserver;
});
afterEach(() => {
  cleanup();
  api.getSmtpConfig.mockReset();
  api.saveSmtpConfig.mockReset();
  panel.props = null;
});

describe('SMTP page: explicit replace of stored settings that cannot be read', () => {
  it('offers "Replace stored settings", which opens the form empty', async () => {
    api.getSmtpConfig.mockRejectedValue(unreadable);
    page();
    await screen.findByTestId('stored-settings-banner');
    expect(screen.queryByTestId('panel')).toBeNull();

    fireEvent.click(screen.getByTestId('stored-settings-replace'));

    const open = await screen.findByTestId('panel');
    expect(open.getAttribute('data-initial')).toBe('null'); // no stored value is shown or kept
    expect(open.getAttribute('data-configured')).toBe('false');
  });

  it('sends the save of that form with replaceUnreadable, and a normal save without it', async () => {
    api.getSmtpConfig.mockRejectedValue(unreadable);
    api.saveSmtpConfig.mockResolvedValue(undefined);
    page();
    fireEvent.click(await screen.findByTestId('stored-settings-replace'));
    await screen.findByTestId('panel');

    api.getSmtpConfig.mockResolvedValue({ host: 'h', fromEmail: 'a@b.c' });
    await panel.props!.onSave(FORM);
    expect(api.saveSmtpConfig).toHaveBeenLastCalledWith(FORM, { replaceUnreadable: true });

    await panel.props!.onSaveSuccess();
    await waitFor(() => expect(screen.queryByTestId('stored-settings-banner')).toBeNull());
    await panel.props!.onSave(FORM);
    expect(api.saveSmtpConfig).toHaveBeenLastCalledWith(FORM, { replaceUnreadable: false });
  });

  it('does not offer the action when the settings are readable', async () => {
    api.getSmtpConfig.mockResolvedValue({ host: 'h', fromEmail: 'a@b.c' });
    page();
    await waitFor(() => expect(api.getSmtpConfig).toHaveBeenCalled());
    expect(screen.queryByTestId('stored-settings-replace')).toBeNull();
  });
});
