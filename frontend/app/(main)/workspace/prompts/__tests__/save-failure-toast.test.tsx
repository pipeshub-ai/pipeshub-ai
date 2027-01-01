/**
 * Prompts › Save, refused by the server: one toast, with the page's title, the
 * server's reason and reference, and Try again. The backend is faked at the
 * axios adapter, so the real `apiClient` raises its own toast here too.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { installMemoryStorage, jwtExpiringIn } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();

const router = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn() }));
vi.mock('next/navigation', async (importOriginal) => ({
  ...(await importOriginal<typeof import('next/navigation')>()),
  useRouter: () => router,
}));
vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: vi.fn() };
});
vi.mock('@/app/components/ui/service-gate', () => ({
  ServiceGate: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => null }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/theme-provider', () => ({ useThemeAppearance: () => ({ appearance: 'light' }) }));
vi.mock('@/lib/hooks/use-is-mobile', async (actual) => ({ ...(await actual<object>()), useIsMobile: () => false }));

const { useAuthStore } = await import('@/lib/store/auth-store');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { useToastStore } = await import('@/lib/store/toast-store');
const { useUserStore } = await import('@/lib/store/user-store');
const { clearRecentErrors, getRecentErrors, installRecentErrorRecorder } = await import('@/lib/support/recent-errors');
const { ToastContainer } = await import('@/app/components/feedback/toast-container');
const { default: PromptsPage } = await import('../page');

const URL_PATH = '/api/v1/configurationManager/prompts/system';
const LOADED = {
  status: 200,
  data: { customSystemPrompt: '', customSystemPromptWebSearch: '', customSystemPromptAgent: '' },
};
const refused = (status: number, code: string, message: string) => ({
  status,
  data: { error: { code, message, requestId: 'req-7' } },
});
const FORBIDDEN = refused(403, 'HTTP_FORBIDDEN', 'Admin access required');

const shown = () => useToastStore.getState().toasts.filter((t) => !t.isExiting);

/** Lets a toast the API client puts off by a tick come up. */
const settle = () => act(() => new Promise<void>((resolve) => setTimeout(resolve, 20)));

async function editAndSave() {
  render(
    <Theme>
      <PromptsPage />
    </Theme>,
  );
  fireEvent.change((await screen.findAllByRole('textbox'))[0], { target: { value: 'Answer briefly.' } });
  fireEvent.click(await screen.findByRole('button', { name: 'Save' }));
  await waitFor(() => expect(shown().length).toBeGreaterThan(0));
  await settle();
}

describe('Prompts: a refused save', () => {
  beforeEach(() => {
    installRecentErrorRecorder();
    clearRecentErrors();
    useToastStore.getState().clearAll();
    useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { userId: 'u1', orgId: 'o1' }) });
    useUserStore.setState({
      isInitialized: true,
      profile: {
        userId: 'u1',
        firstName: null,
        lastName: null,
        fullName: null,
        email: null,
        isAdmin: true,
        avatarUrl: null,
        hasLoggedIn: true,
      },
    });
  });

  afterEach(() => {
    cleanup();
    useUserStore.setState({ isInitialized: false, profile: null });
  });

  it.each([
    ['without permission', FORBIDDEN, 'Admin access required. Reference: req-7'],
    [
      'because the stored prompts changed meanwhile',
      refused(409, 'CONFIG_CONFLICT', 'Someone else changed the prompts. Reload the page and save again.'),
      'Someone else changed the prompts. Reload the page and save again. Reference: req-7',
    ],
  ])('%s: one toast says why and offers Try again', async (_case, reply, description) => {
    fakeApi({ [`GET ${URL_PATH}`]: LOADED, [`PUT ${URL_PATH}`]: reply });
    await editAndSave();

    expect(shown()).toHaveLength(1);
    expect(shown()[0]).toMatchObject({
      variant: 'error',
      title: 'Failed to save prompt',
      description,
      action: { label: 'Try again' },
    });
  });

  it('is still kept among the recent errors for support', async () => {
    fakeApi({ [`GET ${URL_PATH}`]: LOADED, [`PUT ${URL_PATH}`]: FORBIDDEN });
    await editAndSave();

    expect(getRecentErrors()).toMatchObject([{ method: 'PUT', path: URL_PATH, status: 403, requestId: 'req-7' }]);
  });

  it('Try again closes the error and sends the save again, and its success is the one toast left', async () => {
    const api = fakeApi({ [`GET ${URL_PATH}`]: LOADED, [`PUT ${URL_PATH}`]: [FORBIDDEN, { status: 200 }] });
    render(<ToastContainer />);
    await editAndSave();

    // The real button: pressing it is what closes the error. A success does not, as a request to a settings address
    // is never matched to an earlier one (see `requestKeyOf`).
    fireEvent.click(await screen.findByRole('button', { name: 'Try again' }));

    await waitFor(() => expect(shown().map((t) => t.variant)).toEqual(['success']));
    expect(api.count(`PUT ${URL_PATH}`)).toBe(2);
  });
});
