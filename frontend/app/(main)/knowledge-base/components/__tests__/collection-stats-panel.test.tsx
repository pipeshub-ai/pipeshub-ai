import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { act, screen, fireEvent, cleanup, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';

// These tests are about other behaviour; group permissions grant everything.
vi.mock('@/config', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/config')>()),
  useUserPermission: () => true,
}));

const reindexKnowledgeBase = vi.fn();
const getCollectionStats = vi.fn();
vi.mock('../../api', () => ({
  KnowledgeBaseApi: {
    reindexKnowledgeBase: (...args: unknown[]) => reindexKnowledgeBase(...args),
    getCollectionStats: (...args: unknown[]) => getCollectionStats(...args),
  },
}));
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/(main)/workspace/components/workspace-right-panel', () => ({
  WorkspaceRightPanel: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
}));

import { CollectionStatsPanel } from '../collection-stats-panel';
import { setAdminRefusals } from '@/lib/api/admin-refusals';
import { useKnowledgeBaseStore } from '../../store';
import type { ConnectorStatsResponse, ExtractionStatusCounts } from '../../../workspace/connectors/types';
import {
  installDomShims,
  renderInTheme,
  toastTitles,
  clearToasts,
} from '../../../workspace/connectors/__tests__/fixtures';

function stats(
  extractionStatus?: ExtractionStatusCounts,
  entitiesStatus?: ExtractionStatusCounts
): ConnectorStatsResponse['data'] {
  return {
    orgId: 'org-1',
    connectorId: 'kb-1',
    origin: 'UPLOAD',
    stats: {
      total: 5,
      indexingStatus: { COMPLETED: 5 } as unknown as ConnectorStatsResponse['data']['stats']['indexingStatus'],
      ...(extractionStatus ? { extractionStatus } : {}),
      ...(entitiesStatus ? { entitiesStatus } : {}),
    },
    byRecordType: [],
  };
}

function openWith(data: ConnectorStatsResponse['data']) {
  getCollectionStats.mockResolvedValue({ success: true, data });
  useKnowledgeBaseStore.getState().openCollectionStatsPanel('kb-1', 'Docs');
  renderInTheme(<CollectionStatsPanel />);
}

// Retries live inside the Data extraction with AI section, which starts collapsed.
const openEnrichment = async () =>
  fireEvent.click(await screen.findByRole('button', { name: /Data extraction with AI/ }));

const disabled = (name: RegExp) => (screen.getByRole('button', { name }) as HTMLButtonElement).disabled;

beforeEach(() => {
  installDomShims();
  useKnowledgeBaseStore.getState().reset();
  clearToasts();
  reindexKnowledgeBase.mockReset().mockResolvedValue({});
  getCollectionStats.mockReset();
  vi.spyOn(console, 'error').mockImplementation(() => {});
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('CollectionStatsPanel: work in progress', () => {
  const withIndexing = (counts: Record<string, number>) => {
    const data = stats();
    data.stats.indexingStatus = counts as unknown as typeof data.stats.indexingStatus;
    return data;
  };

  it('keeps the numbers current while files are queued, and stops when none is', async () => {
    vi.useFakeTimers();
    try {
      openWith(withIndexing({ QUEUED: 3, COMPLETED: 2 }));
      await act(() => vi.advanceTimersByTimeAsync(0));
      expect(getCollectionStats).toHaveBeenCalledTimes(1);

      getCollectionStats.mockResolvedValue({ success: true, data: withIndexing({ QUEUED: 0, COMPLETED: 5 }) });
      await act(() => vi.advanceTimersByTimeAsync(3_000));
      expect(getCollectionStats).toHaveBeenCalledTimes(2);
      expect(useKnowledgeBaseStore.getState().collectionStats['kb-1']?.stats.indexingStatus.COMPLETED).toBe(5);

      await act(() => vi.advanceTimersByTimeAsync(120_000));
      expect(getCollectionStats).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('CollectionStatsPanel: entity extraction retry', () => {
  it('hides the retry when no record failed entity extraction', async () => {
    openWith(stats({ COMPLETED: 5 }, { COMPLETED: 5, FAILED: 0 }));
    await openEnrichment();

    await waitFor(() => expect(screen.getByText('Records status')).toBeTruthy());
    expect(screen.queryByRole('button', { name: /Retry failed entity extraction/ })).toBeNull();
  });

  it('re-runs only the entities stage for failed records and refreshes the numbers', async () => {
    openWith(stats({ COMPLETED: 5 }, { FAILED: 3 }));
    await openEnrichment();

    fireEvent.click(await screen.findByRole('button', { name: /Retry failed entity extraction \(3\)/ }));

    await waitFor(() => expect(reindexKnowledgeBase).toHaveBeenCalledWith('kb-1', ['FAILED'], ['entities']));
    await waitFor(() => expect(toastTitles()).toContain('Entity extraction retry queued'));
    await waitFor(() => expect(getCollectionStats).toHaveBeenCalledTimes(2));
  });

  it('reports a failed retry', async () => {
    reindexKnowledgeBase.mockRejectedValue(new Error('nope'));
    openWith(stats({ COMPLETED: 5 }, { FAILED: 3 }));
    await openEnrichment();

    fireEvent.click(await screen.findByRole('button', { name: /Retry failed entity extraction \(3\)/ }));

    await waitFor(() => expect(toastTitles()).toContain('Failed to retry entity extraction'));
  });

  it('says a refusal only an admin can lift in the server words', async () => {
    const said = 'Ask an admin to lift this, then reindex.';
    setAdminRefusals({ isRunCode: () => false, isRefusedCall: ({ statusCode }) => statusCode === 402 });
    reindexKnowledgeBase.mockRejectedValue({ statusCode: 402, message: said });
    openWith(stats({ COMPLETED: 5 }, { FAILED: 3 }));
    await openEnrichment();

    fireEvent.click(await screen.findByRole('button', { name: /Retry failed entity extraction \(3\)/ }));

    await waitFor(() => expect(toastTitles()).toContain(said));
    setAdminRefusals(undefined);
  });

  it('keeps the classification retry disabled while the entity retry runs', async () => {
    let finish: (value: unknown) => void = () => {};
    reindexKnowledgeBase.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    openWith(stats({ FAILED: 2 }, { FAILED: 3 }));
    await openEnrichment();

    fireEvent.click(await screen.findByRole('button', { name: /Retry failed entity extraction \(3\)/ }));

    await waitFor(() => expect(disabled(/Retry failed classification \(2\)/)).toBe(true));
    expect(disabled(/Retry failed entity extraction \(3\)/)).toBe(true);

    finish({});
    await waitFor(() => expect(disabled(/Retry failed classification \(2\)/)).toBe(false));
  });
});
