import React from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, screen, waitFor } from '@testing-library/react';
import { refused, renderWithCache } from './fixtures';

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), delete: vi.fn() }));
vi.mock('@/lib/api', () => ({ apiClient: http }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));

import { isFallingBehind, ProblemsSection, SourceStatus } from '../source-status';

const indexing = (over: Record<string, unknown> = {}) => ({
  waiting: 0,
  inProgress: 0,
  failed: 0,
  indexedRecently: 0,
  perMinute: 0,
  etaSeconds: null,
  waitingInLine: false,
  ...over,
});

/** The groups are the server's sums; the card shows them as sent. */
const counted = (total: number, indexed = 0, indexing = 0, failed = 0) => ({
  total,
  indexed,
  indexing,
  failed,
  indexingStatus: {},
});
const SOME = counted(12, 7, 4, 1);

/** `recordCounts: null` leaves the field out, as a server that does not count this source would. */
function answers({ recordCounts = SOME as ReturnType<typeof counted> | null, progress = indexing() } = {}) {
  http.get.mockImplementation(async (url: string) => {
    // What the stats walk gives for records under no container: nothing. The card must not use it.
    if (url.endsWith('/stats')) return { data: { data: { stats: { total: 0, indexingStatus: {} } } } };
    return { data: { data: { indexing: progress, ...(recordCounts ? { recordCounts } : {}) } } };
  });
}

const figure = (name: string) => screen.getByTestId(`custom-source-count-${name}`).textContent;

beforeEach(() => {
  http.get.mockReset();
});

describe('SourceStatus', () => {
  it('shows the counts', async () => {
    answers();
    renderWithCache(<SourceStatus sourceId="src-1" />);
    expect(await screen.findByTestId('custom-source-count-items')).toBeTruthy();
    expect([figure('items'), figure('indexed'), figure('waiting'), figure('failed')]).toEqual([
      'Records12',
      'Indexed7',
      'Waiting or indexing4',
      'Failed1',
    ]);
    expect(screen.queryByText(/falling behind/)).toBeNull();
    expect(screen.queryByText(/Nothing has arrived/)).toBeNull();
    expect(http.get.mock.calls.map(([url]) => url)).toEqual([expect.stringMatching(/\/progress$/)]);
  });

  it('shows the rest as not indexed, so the figures add up', async () => {
    answers({ recordCounts: counted(13, 5, 3, 1) });
    renderWithCache(<SourceStatus sourceId="src-1" />);
    expect(await screen.findByTestId('custom-source-count-items')).toBeTruthy();
    expect(['items', 'indexed', 'waiting', 'failed', 'notIndexed'].map(figure)).toEqual([
      'Records13',
      'Indexed5',
      'Waiting or indexing3',
      'Failed1',
      'Not indexed4',
    ]);
  });

  it('shows no figures and does not say nothing arrived when the answer has no counts', async () => {
    answers({ recordCounts: null });
    renderWithCache(<SourceStatus sourceId="src-1" />);
    await waitFor(() => expect(screen.queryByTestId('custom-source-count-items')).toBeNull());
    await waitFor(() => expect(http.get).toHaveBeenCalled());
    await act(async () => {});
    expect(screen.queryByTestId('custom-source-count-items')).toBeNull();
    expect(screen.queryByText(/Nothing has arrived/)).toBeNull();
    expect(screen.queryByText(/^Records$/)).toBeNull();
  });

  it('says when nothing has arrived', async () => {
    answers({ recordCounts: counted(0) });
    renderWithCache(<SourceStatus sourceId="src-1" />);
    expect(await screen.findByText(/Nothing has arrived yet/)).toBeTruthy();
  });

  it('notices when indexing falls behind', async () => {
    answers({ progress: indexing({ waiting: 5000, etaSeconds: 7200, perMinute: 2 }) });
    renderWithCache(<SourceStatus sourceId="src-1" />);
    expect(await screen.findByText('Indexing is falling behind: 5000 records are waiting.')).toBeTruthy();
  });

  it('says that indexing is paused, not that it falls behind', async () => {
    answers({ progress: indexing({ waiting: 7, waitingInLine: true, onHold: true }) });
    renderWithCache(<SourceStatus sourceId="src-1" />);
    expect(await screen.findByText(/7 waiting\. Indexing is paused/)).toBeTruthy();
    expect(screen.queryByText(/falling behind/)).toBeNull();
  });

  it('says nothing of a pause when nothing waits', async () => {
    answers({ progress: indexing({ onHold: true }) });
    renderWithCache(<SourceStatus sourceId="src-1" />);
    expect(await screen.findByTestId('custom-source-count-items')).toBeTruthy();
    expect(screen.queryByText(/paused/)).toBeNull();
  });

  it('shows a failed read, not zeros', async () => {
    http.get.mockRejectedValue(refused(500));
    renderWithCache(<SourceStatus sourceId="src-1" />);
    expect(await screen.findByRole('button', { name: 'Try again' })).toBeTruthy();
    expect(screen.queryByTestId('custom-source-count-items')).toBeNull();
  });
});

describe('isFallingBehind', () => {
  it.each([
    ['nothing waits', indexing(), false],
    ['the estimate is short', indexing({ waiting: 10, etaSeconds: 60, perMinute: 10 }), false],
    ['work is under way with no estimate', indexing({ waiting: 10, inProgress: 2 }), false],
    ['the estimate is over an hour', indexing({ waiting: 10, etaSeconds: 3601, perMinute: 1 }), true],
    ['things wait and nothing moves', indexing({ waiting: 10 }), true],
    ['indexing is paused', indexing({ waiting: 10, etaSeconds: 3601, onHold: true }), false],
    ['there is no answer', undefined, false],
  ])('when %s', (_name, value, behind) => {
    expect(isFallingBehind(value)).toBe(behind);
  });
});

describe('ProblemsSection', () => {
  const problem = (id: string) => ({ entity: 'item', id, code: 'indexing_failed', message: `${id} could not be read.`, at: '2026-12-25T10:00:00Z' });

  it('lists problems page by page', async () => {
    http.get.mockImplementation(async (_url: string, config: { params?: { cursor: string } }) => ({
      data: config.params
        ? { problems: [problem('b')], nextCursor: null, hasMore: false }
        : { problems: [problem('a')], nextCursor: 'c1', hasMore: true },
    }));
    renderWithCache(<ProblemsSection sourceId="src-1" />);

    fireEvent.click(await screen.findByRole('button', { name: 'Show more' }));
    expect(await screen.findByText('b could not be read.')).toBeTruthy();
    expect(screen.getByText('a could not be read.')).toBeTruthy();
    expect(http.get).toHaveBeenCalledWith(expect.any(String), { params: { cursor: 'c1' }, suppressErrorToast: true });
    expect(screen.queryByRole('button', { name: 'Show more' })).toBeNull();
  });

  it('says there are none only when the answer says so', async () => {
    http.get.mockResolvedValue({ data: { problems: [], nextCursor: null, hasMore: false } });
    renderWithCache(<ProblemsSection sourceId="src-1" />);
    expect(await screen.findByText('No problems.')).toBeTruthy();
  });

  it('never says there are none when the read failed', async () => {
    http.get.mockRejectedValue(refused(500));
    renderWithCache(<ProblemsSection sourceId="src-1" />);
    expect(await screen.findByRole('button', { name: 'Try again' })).toBeTruthy();
    expect(screen.queryByText('No problems.')).toBeNull();
  });
});
