import React from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import { useSWRConfig, type ScopedMutator } from 'swr';
import { SWR_NS } from '@/lib/api/swr-cache';
import { refused, renderWithCache } from './fixtures';
import { useToastStore } from '@/lib/store/toast-store';

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), delete: vi.fn() }));
vi.mock('@/lib/api', () => ({ apiClient: http }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

import { FullSyncSection } from '../full-sync-section';

const hold = { holdId: 'h-1', reason: 'source_empty', notSeen: { items: 3, containers: 1, groups: 2 }, badIds: ["'a '"] };
const url = '/api/v1/connectors/src-1/ingest-admin/full-sync';

beforeEach(() => {
  http.get.mockReset().mockResolvedValue({ data: { held: { state: 'held', hold } } });
  http.post.mockReset().mockResolvedValue({ data: {} });
  useToastStore.setState({ toasts: [] });
});

const titles = () => useToastStore.getState().toasts.map((t) => t.title);

describe('FullSyncSection', () => {
  it('shows nothing when no full sync waits', async () => {
    http.get.mockResolvedValue({ data: { held: null } });
    renderWithCache(<FullSyncSection sourceId="src-1" />);
    await waitFor(() => expect(http.get).toHaveBeenCalled());
    expect(screen.queryByTestId('custom-source-held-sync')).toBeNull();
  });

  it('says when the last full sync failed', async () => {
    http.get.mockResolvedValue({ data: { held: null, failed: { state: 'failed' } } });
    renderWithCache(<FullSyncSection sourceId="src-1" />);
    const box = await screen.findByTestId('custom-source-failed-sync');
    expect(box.textContent).toContain('The last full sync failed');
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('says what was not sent and names the ids that cannot be saved', async () => {
    renderWithCache(<FullSyncSection sourceId="src-1" />);
    const box = await screen.findByTestId('custom-source-held-sync');
    expect(box.textContent).toContain('items 3, folders 1, groups 2');
    expect(box.textContent).toContain("'a '");
  });

  it('asks before approving, and sends the decision for that hold', async () => {
    renderWithCache(<FullSyncSection sourceId="src-1" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Approve removal' }));
    const ask = await screen.findByRole('alertdialog');
    expect(http.post).not.toHaveBeenCalled();
    fireEvent.click(within(ask).getByRole('button', { name: 'Approve removal' }));
    await waitFor(() => expect(titles()).toContain('Removal approved'));
    expect(http.post).toHaveBeenCalledWith(`${url}/h-1/decision`, { decision: 'approve' }, expect.anything());
  });

  it('approves the hold the dialog was opened for, not one read since', async () => {
    http.post.mockRejectedValue(refused(409));
    let mutate!: ScopedMutator;
    const Probe = () => {
      ({ mutate } = useSWRConfig());
      return null;
    };
    renderWithCache(
      <>
        <FullSyncSection sourceId="src-1" />
        <Probe />
      </>,
    );
    fireEvent.click(await screen.findByRole('button', { name: 'Approve removal' }));
    const ask = await screen.findByRole('alertdialog');
    http.get.mockResolvedValue({ data: { held: { state: 'held', hold: { ...hold, holdId: 'h-2', badIds: ['other'] } } } });
    await mutate([SWR_NS.customSources, 'full-sync', 'src-1']);
    await waitFor(() => expect(screen.getByTestId('custom-source-held-sync').textContent).toContain('other'));
    fireEvent.click(within(ask).getByRole('button', { name: 'Approve removal' }));
    await waitFor(() => expect(titles()).toContain('What waits for a decision has changed. Check it and decide again.'));
    expect(http.post).toHaveBeenCalledWith(`${url}/h-1/decision`, { decision: 'approve' }, expect.anything());
  });

  it('does not call a removal approved when the full sync has stopped', async () => {
    http.post.mockResolvedValue({ data: { state: 'stopped' } });
    renderWithCache(<FullSyncSection sourceId="src-1" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Approve removal' }));
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Approve removal' }));
    await waitFor(() => expect(titles()).toContain('Nothing was removed. Start a new full sync from your program.'));
    expect(titles()).not.toContain('Removal approved');
  });

  it('keeps everything without asking, and says when what waits has changed', async () => {
    http.post.mockRejectedValue(refused(409));
    renderWithCache(<FullSyncSection sourceId="src-1" />);
    fireEvent.click(await screen.findByRole('button', { name: "Don't remove" }));
    await waitFor(() => expect(titles()).toContain('What waits for a decision has changed. Check it and decide again.'));
    expect(http.post).toHaveBeenCalledWith(`${url}/h-1/decision`, { decision: 'reject' }, expect.anything());
  });

  it('offers no decision while read-only', async () => {
    renderWithCache(<FullSyncSection sourceId="src-1" readOnly />);
    await screen.findByTestId('custom-source-held-sync');
    expect(screen.queryByRole('button')).toBeNull();
  });
});
