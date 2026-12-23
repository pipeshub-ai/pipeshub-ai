import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { screen, fireEvent, cleanup, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { AxiosError, type InternalAxiosRequestConfig } from 'axios';
import { processError } from '@/lib/api/api-error';
import { i18n } from '@/lib/i18n';

// These tests are about other behaviour; group permissions grant everything.
vi.mock('@/config', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/config')>()),
  useUserPermission: () => true,
}));

const reindexConnector = vi.fn();
const getUserAccessRoster = vi.fn();
vi.mock('../../../api', () => ({
  ConnectorsApi: {
    reindexConnector: (...args: unknown[]) => reindexConnector(...args),
    getUserAccessRoster: (...args: unknown[]) => getUserAccessRoster(...args),
  },
}));
const fetchInstanceStats = vi.fn();
vi.mock('../../../utils/fetch-instance-stats', () => ({
  fetchInstanceStats: (...args: unknown[]) => fetchInstanceStats(...args),
}));
const runConnectorResync = vi.fn();
vi.mock('../../../utils/connector-sync-actions', () => ({
  runConnectorResync: (...args: unknown[]) => runConnectorResync(...args),
}));
const routerPush = vi.fn();
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: routerPush }) }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

import { OverviewTab } from '../overview-tab';
import { useConnectorsStore } from '../../../store';
import type { ConnectorConfig, ConnectorStatsResponse } from '../../../types';
import {
  installDomShims,
  renderInTheme,
  makeInstance,
  toasts,
  clearToasts,
  signInAs,
  signOut,
} from '../../../__tests__/fixtures';


function stats(indexingStatus: Record<string, number>, total?: number): ConnectorStatsResponse['data'] {
  return {
    orgId: 'org-1',
    connectorId: 'conn-1',
    origin: 'CONNECTOR',
    stats: {
      total: total ?? Object.values(indexingStatus).reduce((a, b) => a + b, 0),
      indexingStatus: indexingStatus as unknown as ConnectorStatsResponse['data']['stats']['indexingStatus'],
    },
    byRecordType: [],
  };
}

const toastTitles = () => toasts().map((t) => t.title);

// Retries live inside the Data extraction with AI section, which starts collapsed.
const openEnrichment = () => fireEvent.click(screen.getByRole('button', { name: /Data extraction with AI/ }));

beforeEach(() => {
  installDomShims();
  useConnectorsStore.getState().reset();
  clearToasts();
  reindexConnector.mockReset().mockResolvedValue({});
  getUserAccessRoster.mockReset().mockResolvedValue({ people: [], total: 0, counts: {}, membersUpdatedAt: null });
  fetchInstanceStats.mockReset().mockResolvedValue(undefined);
  runConnectorResync.mockReset().mockResolvedValue({ kind: 'backend' });
  routerPush.mockReset();
  vi.spyOn(console, 'error').mockImplementation(() => {});
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('OverviewTab: record status', () => {
  it('shows the record counts by indexing status', () => {
    renderInTheme(
      <OverviewTab
        instance={makeInstance({ isActive: true })}
        stats={stats({ COMPLETED: 40, FAILED: 3, QUEUED: 2 }, 45)}
      />
    );
    expect(screen.getByText('Records status')).toBeTruthy();
    expect(screen.getByText('45')).toBeTruthy();
    expect(screen.getByText('40')).toBeTruthy();
    expect(screen.getByText('Errors (API / permission issues)')).toBeTruthy();
  });

  it('shows placeholders instead of numbers while stats load', () => {
    renderInTheme(
      <OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 40 })} statsLoading />
    );
    expect(screen.queryByText('40')).toBeNull();
    expect(screen.queryByText('Indexed and searchable')).toBeNull();
  });

  it('shows sync progress while a sync runs', () => {
    renderInTheme(
      <OverviewTab
        instance={makeInstance({ isActive: true, status: 'SYNCING', syncProgress: { percentage: 35 } })}
        stats={null}
      />
    );
    expect(screen.getByText('35% complete')).toBeTruthy();
  });

  it('says why the last sync stopped and what it left out, and nothing for a sync without numbers', () => {
    const { unmount } = renderInTheme(
      <OverviewTab
        instance={makeInstance({ lastSyncSummary: { pagesSaved: 3, robotsSkipped: 1, stopReason: 'max_pages' } })}
        stats={null}
      />
    );
    expect(screen.getByText('Reached the maximum pages limit')).toBeTruthy();
    expect(screen.getByText('1 skipped by robots.txt')).toBeTruthy();
    unmount();

    renderInTheme(<OverviewTab instance={makeInstance({ lastSyncSummary: null })} stats={null} />);
    expect(screen.queryByText('Last sync')).toBeNull();
  });

  it('opens the failed records in the knowledge base', () => {
    const instance = makeInstance({ isActive: true });
    useConnectorsStore.setState({ isInstancePanelOpen: true, selectedInstance: instance });
    renderInTheme(<OverviewTab instance={instance} stats={stats({ COMPLETED: 5, FAILED: 3 })} />);

    fireEvent.click(screen.getByText('Errors (API / permission issues)'));

    expect(routerPush).toHaveBeenCalledWith(
      '/knowledge-base?view=all-records&connectorIds=conn-1&indexingStatus=FAILED'
    );
    expect(useConnectorsStore.getState().isInstancePanelOpen).toBe(false);
  });

  it('hides the sync actions while sync is off', () => {
    renderInTheme(
      <OverviewTab instance={makeInstance({ isActive: false })} stats={stats({ FAILED: 3 })} />
    );
    expect(screen.queryByRole('button', { name: /Sync now/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /Reindex failed/ })).toBeNull();
  });
});

