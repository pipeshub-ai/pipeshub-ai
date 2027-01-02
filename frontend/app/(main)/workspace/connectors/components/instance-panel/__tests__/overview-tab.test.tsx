import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { screen, fireEvent, cleanup, waitFor, within } from '@testing-library/react';
import { SWRConfig } from 'swr';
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
const getConnectorProgress = vi.fn();
const getPermissionStatus = vi.fn();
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
import { ConnectorsApi } from '../../../api';
import type { ConnectorConfig, ConnectorStatsResponse } from '../../../types';
import type { PermissionStatus } from '../../../types';
import type { ConnectorProgress, SyncRun } from '../../../utils/connector-progress';
import {
  installDomShims,
  renderInTheme,
  makeInstance,
  toasts,
  clearToasts,
  signInAs,
  signOut,
} from '../../../__tests__/fixtures';

// The overview also reads the connector's progress and permission status.
Object.assign(ConnectorsApi, {
  getConnectorProgress: (...args: unknown[]) => getConnectorProgress(...args),
  getPermissionStatus: (...args: unknown[]) => getPermissionStatus(...args),
});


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

const section = (name: string) => within(screen.getByRole('region', { name }));
const showDetails = () => fireEvent.click(section('Records').getByRole('button', { name: 'Show details' }));

const finishedRun = (n: number): SyncRun => ({
  runId: `r${n}`,
  trigger: 'schedule',
  full: false,
  startedAt: Date.now() - n * 3_600_000,
  finishedAt: Date.now() - n * 3_600_000 + 60_000,
  outcome: 'succeeded',
  phase: 'content',
  counts: { found: n, new: 0, changed: 0, unchanged: n, removedCounted: 0, filtered: 0, containers: 0 },
} as SyncRun);

function idleProgress(over: Partial<ConnectorProgress> = {}): ConnectorProgress {
  const runs = [1, 2, 3, 4, 5].map(finishedRun);
  return {
    connectorId: 'conn-1',
    status: 'IDLE',
    isActive: true,
    run: null,
    lastRun: runs[0],
    recentRuns: runs,
    lastError: null,
    awaitingFirstSync: false,
    hasSearchableContent: true,
    indexing: { waiting: 0, inProgress: 0, failed: 0, indexedRecently: 0, perMinute: 0, etaSeconds: null, waitingInLine: false },
    ...over,
  } as ConnectorProgress;
}

