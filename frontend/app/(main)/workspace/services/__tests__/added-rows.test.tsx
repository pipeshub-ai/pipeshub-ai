/**
 * Services › added rows: a check added on the server's health extension point
 * that is not critical answers at GET /api/v1/health/services/extra, which an
 * admin alone may read. The Services page shows its row; the health store the
 * app's gates and banners read never asks for it, so it cannot block or warn
 * anyone. The backend is faked at the axios adapter.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, screen } from '@testing-library/react';
import { installMemoryStorage, jwtExpiringIn } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return {
    useAuthStore: auth.useAuthStore,
    captureSavedSession: auth.captureSavedSession,
    logoutAndRedirect: vi.fn(),
    serviceRowExtras: [
      (_t: unknown, app: Record<string, unknown> | null, reasons: Record<string, string>) =>
        app && 'sampleCheck' in app
          ? {
              key: 'sampleCheck',
              icon: 'info',
              label: 'Sample check',
              description: 'An added check',
              ...(reasons.sampleCheck === 'not_configured' ? { reason: 'Waiting for setup' } : {}),
            }
          : null,
    ],
  };
});
vi.mock('next/navigation', () => ({ useRouter: () => ({ replace: vi.fn() }) }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => null }));

const { en } = await import('@/lib/__tests__/test-i18n');
const { useAuthStore } = await import('@/lib/store/auth-store');
const { useUserStore } = await import('@/lib/store/user-store');
const { useServicesHealthStore } = await import('@/lib/store/services-health-store');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { installBrowserShims, renderInTheme } = await import('@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness');
const { default: ServicesPage } = await import('../page');

const text = en.workspace.services;
const healthy = {
  status: 200,
  data: { status: 'healthy', services: { query: 'healthy', connector: 'healthy', indexing: 'healthy', docling: 'healthy' } },
};
const extraUnhealthy = { status: 200, data: { services: { sampleCheck: 'unhealthy' } } };
const forbidden = { status: 403, data: { error: { code: 'HTTP_FORBIDDEN', message: 'Admins only' } } };

beforeEach(() => {
  installBrowserShims();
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

describe('Services › added rows', () => {
  it('shows an added check, with its state, when the admin-only answer carries it', async () => {
    fakeApi({
      'GET /api/v1/health': healthy,
      'GET /api/v1/health/services': healthy,
      'GET /api/v1/health/services/extra': extraUnhealthy,
    });
    renderInTheme(<ServicesPage />);
    const label = await screen.findByText('Sample check');
    expect(label.parentElement?.parentElement?.textContent).toContain(text.statusUnhealthy);
  });

  it('hands the row its reason code, so it can say why it is not ready', async () => {
    fakeApi({
      'GET /api/v1/health': healthy,
      'GET /api/v1/health/services': healthy,
      'GET /api/v1/health/services/extra': {
        status: 200,
        data: { services: { sampleCheck: 'unhealthy' }, reasons: { sampleCheck: 'not_configured' } },
      },
    });
    renderInTheme(<ServicesPage />);
    expect(await screen.findByText('Waiting for setup')).toBeTruthy();
  });

  it('shows no reason when the answer carries no code', async () => {
    fakeApi({
      'GET /api/v1/health': healthy,
      'GET /api/v1/health/services': healthy,
      'GET /api/v1/health/services/extra': extraUnhealthy,
    });
    renderInTheme(<ServicesPage />);
    await screen.findByText('Sample check');
    expect(screen.queryByText('Waiting for setup')).toBeNull();
  });

  it('shows no added row when the caller may not read the added checks', async () => {
    fakeApi({
      'GET /api/v1/health': healthy,
      'GET /api/v1/health/services': healthy,
      'GET /api/v1/health/services/extra': forbidden,
    });
    renderInTheme(<ServicesPage />);
    await screen.findByText(text.app.query.label);
    expect(screen.queryByText('Sample check')).toBeNull();
  });

  it('shows the main rows without waiting for the added checks', async () => {
    fakeApi({
      'GET /api/v1/health': healthy,
      'GET /api/v1/health/services': healthy,
      'GET /api/v1/health/services/extra': () => new Promise<never>(() => {}),
    });
    renderInTheme(<ServicesPage />);
    const label = await screen.findByText(text.app.query.label);
    expect(label.parentElement?.parentElement?.textContent).toContain(text.statusHealthy);
  });

  it('keeps an added check when the main services answer fails', async () => {
    fakeApi({
      'GET /api/v1/health': healthy,
      'GET /api/v1/health/services': { status: 500, data: { message: 'down' } },
      'GET /api/v1/health/services/extra': extraUnhealthy,
    });
    renderInTheme(<ServicesPage />);
    const label = await screen.findByText('Sample check');
    expect(label.parentElement?.parentElement?.textContent).toContain(text.statusUnhealthy);
  });

  it('leaves the health store the gates read healthy while an added check is unhealthy', async () => {
    const api = fakeApi({
      'GET /api/v1/health': { status: 200, data: { status: 'healthy', services: {} } },
      'GET /api/v1/health/services': healthy,
      'GET /api/v1/health/services/extra': extraUnhealthy,
    });
    await useServicesHealthStore.getState().checkHealth();
    useServicesHealthStore.getState().stopPolling();
    const state = useServicesHealthStore.getState();
    expect(state.healthy).toBe(true);
    expect(state.appServices).not.toHaveProperty('sampleCheck');
    expect(api.sent.map((r) => r.url)).not.toContain('/api/v1/health/services/extra');
  });
});