describe('OverviewTab: actions', () => {
  it('reindexes failed records and refreshes the numbers', async () => {
    renderInTheme(
      <OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 5, FAILED: 3 })} />
    );

    fireEvent.click(screen.getByRole('button', { name: /Reindex failed \(3\)/ }));

    await waitFor(() => expect(reindexConnector).toHaveBeenCalledWith('conn-1', ['FAILED']));
    await waitFor(() => expect(toastTitles()).toContain('Reindexing failed records…'));
    expect(fetchInstanceStats).toHaveBeenCalledWith('conn-1', { force: true });
  });

  it('reports a failed reindex', async () => {
    reindexConnector.mockRejectedValue(new Error('nope'));
    renderInTheme(
      <OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ FAILED: 3 })} />
    );

    fireEvent.click(screen.getByRole('button', { name: /Reindex failed \(3\)/ }));

    await waitFor(() => expect(toastTitles()).toContain('Failed to reindex failed records'));
  });

  it('indexes records that were left for manual indexing', async () => {
    renderInTheme(
      <OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ AUTO_INDEX_OFF: 7 })} />
    );

    fireEvent.click(screen.getByRole('button', { name: /Manual index \(7\)/ }));

    await waitFor(() => expect(reindexConnector).toHaveBeenCalledWith('conn-1', ['AUTO_INDEX_OFF']));
  });

  it('keeps the reindex actions disabled while a classification retry runs', async () => {
    let finish: (value: unknown) => void = () => {};
    reindexConnector.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    const withFailedClassification = stats({ COMPLETED: 5, FAILED: 3 });
    withFailedClassification.stats.extractionStatus = {
      FAILED: 2,
    } as ConnectorStatsResponse['data']['stats']['extractionStatus'];
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={withFailedClassification} />);
    openEnrichment();

    fireEvent.click(screen.getByRole('button', { name: /Retry failed classification \(2\)/ }));

    await waitFor(() => expect(reindexConnector).toHaveBeenCalledWith('conn-1', ['FAILED'], ['classify']));
    await waitFor(() =>
      expect((screen.getByRole('button', { name: /Reindex failed \(3\)/ }) as HTMLButtonElement).disabled).toBe(true)
    );
    expect(
      (screen.getByRole('button', { name: /Retry failed classification \(2\)/ }) as HTMLButtonElement).disabled
    ).toBe(true);

    finish({});
    await waitFor(() =>
      expect((screen.getByRole('button', { name: /Reindex failed \(3\)/ }) as HTMLButtonElement).disabled).toBe(false)
    );
  });

  it('hides the entity extraction retry when no record failed it', () => {
    const noFailedEntities = stats({ COMPLETED: 5 });
    noFailedEntities.stats.extractionStatus = { COMPLETED: 5 };


    noFailedEntities.stats.entitiesStatus = { COMPLETED: 5, FAILED: 0 };
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={noFailedEntities} />);
    openEnrichment();

    expect(screen.queryByRole('button', { name: /Retry failed entity extraction/ })).toBeNull();
  });

  it('hides the entity extraction retry when the backend sends no entitiesStatus', () => {
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 5 })} />);

    expect(screen.queryByRole('button', { name: /Retry failed entity extraction/ })).toBeNull();
  });

  it('retries failed entity extraction and refreshes the numbers', async () => {
    const withFailedEntities = stats({ COMPLETED: 5 });
    withFailedEntities.stats.extractionStatus = { COMPLETED: 5 };


    withFailedEntities.stats.entitiesStatus = { COMPLETED: 1, FAILED: 4 };
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={withFailedEntities} />);
    openEnrichment();

    fireEvent.click(screen.getByRole('button', { name: /Retry failed entity extraction \(4\)/ }));

    await waitFor(() => expect(reindexConnector).toHaveBeenCalledWith('conn-1', ['FAILED'], ['entities']));
    await waitFor(() => expect(toastTitles()).toContain('Entity extraction retry queued'));
    expect(fetchInstanceStats).toHaveBeenCalledWith('conn-1', { force: true });
  });

  it('does not call a queued entity extraction retry failed when only the stats refresh fails', async () => {
    fetchInstanceStats.mockRejectedValue(new Error('stats down'));
    const withFailedEntities = stats({ COMPLETED: 5 });
    withFailedEntities.stats.extractionStatus = { COMPLETED: 5 };


    withFailedEntities.stats.entitiesStatus = { FAILED: 4 };
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={withFailedEntities} />);
    openEnrichment();

    fireEvent.click(screen.getByRole('button', { name: /Retry failed entity extraction \(4\)/ }));

    await waitFor(() => expect(toastTitles()).toContain('Entity extraction retry queued'));
    await waitFor(() => expect(fetchInstanceStats).toHaveBeenCalled());
    expect(toastTitles()).not.toContain('Failed to retry entity extraction');
    await waitFor(() =>
      expect(
        (screen.getByRole('button', { name: /Retry failed entity extraction \(4\)/ }) as HTMLButtonElement).disabled,
      ).toBe(false),
    );
  });

  it('does not call a queued classification retry failed when only the stats refresh fails', async () => {
    fetchInstanceStats.mockRejectedValue(new Error('stats down'));
    const withFailedClassification = stats({ COMPLETED: 5 });
    withFailedClassification.stats.extractionStatus = {
      FAILED: 2,
    } as ConnectorStatsResponse['data']['stats']['extractionStatus'];
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={withFailedClassification} />);
    openEnrichment();

    fireEvent.click(screen.getByRole('button', { name: /Retry failed classification \(2\)/ }));

    await waitFor(() => expect(fetchInstanceStats).toHaveBeenCalled());
    expect(toastTitles()).not.toContain('Failed to retry classification');
  });

  it('reports a failed entity extraction retry', async () => {
    reindexConnector.mockRejectedValue(new Error('nope'));
    const withFailedEntities = stats({ COMPLETED: 5 });
    withFailedEntities.stats.extractionStatus = { COMPLETED: 5 };


    withFailedEntities.stats.entitiesStatus = { FAILED: 4 };
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={withFailedEntities} />);
    openEnrichment();

    fireEvent.click(screen.getByRole('button', { name: /Retry failed entity extraction \(4\)/ }));

    await waitFor(() => expect(toastTitles()).toContain('Failed to retry entity extraction'));
  });

  it('keeps the other reindex actions disabled while an entity extraction retry runs', async () => {
    let finish: (value: unknown) => void = () => {};
    reindexConnector.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    const withFailures = stats({ COMPLETED: 5, FAILED: 3 });
    withFailures.stats.extractionStatus = { FAILED: 2 };
    withFailures.stats.entitiesStatus = { FAILED: 4 };
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={withFailures} />);
    openEnrichment();

    fireEvent.click(screen.getByRole('button', { name: /Retry failed entity extraction \(4\)/ }));

    await waitFor(() => expect(reindexConnector).toHaveBeenCalledWith('conn-1', ['FAILED'], ['entities']));
    const disabled = (name: RegExp) => (screen.getByRole('button', { name }) as HTMLButtonElement).disabled;
    await waitFor(() => expect(disabled(/Reindex failed \(3\)/)).toBe(true));
    expect(disabled(/Retry failed classification \(2\)/)).toBe(true);
    expect(disabled(/Retry failed entity extraction \(4\)/)).toBe(true);

    finish({});
    await waitFor(() => expect(disabled(/Reindex failed \(3\)/)).toBe(false));
    expect(disabled(/Retry failed classification \(2\)/)).toBe(false);
  });

  it('starts a sync and confirms it', async () => {
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 1 })} />);

    fireEvent.click(screen.getByRole('button', { name: /Sync now/ }));

    await waitFor(() =>
      expect(runConnectorResync).toHaveBeenCalledWith({ connectorId: 'conn-1', connectorType: 'Jira' })
    );
    await waitFor(() => expect(toastTitles()).toContain('Sync started'));
  });

  it("explains a failed sync start with the server's reason", async () => {
    // What the API client rejects with when the server refuses the sync.
    runConnectorResync.mockRejectedValue(
      processError(
        new AxiosError('Request failed with status code 409', 'ERR_BAD_REQUEST', undefined, undefined, {
          status: 409,
          statusText: 'Conflict',
          headers: {},
          config: {} as InternalAxiosRequestConfig,
          data: { error: { code: 'HTTP_CONFLICT', message: 'A sync is already running for this connector.' } },
        })
      )
    );
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 1 })} />);

    fireEvent.click(screen.getByRole('button', { name: /Sync now/ }));

    await waitFor(() => expect(toastTitles()).toContain('Failed to start sync'));
    expect(toasts().find((t) => t.title === 'Failed to start sync')?.description).toBe(
      'A sync is already running for this connector.'
    );
  });

  it("does not show a failure's technical text when no server gave a reason", async () => {
    runConnectorResync.mockRejectedValue(new Error('Cannot read properties of undefined (reading "status")'));
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 1 })} />);

    fireEvent.click(screen.getByRole('button', { name: /Sync now/ }));

    await waitFor(() => expect(toastTitles()).toContain('Failed to start sync'));
    expect(toasts().find((t) => t.title === 'Failed to start sync')?.description).toBe(
      i18n.t('errorToast.somethingWentWrongDescription')
    );
  });

  it('refreshes the record status and confirms it', async () => {
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 1 })} />);

    fireEvent.click(screen.getByRole('button', { name: /Refresh/ }));

    await waitFor(() => expect(fetchInstanceStats).toHaveBeenCalledWith('conn-1', { force: true }));
    await waitFor(() => expect(toastTitles()).toContain('Record status updated'));
  });

  it('reports a failed refresh', async () => {
    fetchInstanceStats.mockRejectedValue(new Error('down'));
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 1 })} />);

    fireEvent.click(screen.getByRole('button', { name: /Refresh/ }));

    await waitFor(() => expect(toastTitles()).toContain('Failed to refresh record status'));
  });

  it('opens the settings on Authenticate, not Configure, to fix what the connector asks', () => {
    const instance = makeInstance({
      isAuthenticated: true,
      isConfigured: true,
      actionItems: [{ code: 'certificate_sign_in', severity: 'warning', title: 'Switch', message: 'Upload', action: 'authenticate' }],
    });
    renderInTheme(<OverviewTab instance={instance} stats={stats({ COMPLETED: 1 })} />);

    fireEvent.click(screen.getByRole('button', { name: 'Update authentication' }));

    const s = useConnectorsStore.getState();
    expect(s.isPanelOpen).toBe(true);
    expect(s.panelConnectorId).toBe(instance._key);
    expect(s.panelActiveTab).toBe('authenticate');
  });

  it('offers the access check to an admin only', () => {
    signInAs('member');
    const { unmount } = renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 1 })} />);
    expect(screen.queryByRole('button', { name: "Check someone's access" })).toBeNull();
    unmount();

    signInAs('admin');
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 1 })} />);
    expect(screen.getByRole('button', { name: "Check someone's access" })).toBeTruthy();
    signOut();
  });
});

