import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

const api = vi.hoisted(() => ({
  getConfig: vi.fn(),
  updateSettings: vi.fn(),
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
import { refusal } from '../../__tests__/refusal';

const CONFLICT =
  'Someone else changed the web search settings at the same time, so your change was not saved. Reload the page and save again.';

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
  api.getConfig.mockResolvedValue({
    providers: [],
    configured: false,
    settings: { includeImages: false, maxImages: 3 },
    inherited: false,
  });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useUserStore.setState({ isInitialized: false, profile: null });
});

describe('Web search page: a refused settings save', () => {
  it("says why under the page's title (a ProcessedError is not an Error)", async () => {
    api.updateSettings.mockRejectedValue(refusal(409, CONFLICT));
    render(
      <Theme>
        <WebSearchPage />
      </Theme>,
    );
    const toggle = await screen.findByRole('switch', { name: /send images/i });
    await waitFor(() => expect((toggle as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(toggle);

    await waitFor(() =>
      expect(
        useToastStore
          .getState()
          .toasts.filter((t) => !t.isExiting)
          .map((t) => [t.variant, t.title, t.description]),
      ).toEqual([['error', 'Failed to update setting', `${CONFLICT} Reference: req-e9e`]]),
    );
  });
});
