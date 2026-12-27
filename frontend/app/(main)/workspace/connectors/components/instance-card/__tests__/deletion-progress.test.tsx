import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { screen, cleanup, waitFor } from '@testing-library/react';
import { SWRConfig } from 'swr';
import '@/lib/__tests__/test-i18n';

const getDeletionStatus = vi.fn();
vi.mock('../../../api', () => ({
  ConnectorsApi: { getDeletionStatus: (...a: unknown[]) => getDeletionStatus(...a) },
}));

import { DeletionProgress, DELETION_POLL_MS, removalStarted } from '../deletion-progress';
import { useAuthStore } from '@/config';
import { useConnectorsStore } from '../../../store';
import { useToastStore } from '@/lib/store/toast-store';
import { installDomShims, renderInTheme, makeInstance } from '../../../__tests__/fixtures';
import type { ConnectorDeletionStatus } from '../../../types';

const instance = makeInstance({ _key: 'c1', name: 'Team Drive', status: 'DELETING' });
const deleting = (over: Partial<ConnectorDeletionStatus> = {}): ConnectorDeletionStatus => ({
  connectorId: 'c1',
  status: 'DELETING',
  startedAt: Date.now() - 5 * 60_000,
  recordsLeft: 1234,
  retry: null,
  ...over,
});
const notFound = Object.assign(new Error('gone'), { statusCode: 404 });

function renderProgress() {
  return renderInTheme(
    <SWRConfig value={{ provider: () => new Map(), dedupingInterval: 0 }}>
      <DeletionProgress instance={instance} />
    </SWRConfig>
  );
}
/** Signs in as the server does: an access token carrying the user id, and no `user` object until it is fetched. */
const signIn = (userId: string) =>
  useAuthStore.setState({
    accessToken: `h.${btoa(JSON.stringify({ userId })).replace(/=+$/, '')}.s`,
    user: null,
  });
const toasts = () => useToastStore.getState().toasts.map((t) => [t.variant, t.title]);

beforeEach(() => {
  installDomShims();
  getDeletionStatus.mockReset();
  removalStarted.clear();
  signIn('u1');
  useToastStore.setState({ toasts: [] });
  useConnectorsStore.setState({ activeConnectors: [instance], instances: [instance], deletedInstanceIds: [] });
});
afterEach(cleanup);

describe('DeletionProgress', () => {
  it('shows the records left and when the removal started', async () => {
    getDeletionStatus.mockResolvedValue(deleting());
    renderProgress();
    expect(await screen.findByText(/Records left: 1,234 · started 5 minutes ago/)).toBeTruthy();
    expect(screen.queryByText(/Retrying automatically/)).toBeNull();
  });

  it('says when a step is being retried', async () => {
    getDeletionStatus.mockResolvedValue(deleting({ retry: { attempts: 2, nextAttemptAt: Date.now() + 60_000 } }));
    renderProgress();
    expect(await screen.findByText(/Taking longer than usual\. Retrying automatically at/)).toBeTruthy();
  });

  it('drops the card with a "removed" toast once the connector is gone', async () => {
    getDeletionStatus.mockResolvedValueOnce(deleting()).mockRejectedValue(notFound);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderProgress();
      await screen.findByText(/Records left/);
      await vi.advanceTimersByTimeAsync(DELETION_POLL_MS);
    } finally {
      vi.useRealTimers();
    }
    await waitFor(() => expect(useConnectorsStore.getState().instances).toEqual([]));
    expect(toasts()).toContainEqual(['success', 'Team Drive removed']);
  });

  it('says the removal failed and shows the connector as it is again when its status left DELETING', async () => {
    getDeletionStatus.mockResolvedValue(deleting({ status: null, recordsLeft: null, startedAt: null }));
    renderProgress();
    await waitFor(() => expect(toasts()).toContainEqual(['error', 'Team Drive could not be removed']));
    expect(useConnectorsStore.getState().instances[0].status).toBeNull();
  });

  it('keeps polling after a failed poll, and sees the removal end', async () => {
    removalStarted.mark('c1');
    getDeletionStatus
      .mockResolvedValueOnce(deleting())
      .mockRejectedValueOnce(Object.assign(new Error('down'), { statusCode: 503 }))
      .mockRejectedValue(notFound);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderProgress();
      await screen.findByText(/Records left/);
      await vi.advanceTimersByTimeAsync(DELETION_POLL_MS);
      await vi.advanceTimersByTimeAsync(DELETION_POLL_MS);
    } finally {
      vi.useRealTimers();
    }
    await waitFor(() => expect(useConnectorsStore.getState().instances).toEqual([]));
  });

  it('a removal asked for again does not reuse the last one\'s put-back answer', async () => {
    const cache = new Map();
    const mount = () =>
      renderInTheme(
        <SWRConfig value={{ provider: () => cache, dedupingInterval: 0 }}>
          <DeletionProgress instance={instance} />
        </SWRConfig>
      );
    getDeletionStatus.mockResolvedValueOnce(deleting({ status: null, recordsLeft: null, startedAt: null }));
    mount();
    await waitFor(() => expect(toasts()).toHaveLength(1));
    cleanup();
    useConnectorsStore.setState({ activeConnectors: [instance], instances: [instance] });
    getDeletionStatus.mockResolvedValue(deleting());
    mount();
    expect(await screen.findByText(/Records left/)).toBeTruthy();
    expect(toasts()).toHaveLength(1);
    expect(useConnectorsStore.getState().instances[0].status).toBe('DELETING');
  });

  it('a 404 as the first answer is gone when this tab started the removal', async () => {
    removalStarted.mark('c1');
    getDeletionStatus.mockRejectedValue(notFound);
    renderProgress();
    await waitFor(() => expect(useConnectorsStore.getState().instances).toEqual([]));
    expect(toasts()).toContainEqual(['success', 'Team Drive removed']);
    expect(removalStarted.has('c1')).toBe(false);
  });

  it('a removal another account started in this window is not this account\'s', async () => {
    removalStarted.mark('c1');
    signIn('u2');
    getDeletionStatus.mockRejectedValue(notFound);
    renderProgress();
    await waitFor(() => expect(getDeletionStatus).toHaveBeenCalled());
    expect(useConnectorsStore.getState().instances).toHaveLength(1);
    expect(toasts()).toEqual([]);
  });

  it('a removal followed under another account does not end for this one', async () => {
    getDeletionStatus.mockResolvedValueOnce(deleting()).mockRejectedValue(notFound);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderProgress();
      await screen.findByText(/Records left/);
      signIn('u2');
      await vi.advanceTimersByTimeAsync(DELETION_POLL_MS);
    } finally {
      vi.useRealTimers();
    }
    await waitFor(() => expect(getDeletionStatus).toHaveBeenCalledTimes(2));
    expect(useConnectorsStore.getState().instances).toHaveLength(1);
    expect(toasts()).toEqual([]);
  });

  it('signed out, nothing is marked and nothing matches', () => {
    removalStarted.mark('c1');
    useAuthStore.setState({ accessToken: null, user: null });
    expect(removalStarted.has('c1')).toBe(false);
    removalStarted.mark('c2');
    signIn('u1');
    expect(removalStarted.has('c2')).toBe(false);
  });

  it('a 404 before any answer, for a removal another session started, changes nothing', async () => {
    getDeletionStatus.mockRejectedValue(notFound);
    renderProgress();
    await waitFor(() => expect(getDeletionStatus).toHaveBeenCalled());
    expect(useConnectorsStore.getState().instances).toHaveLength(1);
    expect(toasts()).toEqual([]);
  });
});
