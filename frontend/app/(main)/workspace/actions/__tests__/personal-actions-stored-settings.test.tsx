import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, screen, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { useUserStore } from '@/lib/store/user-store';
import { useToastStore } from '@/lib/store/toast-store';
import { isStoredSettingsErrorShownInline } from '@/lib/api/stored-settings-error';

const router = vi.hoisted(() => ({ replace: vi.fn(), push: vi.fn() }));
const toolsetsApi = vi.hoisted(() => ({
  getAllMyToolsets: vi.fn(),
  getRegistryToolsets: vi.fn(),
  getMyToolsets: vi.fn(),
  findMyToolsetByInstanceId: vi.fn(),
}));
vi.mock('next/navigation', () => ({ useRouter: () => router, useSearchParams: () => new URLSearchParams() }));
vi.mock('@/app/(main)/toolsets/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/app/(main)/toolsets/api')>()),
  ToolsetsApi: toolsetsApi,
}));
vi.mock('@/app/(main)/workspace/api-toolsets/components', () => ({ ApiActionsSection: () => null }));
vi.mock('@/app/components/ui/service-gate', () => ({
  ServiceGate: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => null }));
vi.mock('@/lib/hooks/use-frontend-public-url', () => ({ useFrontendPublicUrl: () => 'https://ph.example.com' }));

import PersonalActionsPage from '../personal/page';

/** What the API client hands a page for a 503 CONFIG_UNREADABLE. */
const unreadable = () => ({
  type: 'SERVER_ERROR',
  message: 'x',
  statusCode: 503,
  originalError: { response: { status: 503, data: { error: { code: 'CONFIG_UNREADABLE' } } } },
});

beforeEach(() => {
  installBrowserShims();
  useFeatureFlagsStore.setState({ flags: { ENABLE_ACTIONS: true }, loaded: true } as never);
  useUserStore.setState({ isInitialized: true, profile: { userId: 'u-m', isAdmin: false } } as never);
  useToastStore.setState({ toasts: [] } as never);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('the personal actions page, when stored actions cannot be read', () => {
  it('tells a member, in one note, to ask an admin, with no toast and no "no actions match" empty state', async () => {
    const failure = unreadable();
    toolsetsApi.getAllMyToolsets.mockRejectedValue(failure);
    renderInTheme(<PersonalActionsPage />);

    const banner = await screen.findByTestId('stored-settings-banner');
    expect(banner.textContent).toContain('Ask your admin');
    expect(screen.queryByText('No actions match your filters.')).toBeNull();
    expect(isStoredSettingsErrorShownInline(failure)).toBe(true);
    expect(useToastStore.getState().toasts).toEqual([]);
  });

  it('still toasts any other load failure', async () => {
    toolsetsApi.getAllMyToolsets.mockRejectedValue(new Error('boom'));
    renderInTheme(<PersonalActionsPage />);

    await waitFor(() => expect(useToastStore.getState().toasts.length).toBe(1));
    expect(screen.queryByTestId('stored-settings-banner')).toBeNull();
  });
});