beforeEach(() => {
  installDomShims();
  useConnectorsStore.getState().reset();
  clearToasts();
  reindexConnector.mockReset().mockResolvedValue({});
  getConnectorProgress.mockReset().mockRejectedValue(new Error('not in this test'));
  getPermissionStatus.mockReset().mockRejectedValue(new Error('not in this test'));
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
    const records = section('Records');
    expect(records.getByText('Searchable')).toBeTruthy();
    expect(records.getByText('40')).toBeTruthy();
    expect(records.getByText('of 45 records')).toBeTruthy();
    expect(records.getByText('Being indexed')).toBeTruthy();
    expect(records.getByText('2')).toBeTruthy();
    expect(records.getByText('3')).toBeTruthy();
  });

  it('splits every status between the five counts, and each opens the records it counts', () => {
    const instance = makeInstance({ isActive: true });
    renderInTheme(
      <OverviewTab
        instance={instance}
        stats={stats({
          COMPLETED: 1, QUEUED: 2, IN_PROGRESS: 4, FAILED: 8, NOT_STARTED: 16, PAUSED: 32, AUTO_INDEX_OFF: 64,
          ENABLE_MULTIMODAL_MODELS: 128, EMPTY: 256, FILE_TYPE_NOT_SUPPORTED: 512, PASSWORD_PROTECTED: 1024, SKIPPED: 2048,
        })}
      />
    );
    const records = section('Records');
    const cell = (label: string) => records.getByText(label).closest('button')!;
    const value = (label: string) => Number(within(cell(label)).getAllByText(/^[\d,]+$/)[0].textContent!.replace(/,/g, ''));
    const open = (label: string) => {
      routerPush.mockClear();
      fireEvent.click(cell(label));
      return new URLSearchParams(String(routerPush.mock.calls[0][0]).split('?')[1]).get('indexingStatus');
    };

    expect(records.getByText('of 4,095 records')).toBeTruthy();
    expect(['Searchable', 'Being indexed', "Couldn't be indexed", 'Not indexed', 'Not supported'].map(value))
      .toEqual([1, 6, 8, 240, 3840]);
    expect(open('Being indexed')).toBe('QUEUED,IN_PROGRESS');
    expect(open('Not indexed')).toBe('NOT_STARTED,PAUSED,AUTO_INDEX_OFF,ENABLE_MULTIMODAL_MODELS');
    expect(open('Not supported')).toBe('EMPTY,FILE_TYPE_NOT_SUPPORTED,PASSWORD_PROTECTED,SKIPPED');
  });

  it('says what each count takes in from an info button beside it, on tap or hover, without opening the list', async () => {
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 5, EMPTY: 2 })} />);
    const records = section('Records');
    const info = (cell: string) => records.getByRole('button', { name: `What ${cell} includes` });
    // Beside the count's button, not inside it.
    expect(info('Not indexed').closest('button')).toBe(info('Not indexed'));
    expect(records.getByText('Not indexed').closest('button')!.contains(info('Not indexed'))).toBe(false);

    fireEvent.click(info('Not supported'));
    const bubble = await screen.findByRole('dialog');
    expect(['Empty', 'File type not supported', 'Password-protected', 'Skipped'].map((c) => within(bubble).getByText(c))).toHaveLength(4);
    expect(routerPush).not.toHaveBeenCalled();
    fireEvent.keyDown(bubble, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    fireEvent.pointerEnter(info('Not indexed'), { pointerType: 'mouse' });
    const hovered = await screen.findByRole('dialog');
    for (const c of ['Not started', 'Paused', 'Manual indexing only', 'Needs an AI model that reads images']) {
      expect(within(hovered).getByText(c)).toBeTruthy();
    }
    fireEvent.pointerLeave(info('Not indexed'), { pointerType: 'mouse' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    fireEvent.click(info('Being indexed'));
    const being = await screen.findByRole('dialog');
    expect(within(being).getByText('Queued')).toBeTruthy();
    expect(within(being).getByText('Indexing now')).toBeTruthy();
  });

  it('lists what is not indexed apart from what is not supported under the details', () => {
    const data = stats({ COMPLETED: 5, AUTO_INDEX_OFF: 3, EMPTY: 2 });
    data.byReason = [
      { indexingStatus: 'AUTO_INDEX_OFF', reason: null, count: 3 },
      { indexingStatus: 'EMPTY', reason: null, count: 2 },
    ];
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={data} />);
    showDetails();
    const list = (title: string) => within(section('Records').getAllByText(title).find((el) => !el.closest('button'))!.parentElement!);
    expect(list('Not indexed').getByText('Manual indexing only')).toBeTruthy();
    expect(list('Not indexed').queryByText('Empty')).toBeNull();
    expect(list('Not supported').getByText('Empty')).toBeTruthy();
    expect(list('Not supported').queryByText('Manual indexing only')).toBeNull();
  });

  it('splits what is being indexed into indexing now and queued under the details, each opening its own records', () => {
    // The stats group no reason for NOT_STARTED, so its row must come from the count alone.
    const data = stats({ COMPLETED: 5, IN_PROGRESS: 3, QUEUED: 7, NOT_STARTED: 2 });
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={data} />);
    const records = section('Records');
    expect(records.queryByText('Indexing now')).toBeNull();
    expect(records.queryByText('Queued')).toBeNull();

    showDetails();
    const stage = (title: string) => within(records.getByText(title).parentElement!);
    const open = (title: string) => {
      routerPush.mockClear();
      fireEvent.click(stage(title).getByRole('button', { name: 'View records' }));
      return String(routerPush.mock.calls[0][0]);
    };
    expect(stage('Indexing now').getByText('3')).toBeTruthy();
    expect(stage('Queued').getByText('7')).toBeTruthy();
    expect(open('Indexing now')).toContain('indexingStatus=IN_PROGRESS&expected=3');
    expect(open('Queued')).toContain('indexingStatus=QUEUED&expected=7');
    expect(records.getByText('Not started')).toBeTruthy();
  });

  it('does not call the connector up to date while records it has not started on are left', async () => {
    getConnectorProgress.mockResolvedValue(
      idleProgress({ indexing: { waiting: 4, inProgress: 0, failed: 0, indexedRecently: 9, perMinute: 0, etaSeconds: null, waitingInLine: false } })
    );
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 5, NOT_STARTED: 4 })} />);
    expect(await screen.findByText('Making searchable · 4 left')).toBeTruthy();
    expect(screen.queryByText(/^Up to date/)).toBeNull();
    showDetails();
    const notStarted = within(section('Records').getByText('Not started').parentElement!);
    expect(notStarted.getByText('4')).toBeTruthy();
  });

  it('counts paused records in the paused line, and keeps the paused label off a Being indexed cell that counts none', async () => {
    getConnectorProgress.mockResolvedValue(
      idleProgress({ indexing: { waiting: 3, inProgress: 0, failed: 0, indexedRecently: 0, perMinute: 0, etaSeconds: null, waitingInLine: true, onHold: true } })
    );
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 5, PAUSED: 3 })} />);
    expect(await screen.findByText(/3 waiting\. Indexing is paused/)).toBeTruthy();
    const records = section('Records');
    expect(records.queryByText('Waiting: indexing is paused')).toBeNull();
    const cell = records.getByText('Being indexed').closest('button')!;
    expect(within(cell).getByText('0')).toBeTruthy();
    const notIndexed = records.getByText('Not indexed').closest('button')!;
    expect(within(notIndexed).getByText('3')).toBeTruthy();
    fireEvent.click(notIndexed);
    expect(String(routerPush.mock.calls.at(-1)![0])).toContain('PAUSED');
  });

  it('times the Being indexed cell for its own count and the line for every unfinished record', async () => {
    // 10 queued and 90 not started at 60 a minute: the cell's 10 take 10 s, the line's 100 take 100 s.
    getConnectorProgress.mockResolvedValue(
      idleProgress({ indexing: { waiting: 100, inProgress: 0, failed: 0, indexedRecently: 600, perMinute: 60, etaSeconds: 100, waitingInLine: false } })
    );
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 5, QUEUED: 10, NOT_STARTED: 90 })} />);
    expect(await screen.findByText('Making searchable · 100 left · about 2 min')).toBeTruthy();
    const cell = section('Records').getByText('Being indexed').closest('button')!;
    expect(within(cell).getByText('less than a minute')).toBeTruthy();
  });

  it('leaves out an empty stage, and offers the details for a backlog alone', () => {
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ QUEUED: 4 })} />);
    showDetails();
    expect(section('Records').getByText('Queued')).toBeTruthy();
    expect(section('Records').queryByText('Indexing now')).toBeNull();
  });

  it('keeps the four counts on the stats once the progress answer counts differently', async () => {
    getConnectorProgress.mockResolvedValue(
      idleProgress({ indexing: { waiting: 50, inProgress: 7, failed: 0, indexedRecently: 0, perMinute: 0, etaSeconds: null, waitingInLine: false } })
    );
    renderInTheme(
      <OverviewTab
        instance={makeInstance({ isActive: true })}
        stats={stats({ COMPLETED: 10, QUEUED: 2, IN_PROGRESS: 3, FAILED: 4, EMPTY: 1 }, 20)}
      />
    );
    await screen.findByText('Recent syncs');
    const records = section('Records');
    const cell = (label: string) => records.getByText(label).closest('button')!;
    const value = (label: string) => Number(within(cell(label)).getAllByText(/^[\d,]+$/)[0].textContent!.replace(/,/g, ''));
    const opened = (label: string) => {
      routerPush.mockClear();
      fireEvent.click(cell(label));
      return new URLSearchParams(String(routerPush.mock.calls[0][0]).split('?')[1]).get('expected');
    };

    expect(records.getByText('of 20 records')).toBeTruthy();
    expect(['Searchable', 'Being indexed', "Couldn't be indexed", 'Not indexed', 'Not supported'].map(value)).toEqual([10, 5, 4, 0, 1]);
    expect(opened('Being indexed')).toBe('5');
    expect(opened("Couldn't be indexed")).toBe('4');
    expect(screen.getByText(/Making searchable · 5 left/)).toBeTruthy();
    expect(screen.queryByText(/57 left/)).toBeNull();
    expect(screen.getByRole('button', { name: /Reindex failed \(4\)/ })).toBeTruthy();
  });

  it('gives the time for the backlog it shows, not for the one the progress answer counted', async () => {
    // 600 left at 60 a minute is ten minutes; the cells count 120, which is two.
    getConnectorProgress.mockResolvedValue(
      idleProgress({ indexing: { waiting: 590, inProgress: 10, failed: 0, indexedRecently: 600, perMinute: 60, etaSeconds: 600, waitingInLine: false } })
    );
    const { unmount } = renderInTheme(
      <OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 10, QUEUED: 117, IN_PROGRESS: 3 })} />
    );
    expect(await screen.findByText('Making searchable · 120 left · about 2 min')).toBeTruthy();
    expect(section('Records').getByText('about 2 min')).toBeTruthy();
    expect(screen.queryByText(/about 10 min/)).toBeNull();
    unmount();

    // The answer saw nothing moving; the cells show a record in progress, so nothing is "waiting in line".
    getConnectorProgress.mockResolvedValue(
      idleProgress({ indexing: { waiting: 8, inProgress: 0, failed: 0, indexedRecently: 0, perMinute: 0, etaSeconds: null, waitingInLine: true } })
    );
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ QUEUED: 7, IN_PROGRESS: 1 })} />);
    expect(await screen.findByText('Making searchable · 8 left')).toBeTruthy();
    expect(screen.queryByText(/None are being indexed right now/)).toBeNull();
  });

  it('does not say records are being indexed while indexing is paused', async () => {
    getConnectorProgress.mockResolvedValue(
      idleProgress({ indexing: { waiting: 7, inProgress: 0, failed: 0, indexedRecently: 0, perMinute: 0, etaSeconds: null, waitingInLine: true, onHold: true } })
    );
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ QUEUED: 7 })} />);
    expect(await screen.findByText(/7 waiting\. Indexing is paused/)).toBeTruthy();
    expect(section('Records').getByText('Waiting: indexing is paused')).toBeTruthy();
    expect(section('Records').getByRole('button', { name: 'What Waiting: indexing is paused includes' })).toBeTruthy();
    expect(screen.queryByText('Being indexed')).toBeNull();
    expect(screen.queryByText('No estimate yet')).toBeNull();
    expect(screen.queryByText(/may be waiting behind other work/)).toBeNull();
  });

  it('gives no "behind other work" hint under a paused line when there are no counts', async () => {
    getConnectorProgress.mockResolvedValue(
      idleProgress({ indexing: { waiting: 7, inProgress: 0, failed: 0, indexedRecently: 0, perMinute: 0, etaSeconds: null, waitingInLine: true, onHold: true } })
    );
    const { unmount } = renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={null} statsLoading />);
    expect(await screen.findByText(/7 waiting\. Indexing is paused/)).toBeTruthy();
    expect(screen.queryByText(/may be waiting behind other work/)).toBeNull();
    unmount();

    // Stats that failed leave no Records card at all, so nothing there can contradict the line.
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={null} />);
    expect(await screen.findByText(/7 waiting\. Indexing is paused/)).toBeTruthy();
    expect(screen.queryByText('Records')).toBeNull();
    expect(screen.queryByText(/may be waiting behind other work/)).toBeNull();
  });

  it('shows placeholders instead of numbers while stats load', () => {
    renderInTheme(
      <OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 40 })} statsLoading />
    );
    expect(screen.queryByText('40')).toBeNull();
    expect(screen.queryByText('Searchable')).toBeNull();
  });

  it('shows what a running sync has found so far', async () => {
    const counts = { found: 40, new: 3, changed: 2, unchanged: 35, removedCounted: 4, filtered: 0, containers: 0 };
    getConnectorProgress.mockResolvedValue({
      connectorId: 'conn-1',
      status: 'SYNCING',
      isActive: true,
      run: { runId: 'r1', trigger: 'manual', full: false, startedAt: Date.now(), phase: 'content', counts },
      lastRun: null,
      recentRuns: [],
      lastError: null,
      awaitingFirstSync: false,
      indexing: { waiting: 0, inProgress: 0, failed: 0, indexedRecently: 0, perMinute: 0, etaSeconds: null, waitingInLine: false },
    });
    renderInTheme(
      <OverviewTab instance={makeInstance({ isActive: true, status: 'SYNCING', name: 'Drive' })} stats={null} />
    );
    expect(await screen.findByText('Reading from Drive · 40 found · 5 new or changed')).toBeTruthy();
    expect(screen.getByText('New or changed')).toBeTruthy();
    expect(screen.getByText('Removed').parentElement?.textContent).toContain('4');
  });

  it('shows what a sync removed, and nothing for a run recorded before that was counted', async () => {
    const counted = finishedRun(1);
    counted.counts = { ...counted.counts, removedCounted: 20 };
    // An older row: its "removed" also took in folders and a table's columns, so it is not shown.
    const older = finishedRun(2);
    older.counts = { found: 2, new: 0, changed: 0, unchanged: 2, removed: 4, filtered: 0, containers: 0 } as SyncRun['counts'];
    getConnectorProgress.mockResolvedValue(idleProgress({ lastRun: counted, recentRuns: [counted, older] }));
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 5 })} />);

    await screen.findByText('Recent syncs');
    const history = section('Recent syncs');
    expect(history.getByText(/1 found · 0 new or changed · 20 removed$/)).toBeTruthy();
    expect(history.getByText(/2 found · 0 new or changed$/)).toBeTruthy();
    expect(history.queryByText(/4 removed/)).toBeNull();
  });

  it('says once which source it reads and how many spaces, with separators in large numbers', async () => {
    const counts = { found: 12345, new: 12345, changed: 0, unchanged: 0, removed: 0, filtered: 0, containers: 2 };
    getConnectorProgress.mockResolvedValue(
      idleProgress({
        status: 'SYNCING',
        run: { runId: 'r1', trigger: 'manual', full: false, startedAt: Date.now(), phase: 'content', counts, unit: { kind: 'space', done: 0, total: 2 } },
      })
    );
    renderInTheme(
      <OverviewTab instance={makeInstance({ isActive: true, status: 'SYNCING', name: 'Wiki' })} stats={null} />
    );
    expect(await screen.findByText('Reading from Wiki · Spaces: 0 of 2 · 12,345 found')).toBeTruthy();
    expect(screen.getAllByText(/Reading from Wiki/)).toHaveLength(1);
    expect(screen.getByText('0 / 2')).toBeTruthy();
    expect(screen.queryByText('Folders, drives and spaces')).toBeNull();
  });

  const running = (over: Partial<SyncRun>) =>
    idleProgress({
      status: 'SYNCING',
      run: {
        runId: 'r1', trigger: 'manual', full: false, startedAt: Date.now(), phase: 'content',
        counts: { found: 0, new: 0, changed: 0, unchanged: 0, removed: 0, filtered: 0, containers: 0 },
        ...over,
      } as SyncRun,
    });

  it('shows no item counts for a sync too large to count each item once', async () => {
    getConnectorProgress.mockResolvedValue(running({
      approximate: true,
      unit: { kind: 'site', done: 30, total: 90 },
      counts: { found: 2100000, new: 2100000, changed: 0, unchanged: 0, removed: 0, filtered: 77, containers: 0 },
    }));
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true, status: 'SYNCING' })} stats={null} />);
    expect(await screen.findByText('30 / 90')).toBeTruthy();
    expect(screen.getByText(/too large to count every item exactly/)).toBeTruthy();
    expect(screen.queryByText(/2,100,000|77/)).toBeNull();
  });

  it('gives no zeros to read while the sync is still finding what to read', async () => {
    getConnectorProgress.mockResolvedValue(running({
      phase: 'containers',
      counts: { found: 0, new: 0, changed: 0, unchanged: 0, removed: 0, filtered: 0, containers: 37 },
    }));
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true, status: 'SYNCING', name: 'Drive' })} stats={null} />);
    expect(await screen.findByText('Finding what to read in Drive · places so far: 37')).toBeTruthy();
    expect(screen.queryByText('Found')).toBeNull();
  });

  it('says what a partial sync missed and that the next one tries it again', async () => {
    const partial = { ...finishedRun(1), outcome: 'partial' } as SyncRun;
    getConnectorProgress.mockResolvedValue(idleProgress({ lastRun: partial, recentRuns: [partial] }));
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true, name: 'Drive' })} stats={stats({ COMPLETED: 5 })} />);
    expect(await screen.findByText("Part of Drive couldn't be read")).toBeTruthy();
    expect(screen.getByText(/The next sync tries the missing part again/)).toBeTruthy();
  });

  it('offers no list or details before there is any record, and passes the total once there is', () => {
    const { unmount } = renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 0 })} />);
    expect(section('Records').queryByRole('button', { name: 'View all records' })).toBeNull();
    expect(section('Records').queryByRole('button', { name: 'Show details' })).toBeNull();
    unmount();
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 40, FAILED: 5 })} />);
    fireEvent.click(section('Records').getByRole('button', { name: 'View all records' }));
    expect(String(routerPush.mock.calls.at(-1)![0])).toContain('expected=45');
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

  it('says what SharePoint did not publish, and how to add it, though the sync succeeded', async () => {
    const done = finishedRun(1);
    getConnectorProgress.mockResolvedValue(idleProgress({ lastRun: done, recentRuns: [done] }));
    const { unmount } = renderInTheme(
      <OverviewTab instance={makeInstance({ isActive: true, lastSyncSummary: { unpublished: 6589 } })} stats={stats({ COMPLETED: 111 })} />
    );
    const line = await screen.findByText(/6,589 files and pages were left out because they aren't published in SharePoint/);
    expect(line.textContent).toContain('“Include unpublished files”');
    unmount();

    const { unmount: unmountOne } = renderInTheme(
      <OverviewTab instance={makeInstance({ isActive: true, lastSyncSummary: { unpublished: 1 } })} stats={stats({ COMPLETED: 111 })} />
    );
    await screen.findByText(/1 file or page was left out because it isn't published in SharePoint/);
    unmountOne();

    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true, lastSyncSummary: { unpublished: 0 } })} stats={stats({ COMPLETED: 111 })} />);
    expect(screen.queryByText(/published in SharePoint/)).toBeNull();
  });

  it('names the filter that left files out, for each full sync', async () => {
    const counts = { found: 111, new: 111, changed: 0, unchanged: 0, removedCounted: 0, filtered: 162000, containers: 1 };
    const full = { ...finishedRun(2), full: true, counts, filteredByReason: { date: 6589, folder: 155000, extension: 0, unpublished: 7, later: 3 } };
    const quick = { ...finishedRun(1), full: false, filteredByReason: { date: 2 } };
    const huge = { ...finishedRun(3), full: true, counts, approximate: true, filteredByReason: { created_by: 12 } };
    getConnectorProgress.mockResolvedValue(idleProgress({ lastRun: quick as SyncRun, recentRuns: [quick, full, huge] as SyncRun[] }));
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 111 })} />);
    const line = await screen.findByText(/left out by a date filter/);
    expect(line.textContent).toBe(
      '155,000 left out by the folder filter · 6,589 left out by a date filter · 7 not published · 3 left out by filters',
    );
    expect(screen.queryByText(/“Created by”/), 'a run too large to count each file once').toBeNull();
  });

  it.each([true, false])('counts what is not published apart from the filters while a sync runs (full: %s)', async (full) => {
    const run = {
      ...finishedRun(1), full, phase: 'content', outcome: undefined, finishedAt: undefined, filteredByReason: { unpublished: 40, date: 2 },
      counts: { found: 3, new: 3, changed: 0, unchanged: 0, removedCounted: 0, filtered: 42, containers: 1 },
    } as unknown as SyncRun;
    getConnectorProgress.mockResolvedValue({ ...idleProgress({ lastRun: null, recentRuns: [] }), status: 'SYNCING', run });
    renderInTheme(
      <OverviewTab instance={makeInstance({ isActive: true, status: 'SYNCING', lastSyncSummary: { unpublished: 9 } })} stats={null} />
    );
    expect((await screen.findByText('Not published')).parentElement?.textContent).toContain('40');
    expect(screen.getByText('Left out by filters').parentElement?.textContent).toContain('2');
    expect(screen.queryAllByText(/left out by a date filter/).map((line) => line.textContent), 'a quick sync sees only what changed')
      .toEqual(full ? ['40 not published · 2 left out by a date filter'] : []);
    expect(screen.queryByText(/aren't published in SharePoint/), 'the count of the sync before').toBeNull();
  });

  it('opens the failed records in the knowledge base', () => {
    const instance = makeInstance({ isActive: true });
    useConnectorsStore.setState({ isInstancePanelOpen: true, selectedInstance: instance });
    renderInTheme(<OverviewTab instance={instance} stats={stats({ COMPLETED: 5, FAILED: 3 })} />);

    fireEvent.click(section('Needs attention').getByRole('button', { name: 'View records' }));

    expect(routerPush).toHaveBeenCalledWith(
      '/knowledge-base?view=all-records&connectorIds=conn-1&indexingStatus=FAILED&expected=3'
    );
    expect(useConnectorsStore.getState().isInstancePanelOpen).toBe(false);
  });

  it('links a row to its records only when the status alone picks them out', () => {
    const data = stats({ COMPLETED: 5, FAILED: 5, ENABLE_MULTIMODAL_MODELS: 1 });
    data.byReason = [
      { indexingStatus: 'FAILED', reason: 'Access denied', count: 3 },
      { indexingStatus: 'FAILED', reason: 'Temporary problem', count: 2 },
      { indexingStatus: 'ENABLE_MULTIMODAL_MODELS', reason: null, count: 1 },
    ];
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={data} />);

    const links = section('Needs attention').getAllByRole('button', { name: 'View records' });
    // One for the whole list, one for the only multimodal row; none for the two failure reasons.
    expect(links).toHaveLength(2);
    fireEvent.click(links[0]);
    expect(routerPush).toHaveBeenLastCalledWith(
      '/knowledge-base?view=all-records&connectorIds=conn-1&indexingStatus=FAILED%2CENABLE_MULTIMODAL_MODELS&expected=6'
    );
    fireEvent.click(links[1]);
    expect(routerPush).toHaveBeenLastCalledWith(
      '/knowledge-base?view=all-records&connectorIds=conn-1&indexingStatus=ENABLE_MULTIMODAL_MODELS&expected=1'
    );
  });

  it('hides the sync actions while sync is off', () => {
    renderInTheme(
      <OverviewTab instance={makeInstance({ isActive: false })} stats={stats({ FAILED: 3 })} />
    );
    expect(screen.queryByRole('button', { name: /Sync now/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /Reindex failed/ })).toBeNull();
  });
});

