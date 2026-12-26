/**
 * General settings › Save, refused by the server: the one toast on screen says
 * why (the server's reason and reference) under the page's own title, instead
 * of the page's fixed "try again" line replacing the API client's toast. The
 * backend is faked at the axios adapter, so the real `apiClient` runs.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import { installMemoryStorage, jwtExpiringIn } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();

const router = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn(), back: vi.fn(), refresh: vi.fn() }));
vi.mock('next/navigation', async (importOriginal) => ({
  ...(await importOriginal<typeof import('next/navigation')>()),
  useRouter: () => router,
}));
vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: 'en' } }),
}));
vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return {
    useAuthStore: auth.useAuthStore,
    logoutAndRedirect: vi.fn(),
    GeneralSettingsExtras: () => null,
    WorkspaceEditionSection: () => null,
    DeleteOrgSection: () => null,
    GeneralPageExtras: () => null,
    useGeneralPageSettings: (await import('../general-page-settings')).useNoGeneralPageSettings,
  };
});
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => <div>loading</div> }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('../../components', async (importActual) => ({
  ...(await importActual<typeof import('../../components')>()),
  AvatarUploadWidget: () => null,
}));

const { useAuthStore } = await import('@/lib/store/auth-store');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { clearSessionCache } = await import('@/lib/api/session-cache');
const { useToastStore } = await import('@/lib/store/toast-store');
const { useUserStore } = await import('@/lib/store/user-store');
const { installBrowserShims, renderInTheme } = await import('@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness');
const { useGeneralStore } = await import('../store');
const { default: GeneralPage } = await import('../page');

const ORG = {
  _id: 'o1',
  registeredName: 'Acme Inc',
  shortName: 'Acme',
  contactEmail: 'admin@acme.test',
  permanentAddress: { addressLine1: '1 Main St', city: 'Springfield', state: 'IL', postCode: '62701', country: 'US' },
};
const REASON = 'The registered name is already used by another organization';

const shown = () =>
  useToastStore
    .getState()
    .toasts.filter((t) => !t.isExiting)
    .map((t) => ({ variant: t.variant, title: t.title, description: t.description }));

describe('General settings: a refused save', () => {
  beforeEach(() => {
    installBrowserShims();
    clearSessionCache();
    useToastStore.getState().clearAll();
    useGeneralStore.getState().reset();
    useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { userId: 'u1', orgId: 'o1' }) });
    useUserStore.setState({
      isInitialized: true,
      profile: {
        userId: 'u1', firstName: null, lastName: null, fullName: 'Admin', email: 'a@acme.test',
        isAdmin: true, avatarUrl: null, hasLoggedIn: true, designation: null,
      },
    });
    URL.createObjectURL = vi.fn(() => 'blob:preview');
    URL.revokeObjectURL = vi.fn();
  });

  afterEach(() => cleanup());

  it("shows the server's reason and reference under the page's title, in one toast", async () => {
    fakeApi({
      'GET /api/v1/org': { status: 200, data: ORG },
      'GET /api/v1/org/logo': { status: 204, data: new Blob([]) },
      'PUT /api/v1/org/': {
        status: 409,
        data: { error: { code: 'HTTP_CONFLICT', message: REASON, requestId: 'req-7' } },
      },
    });
    renderInTheme(<GeneralPage />);
    await screen.findByDisplayValue('Acme Inc');
    useGeneralStore.getState().setField('displayName', 'Acme Labs');

    fireEvent.click(await screen.findByRole('button', { name: /save/i }));

    await waitFor(() =>
      expect(shown()).toEqual([
        {
          variant: 'error',
          title: 'workspace.general.toasts.saveError',
          description: `${REASON}. Reference: req-7`,
        },
      ]),
    );
  });
});
