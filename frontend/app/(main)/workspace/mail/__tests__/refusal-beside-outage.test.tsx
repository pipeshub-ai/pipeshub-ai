/**
 * A change that is refused while the outage notice is up says why at once. The page, the health gate that raises the
 * outage notice, the toast store and the toast container are the real ones.
 */
import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { render, screen, cleanup, fireEvent, waitFor, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

const router = { replace: vi.fn(), push: vi.fn(), refresh: vi.fn() };
vi.mock('next/navigation', () => ({ useRouter: () => router }));
vi.mock('@/lib/store/user-store', () => {
  const state = { isAdmin: true, isProfileInitialized: true };
  return {
    useUserStore: (selector: (s: typeof state) => unknown) => selector(state),
    selectIsAdmin: (s: typeof state) => s.isAdmin,
    selectIsProfileInitialized: (s: typeof state) => s.isProfileInitialized,
  };
});
vi.mock('@/config', () => ({
  useShouldPollServiceHealth: () => false,
  logoutAndRedirect: vi.fn(),
  logoutFromWorkspaceMenu: vi.fn(),
}));
const flags = { fetchFlags: vi.fn() };
vi.mock('@/lib/store/feature-flags-store', () => ({
  useFeatureFlagsStore: (selector: (s: typeof flags) => unknown) => selector(flags),
}));
vi.mock('@/app/components/theme-provider', () => ({ useThemeAppearance: () => ({ appearance: 'light' }) }));
vi.mock('@/lib/hooks/use-is-mobile', async (actual) => ({ ...(await actual<object>()), useIsMobile: () => false }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => null }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('../components/smtp-configure-panel', () => ({ SmtpConfigurePanel: () => null }));

const api = vi.hoisted(() => ({
  getSmtpConfig: vi.fn(),
  saveSmtpConfig: vi.fn(),
  deleteSmtpConfig: vi.fn(),
  setSmtpEnabled: vi.fn(),
}));
vi.mock('../api', () => ({ SmtpApi: api }));

import MailPage from '../page';
import { HealthGate } from '@/app/components/ui/health-gate';
import { ToastContainer } from '@/app/components/feedback/toast-container';
import { useServicesHealthStore } from '@/lib/store/services-health-store';
import { useToastStore } from '@/lib/store/toast-store';
import { refusal } from '../../__tests__/refusal';

const liveRegionsSaying = (text: string) =>
  Array.from(document.querySelectorAll('[data-ph-toast-region]')).filter((r) => r.textContent?.includes(text));

afterEach(() => {
  cleanup();
  useToastStore.getState().clearAll();
});

describe('a refused change while services are down', { timeout: 30_000 }, () => {
  it('shows the reason at once beside the outage notice, each in one live region', async () => {
    api.getSmtpConfig.mockResolvedValue({ host: 'smtp.example.test', port: 587, fromEmail: 'noreply@example.test' });
    api.setSmtpEnabled.mockRejectedValue(refusal(400, 'People sign in with emailed codes'));
    useServicesHealthStore.setState({
      apiServerReachable: true,
      backgroundCheckFailed: true,
      appServices: { query: 'unhealthy' } as never,
      infraServices: {} as never,
    });

    render(
      <Theme>
        <HealthGate>
          <MailPage />
        </HealthGate>
        <ToastContainer />
      </Theme>,
    );
    await screen.findByText('Some services are unavailable');
    fireEvent.click(await screen.findByRole('switch', { name: 'Send email' }));
    const dialog = await screen.findByRole('alertdialog', { name: 'Turn off email?' });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Turn off' }));
    await waitFor(() => expect(api.setSmtpEnabled).toHaveBeenCalledWith(false));

    await waitFor(() => expect(liveRegionsSaying('People sign in with emailed codes')).toHaveLength(1));
    expect(liveRegionsSaying('Some services are unavailable')).toHaveLength(1);
    expect(liveRegionsSaying('People sign in with emailed codes')[0]).not.toBe(liveRegionsSaying('Some services are unavailable')[0]);
  });
});