describe('OverviewTab: one place for each thing', () => {
  it('lists each failure by its reason, once, with the records behind it', () => {
    const data = stats({ COMPLETED: 5, FAILED: 3 });
    data.byReason = [
      { indexingStatus: 'FAILED', reason: 'Access to this item was denied by Jira.', count: 2 },
      { indexingStatus: 'FAILED', reason: 'PipesHub had a temporary problem while indexing this file.', count: 1 },
      { indexingStatus: 'EMPTY', reason: null, count: 4 },
    ];
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={data} />);

    const attention = section('Needs attention');
    expect(attention.getByText('Access to this item was denied by Jira.')).toBeTruthy();
    expect(attention.getByText('PipesHub had a temporary problem while indexing this file.')).toBeTruthy();
    // The reason is the row; the status is not repeated above each one.
    expect(attention.queryByText("Couldn't be indexed")).toBeNull();
    expect(attention.queryByText('Empty')).toBeNull();
    // The breakdown of what is not indexed is a detail, shown on request.
    expect(section('Records').queryByText('Empty')).toBeNull();
    fireEvent.click(section('Records').getByRole('button', { name: 'Show details' }));
    expect(section('Records').getByText('Empty')).toBeTruthy();
    expect(screen.getAllByText('Needs attention')).toHaveLength(1);
  });

  it('keeps AI enrichment failures out of Needs attention and the status line, with the retry under the details', async () => {
    const data = stats({ COMPLETED: 9 });
    data.stats.extractionStatus = { COMPLETED: 2, FAILED: 7 } as ConnectorStatsResponse['data']['stats']['extractionStatus'];
    getConnectorProgress.mockResolvedValue(idleProgress());
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={data} />);

    expect(await screen.findByText(/^Up to date/)).toBeTruthy();
    expect(screen.queryByText(/AI summary/)).toBeNull();
    expect(screen.queryByText('Needs attention')).toBeNull();
    showDetails();
    expect(screen.getByRole('button', { name: /Retry failed classification \(7\)/ })).toBeTruthy();
  });

  it('starts with the three biggest problems and shows the rest on request', () => {
    const data = stats({ COMPLETED: 5, FAILED: 10 });
    data.byReason = [5, 4, 3, 2, 1].map((count) => ({ indexingStatus: 'FAILED', reason: `Reason ${count}`, count }));
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={data} />);

    const attention = section('Needs attention');
    expect(attention.getByText('Reason 5')).toBeTruthy();
    expect(attention.getByText('Reason 4')).toBeTruthy();
    expect(attention.getByText('Reason 3')).toBeTruthy();
    expect(attention.queryByText('Reason 2')).toBeNull();

    fireEvent.click(attention.getByRole('button', { name: 'Show all 5' }));
    expect(attention.getByText('Reason 2')).toBeTruthy();
    expect(attention.getByText('Reason 1')).toBeTruthy();
  });

  it('shows no section to attend to when nothing needs it', () => {
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 5 })} />);
    expect(screen.queryByText('Needs attention')).toBeNull();
  });

  it('says how long indexing will take only while records are waiting', async () => {
    getConnectorProgress.mockResolvedValue(idleProgress());
    const { unmount } = renderInTheme(
      <OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 5 })} />
    );
    await screen.findByText('Recent syncs');
    expect(screen.queryByText('No estimate yet')).toBeNull();
    unmount();

    getConnectorProgress.mockResolvedValue(
      idleProgress({ indexing: { waiting: 4, inProgress: 1, failed: 0, indexedRecently: 0, perMinute: 0, etaSeconds: null, waitingInLine: false } })
    );
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 9, QUEUED: 5 })} />);
    expect(await section('Records').findByText('No estimate yet')).toBeTruthy();
    expect(section('Records').getByText('5')).toBeTruthy();
  });

  it('shows the last three syncs and the rest on request', async () => {
    getConnectorProgress.mockResolvedValue(idleProgress());
    renderInTheme(<OverviewTab instance={makeInstance({ isActive: true })} stats={stats({ COMPLETED: 5 })} />);

    await screen.findByText('Recent syncs');
    const history = section('Recent syncs');
    expect(history.getAllByText(/ found · /)).toHaveLength(3);

    fireEvent.click(history.getByRole('button', { name: 'Show all 5' }));
    expect(history.getAllByText(/ found · /)).toHaveLength(5);
    fireEvent.click(history.getByRole('button', { name: 'Show fewer' }));
    expect(history.getAllByText(/ found · /)).toHaveLength(3);
  });

  it('lists a permission problem once, in the permissions notice', async () => {
    signInAs('admin');
    const permission: PermissionStatus = {
      asOf: '2026-11-11T12:00:00+00:00',
      state: 'healthy',
      reachWithinMinutes: 60,
      serving: { current: true, served: true },
      lastPermissionSync: { finishedAt: '2026-11-11T11:02:09+00:00', outcome: 'succeeded' },
      pending: { roots: 0, unreadable: false, oldestChangesAgo: null },
      coverage: { records: 120, stale: 3 },
      attention: ['stale_points'],
      warnings: [],
    };
    getPermissionStatus.mockResolvedValue(permission);
    renderInTheme(
      <SWRConfig value={{ provider: () => new Map(), dedupingInterval: 0 }}>
        <OverviewTab instance={makeInstance({ isActive: true, scope: 'team' })} stats={stats({ COMPLETED: 5 })} />
      </SWRConfig>
    );

    const problem = 'Some items could not be checked by the faster search and are found by the classic search instead.';
    await screen.findByText(problem);
    expect(within(screen.getByTestId('permission-freshness')).getByText(problem)).toBeTruthy();
    expect(screen.getAllByText(problem)).toHaveLength(1);
    signOut();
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
    showDetails();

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
    showDetails();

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
    showDetails();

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
    showDetails();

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
    showDetails();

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
    showDetails();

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
    showDetails();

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
    await waitFor(() => expect(getUserAccessRoster).toHaveBeenCalledWith('conn-1', { q: undefined, offset: 0, limit: 20 }));
  });
});
