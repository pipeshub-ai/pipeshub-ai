import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, screen, waitFor } from '@testing-library/react';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';

// The General page reads the org, its logo and the metrics setting through the session
// cache, so the HTTP client is faked here and each test starts a new session.
const api = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), delete: vi.fn() }));
vi.mock('@/lib/api', () => ({
  apiClient: api,
  sharedGet: (url: string) => api.get(url).then(({ data }: { data: unknown }) => data),
  streamSSERequest: vi.fn(),
}));
vi.mock('@/lib/store/toast-store', () => ({
  useToastStore: (select: (s: { addToast: () => void }) => unknown) => select({ addToast: () => {} }),
}));
vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({ t: (key: string) => key }),
}));
// The page links to other workspace pages, so it needs a router.
vi.mock('next/navigation', async (importOriginal) => ({
  ...(await importOriginal<typeof import('next/navigation')>()),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn(), back: vi.fn() }),
}));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => <div>loading</div> }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

import GeneralPage from '@/app/(main)/workspace/general/page';
import { useGeneralStore } from '@/app/(main)/workspace/general/store';
import { useUserStore } from '@/lib/store/user-store';
import { clearSessionCache } from '@/lib/api/session-cache';

const ORG = {
  _id: 'o1',
  registeredName: 'Acme',
  shortName: 'AC',
  contactEmail: 'a@acme.test',
  permanentAddress: { addressLine1: '1 Main St', city: 'Springfield', state: 'IL', postCode: '62701', country: 'US' },
};
const METRICS_URL = '/api/v1/configurationManager/metricsCollection';

// Data Collection is shown exactly when telemetry can run, so an admin can always
// see whatever is collected and switch it off; it is hidden when nothing can run.
describe('General page: Data Collection', () => {
  beforeEach(() => {
    installBrowserShims();
    vi.clearAllMocks();
    clearSessionCache();
    useGeneralStore.getState().reset();
    useUserStore.setState({
      isInitialized: true,
      profile: {
        userId: 'u1', firstName: null, lastName: null, fullName: 'Admin', email: 'a@acme.test',
        isAdmin: true, avatarUrl: null, hasLoggedIn: true, designation: null,
      },
    });
  });
  afterEach(cleanup);

  const renderWith = async (metrics: Record<string, unknown>) => {
    api.get.mockImplementation(async (url: string) => {
      if (url === '/api/v1/org') return { status: 200, data: ORG };
      if (url === '/api/v1/org/logo') return { status: 204, data: new Blob([]) };
      if (url === METRICS_URL) return { status: 200, data: metrics };
      throw new Error(`unexpected GET ${url}`);
    });
    renderInTheme(<GeneralPage />);
    await waitFor(() => expect(screen.getByDisplayValue('Acme')).toBeTruthy());
    // The admin-only metrics setting is read after the org form: wait until it has been.
    await waitFor(() => expect(api.get.mock.calls.some(([u]) => u === METRICS_URL)).toBe(true));
    // Let the answer land and render, so a section that is absent is absent for good.
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
  };

  // Each payload is exactly what GET /configurationManager/metricsCollection answers in that
  // state (getMetricsCollection in cm_controller.ts, pinned by cm_controller.test.ts): the
  // server always adds telemetryEnabled, answers the switch off while telemetry is off, and
  // answers the default when nothing is stored.
  const FLAG_OFF_SWITCH_STORED_ON = { enableMetricCollection: 'false', pushIntervalMs: '60000', telemetryEnabled: false };
  const FLAG_OFF_NOTHING_STORED = { enableMetricCollection: 'false', telemetryEnabled: false };
  const FLAG_ON_SWITCH_ON = { enableMetricCollection: 'true', pushIntervalMs: '60000', telemetryEnabled: true };
  const FLAG_ON_SWITCH_OFF = { enableMetricCollection: 'false', pushIntervalMs: '60000', telemetryEnabled: true };
  // A fresh install, nothing stored: the server answers the default the telemetry service applies (on here).
  const FLAG_ON_NOTHING_STORED = { enableMetricCollection: 'true', telemetryEnabled: true };

  it('is hidden, with no collecting notice, when telemetry is off on the deployment and the switch was left on', async () => {
    await renderWith(FLAG_OFF_SWITCH_STORED_ON);
    expect(screen.queryByText('workspace.general.dataCollection')).toBeNull();
    expect(screen.queryByText('workspace.general.dataCollectionActive')).toBeNull();
  });

  it('is hidden when telemetry is off on the deployment and nothing was stored', async () => {
    await renderWith(FLAG_OFF_NOTHING_STORED);
    expect(screen.queryByText('workspace.general.dataCollection')).toBeNull();
  });

  it('is shown, saying data is being collected, while it is', async () => {
    await renderWith(FLAG_ON_SWITCH_ON);
    expect(await screen.findByText('workspace.general.dataCollection')).toBeTruthy();
    expect(screen.getByText('workspace.general.dataCollectionActive')).toBeTruthy();
  });

  it('on a fresh install, shows the switch on and the collecting notice', async () => {
    await renderWith(FLAG_ON_NOTHING_STORED);
    expect(await screen.findByText('workspace.general.dataCollection')).toBeTruthy();
    expect(screen.getByText('workspace.general.dataCollectionActive')).toBeTruthy();
    expect(screen.getByRole('switch').getAttribute('aria-checked')).toBe('true');
  });

  it('is shown without the collecting notice while switched off', async () => {
    await renderWith(FLAG_ON_SWITCH_OFF);
    expect(await screen.findByText('workspace.general.dataCollection')).toBeTruthy();
    expect(screen.queryByText('workspace.general.dataCollectionActive')).toBeNull();
  });

  it('is shown as before, notice included, by an older server that does not report telemetryEnabled', async () => {
    await renderWith({ enableMetricCollection: 'true' });
    expect(await screen.findByText('workspace.general.dataCollection')).toBeTruthy();
    expect(screen.getByText('workspace.general.dataCollectionActive')).toBeTruthy();
  });
});
