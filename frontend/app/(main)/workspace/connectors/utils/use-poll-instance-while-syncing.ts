'use client';

import { useEffect } from 'react';
import { isGoneError } from '@/lib/api/api-error';
import { revalidateSwrKey } from '@/lib/api/swr-cache';
import { ACTIVE_PERSONAL_CONNECTORS_KEY, ACTIVE_TEAM_CONNECTORS_KEY } from '../cache-keys';
import { CONNECTOR_INSTANCE_STATUS } from '../constants';
import { refreshConnectorInstanceDetails } from './refresh-instance-details';

// A queued sync usually starts within seconds, so poll often at first and back off to once a minute.
const FIRST_POLL_MS = 5_000;
const MAX_POLL_MS = 60_000;

function isSyncInProgressStatus(status?: string | null): boolean {
  const normalized = (status ?? CONNECTOR_INSTANCE_STATUS.IDLE).toUpperCase();
  return (
    normalized === CONNECTOR_INSTANCE_STATUS.SYNCING ||
    normalized === CONNECTOR_INSTANCE_STATUS.FULL_SYNCING ||
    // Queued too, or the card would never notice the sync actually starting.
    normalized === CONNECTOR_INSTANCE_STATUS.QUEUED
  );
}

/** Refetch one instance while its backend status is QUEUED / SYNCING / FULL_SYNCING: after 5 s, doubling up to every minute. A refusal (403/404) ends it. */
export function usePollInstanceWhileSyncing(
  connectorId: string | undefined,
  status?: string | null
): void {
  const syncing = Boolean(connectorId) && isSyncInProgressStatus(status);
  // The cached list may predate this sync. Reused as it is, a page reopened within its minute would show the instance
  // idle and not poll it.
  useEffect(() => {
    if (!syncing) return;
    return () => {
      revalidateSwrKey(ACTIVE_TEAM_CONNECTORS_KEY);
      revalidateSwrKey(ACTIVE_PERSONAL_CONNECTORS_KEY);
    };
  }, [syncing]);

  useEffect(() => {
    if (!connectorId || !isSyncInProgressStatus(status)) {
      return;
    }

    let delay = FIRST_POLL_MS;
    let timeoutId: number;
    const poll = () => {
      void refreshConnectorInstanceDetails(connectorId).catch((error: unknown) => {
        // Gone or no longer the caller's to open: asking again only repeats the error toast. Other failures may pass.
        if (isGoneError(error)) window.clearTimeout(timeoutId);
      });
      delay = Math.min(delay * 2, MAX_POLL_MS);
      timeoutId = window.setTimeout(poll, delay);
    };
    timeoutId = window.setTimeout(poll, delay);

    return () => {
      window.clearTimeout(timeoutId);
    };
  }, [connectorId, status]);
}