describe('OverviewTab: connected users', () => {
  const withSync = (sync: Record<string, unknown>): ConnectorConfig =>
    ({ config: { auth: {}, sync, filters: {} } }) as unknown as ConnectorConfig;

  afterEach(() => signOut());

  it('does not ask for the roster of a team connector in workspace mode, or before its settings are read', async () => {
    signInAs('admin');
    const { unmount } = renderInTheme(
      <OverviewTab instance={makeInstance({ isActive: true, type: 'SMB' })} stats={stats({ COMPLETED: 1 })} connectorConfig={withSync({})} />
    );
    unmount();
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 1 })} />);
    await screen.findByRole('button', { name: "Check someone's access" });
    expect(getUserAccessRoster).not.toHaveBeenCalled();
  });

  it('does not ask for the roster of a personal connector in per-user mode', async () => {
    signInAs('admin');
    renderInTheme(
      <OverviewTab
        instance={makeInstance({ isActive: true, scope: 'personal' })}
        stats={stats({ COMPLETED: 1 })}
        connectorConfig={withSync({ customValues: { accessMode: 'per_user' } })}
      />
    );
    await screen.findByRole('button', { name: "Check someone's access" });
    expect(getUserAccessRoster).not.toHaveBeenCalled();
  });

  it('reads the roster of a team connector in per-user mode', async () => {
    signInAs('admin');
    renderInTheme(
      <OverviewTab
        instance={makeInstance({ isActive: true, type: 'Notion' })}
        stats={stats({ COMPLETED: 1 })}
        connectorConfig={withSync({ customValues: { accessMode: 'per_user' } })}
      />
    );
    await waitFor(() => expect(getUserAccessRoster).toHaveBeenCalledWith('conn-1', { limit: 1 }));
  });
});
