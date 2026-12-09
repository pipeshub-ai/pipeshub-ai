import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

const api = vi.hoisted(() => ({
  getConfig: vi.fn(),
  updateSettings: vi.fn(),
  setEnabled: vi.fn(),
  getProviders: vi.fn(),
  setDefaultProvider: vi.fn(),
  getProviderUsage: vi.fn(),
  deleteProvider: vi.fn(),
}));
vi.mock('../api', () => ({ WebSearchApi: api }));
vi.mock('next/navigation', () => ({ useRouter: () => ({ replace: vi.fn(), push: vi.fn() }) }));
vi.mock('@/app/components/ui/service-gate', () => ({
  ServiceGate: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => null }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

import WebSearchPage from '../page';
import { useUserStore } from '@/lib/store/user-store';
import { useToastStore } from '@/lib/store/toast-store';

const serper = { providerKey: 'k1', provider: 'serper', configuration: {}, isDefault: true };
// What the server sends: `configured` is false while the switch is off, even with a default provider.
const config = (enabled: boolean) => ({
  providers: [serper],
  configured: enabled,
  enabled,
  settings: { includeImages: false, maxImages: 3 },
  inherited: false,
});

const NOT_SET_UP = /isn't set up yet/;
const OFF_NOTICE = /Web search is off/;

async function renderPage() {
  render(
    <Theme>
      <WebSearchPage />
    </Theme>,
  );
  const toggle = (await screen.findByRole('switch', { name: /enable web search/i })) as HTMLButtonElement;
  await waitFor(() => expect(toggle.disabled).toBe(false));
  return toggle;
}

beforeEach(() => {
  useToastStore.getState().clearAll();
  useUserStore.setState({
    isInitialized: true,
    profile: {
      userId: 'u-1',
      firstName: null,
      lastName: null,
      fullName: null,
      email: null,
      isAdmin: true,
      avatarUrl: null,
      hasLoggedIn: true,
    },
  });
  api.getConfig.mockResolvedValue(config(false));
  api.setEnabled.mockResolvedValue(undefined);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useUserStore.setState({ isInitialized: false, profile: null });
});

describe('Web search page: the enable switch', () => {
  it('shows web search as off, without the "not set up" notice, while the providers stay stored', async () => {
    const toggle = await renderPage();

    expect(toggle.getAttribute('aria-checked')).toBe('false');
    expect(screen.queryByText(NOT_SET_UP)).toBeNull();
    // The page must not look the same as when it is on: it says the providers are saved but unused.
    expect(screen.getByText(OFF_NOTICE)).toBeTruthy();
  });

  it('has no off notice while web search is on', async () => {
    api.getConfig.mockResolvedValue(config(true));
    const toggle = await renderPage();

    expect(toggle.getAttribute('aria-checked')).toBe('true');
    expect(screen.queryByText(OFF_NOTICE)).toBeNull();
  });

  it('turning it on sends only the flag and reads the config again, so the "not set up" notice does not appear', async () => {
    api.getConfig.mockResolvedValueOnce(config(false)).mockResolvedValue(config(true));
    const toggle = await renderPage();

    fireEvent.click(toggle);

    await waitFor(() => expect(api.setEnabled).toHaveBeenCalledWith(true));
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'));
    await waitFor(() => expect(api.getConfig).toHaveBeenCalledTimes(2));
    expect(screen.queryByText(NOT_SET_UP)).toBeNull();
    expect(screen.queryByText(OFF_NOTICE)).toBeNull();
    expect(api.updateSettings).not.toHaveBeenCalled();
  });

  it('does not keep the "not set up" notice when the read after turning it on fails', async () => {
    api.getConfig.mockResolvedValueOnce(config(false)).mockRejectedValue(new Error('down'));
    const toggle = await renderPage();

    fireEvent.click(toggle);

    await waitFor(() => expect(api.getConfig).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'));
    expect(screen.queryByText(NOT_SET_UP)).toBeNull();
  });

  it('ignores a read that began before the switch was changed and answers after it', async () => {
    let answerStale!: (value: ReturnType<typeof config>) => void;
    api.getConfig
      .mockResolvedValueOnce(config(true))
      .mockReturnValueOnce(new Promise((resolve) => { answerStale = resolve; }))
      .mockResolvedValue(config(false));
    api.setDefaultProvider.mockResolvedValue({});
    const toggle = await renderPage();

    // A provider action reads the config; the admin turns web search off before that read answers.
    fireEvent.click(screen.getAllByRole('button', { name: /set as default/i })[0]);
    await waitFor(() => expect(api.getConfig).toHaveBeenCalledTimes(2));
    fireEvent.click(toggle);
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('false'));
    expect(screen.getByText(OFF_NOTICE)).toBeTruthy();

    await act(async () => {
      answerStale(config(true));
    });

    expect(toggle.getAttribute('aria-checked')).toBe('false');
    expect(screen.getByText(OFF_NOTICE)).toBeTruthy();
  });

  it('a refused switch says so and leaves the switch where it was', async () => {
    api.setEnabled.mockRejectedValue(new Error('Only admins can change this'));
    const toggle = await renderPage();

    fireEvent.click(toggle);

    await waitFor(() =>
      expect(
        useToastStore
          .getState()
          .toasts.filter((t) => !t.isExiting)
          .map((t) => [t.variant, t.title]),
      ).toEqual([['error', 'Failed to update setting']]),
    );
    expect(toggle.getAttribute('aria-checked')).toBe('false');
  });
});
