/**
 * Services › Check now: both health calls are quiet, so when the check itself
 * is refused the page's own toast is the only place the reason can show. It
 * must say the check failed and why, not that services are unhealthy. The
 * backend is faked at the axios adapter, so every error is the
 * `ProcessedError` the real `apiClient` rejects with.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import { installMemoryStorage, jwtExpiringIn } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: vi.fn(), serviceRowExtras: [] };
});
vi.mock('next/navigation', () => ({ useRouter: () => ({ replace: vi.fn() }) }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => null }));

const { en } = await import('@/lib/__tests__/test-i18n');
const { useAuthStore } = await import('@/lib/store/auth-store');
const { useUserStore } = await import('@/lib/store/user-store');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { useToastStore } = await import('@/lib/store/toast-store');
const { installBrowserShims, renderInTheme } = await import('@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness');
const { default: ServicesPage } = await import('../page');

const text = en.workspace.services;
const healthy = { status: 200, data: { status: 'healthy', services: {} } };
const shown = () =>
  useToastStore
    .getState()
    .toasts.filter((t) => !t.isExiting)
    .map((t) => ({ variant: t.variant, title: t.title, description: t.description }));

beforeEach(() => {
  installBrowserShims();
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

describe('Services › Check now', () => {
  it('says why the check was refused, instead of calling the services unhealthy', async () => {
    let refuse = false;
    fakeApi({
      'GET /api/v1/health': () =>
        refuse
          ? { status: 403, data: { error: { code: 'HTTP_FORBIDDEN', message: 'Only an instance admin can read service health', requestId: 'req-h1' } } }
          : healthy,
      'GET /api/v1/health/services': healthy,
    });
    renderInTheme(<ServicesPage />);
    const button = await screen.findByRole('button', { name: new RegExp(text.checkNow) });
    refuse = true;
    fireEvent.click(button);

    await waitFor(() =>
      expect(shown()).toEqual([
        {
          variant: 'error',
          title: text.fetchFailed,
          description: 'Only an instance admin can read service health. Reference: req-h1',
        },
      ]),
    );
  });

  it('says why when only the services check was refused', async () => {
    let refuse = false;
    fakeApi({
      'GET /api/v1/health': healthy,
      'GET /api/v1/health/services': () =>
        refuse
          ? { status: 403, data: { error: { code: 'HTTP_FORBIDDEN', message: 'Only an instance admin can read service health', requestId: 'req-h2' } } }
          : healthy,
    });
    renderInTheme(<ServicesPage />);
    const button = await screen.findByRole('button', { name: new RegExp(text.checkNow) });
    refuse = true;
    fireEvent.click(button);

    await waitFor(() =>
      expect(shown()).toEqual([
        {
          variant: 'error',
          title: text.fetchFailed,
          description: 'Only an instance admin can read service health. Reference: req-h2',
        },
      ]),
    );
  });
});
