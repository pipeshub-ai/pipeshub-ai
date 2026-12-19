import React from 'react';
import { SWRConfig } from 'swr';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, screen, waitFor } from '@testing-library/react';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';

const api = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn() }));
vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  apiClient: api,
}));
vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: 'en' } }),
}));

import { DataCollectionSection } from '../data-collection';
import { useGeneralStore } from '../store';
import { useUserStore } from '@/lib/store/user-store';

const METRICS = '/api/v1/configurationManager/metricsCollection';
const TITLE = 'workspace.general.dataCollection';
const NOTICE = 'workspace.general.dataCollectionActive';

function answer(metrics: Record<string, unknown>) {
  api.get.mockImplementation(async (url: string) => {
    if (url === METRICS) return { status: 200, data: metrics };
    throw new Error(`unexpected GET ${url}`);
  });
}

function signedInAdmin() {
  useUserStore.setState({
    isInitialized: true,
    profile: {
      userId: 'u1', firstName: null, lastName: null, fullName: 'Admin', email: 'a@acme.test',
      isAdmin: true, avatarUrl: null, hasLoggedIn: true, designation: null,
    },
  });
}

function savedOptIn(optIn: boolean) {
  const store = useGeneralStore.getState();
  useGeneralStore.setState({ form: { ...store.form, optIn }, savedForm: { ...store.savedForm, optIn } });
}

function render() {
  // A fresh SWR cache per test, so one test's metrics answer is not served to the next.
  return renderInTheme(
    <SWRConfig value={{ provider: () => new Map() }}>
      <DataCollectionSection />
    </SWRConfig>,
  );
}

describe('Data Collection section', () => {
  beforeEach(() => {
    installBrowserShims();
    vi.clearAllMocks();
    useGeneralStore.getState().reset();
    signedInAdmin();
  });

  afterEach(() => cleanup());

  it('is hidden when the deployment runs no telemetry', async () => {
    answer({ enableMetricCollection: 'true', telemetryEnabled: false });
    savedOptIn(true);
    render();
    await waitFor(() => expect(api.get).toHaveBeenCalledWith(METRICS));
    // Give SWR the answer before checking that nothing is drawn.
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.queryByText(TITLE)).toBeNull();
    expect(screen.queryByText(NOTICE)).toBeNull();
  });

  it('says data is being collected while the saved switch is on', async () => {
    answer({ enableMetricCollection: 'true', telemetryEnabled: true });
    savedOptIn(true);
    render();
    expect(await screen.findByText(TITLE)).toBeTruthy();
    expect(screen.getByText(NOTICE)).toBeTruthy();
  });

  it('shows the switch without the notice while the saved switch is off', async () => {
    answer({ enableMetricCollection: 'false', telemetryEnabled: true });
    savedOptIn(false);
    render();
    expect(await screen.findByText(TITLE)).toBeTruthy();
    expect(screen.queryByText(NOTICE)).toBeNull();
  });

  it('still shows the section to an admin when the answer does not say whether telemetry runs', async () => {
    answer({ enableMetricCollection: 'false' });
    savedOptIn(false);
    render();
    expect(await screen.findByText(TITLE)).toBeTruthy();
  });
});
