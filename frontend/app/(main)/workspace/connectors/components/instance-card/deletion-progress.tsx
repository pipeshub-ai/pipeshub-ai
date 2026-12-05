'use client';

import React, { useEffect, useRef, useState } from 'react';
import useSWR from 'swr';
import { useTranslation } from 'react-i18next';
import { Flex, Text } from '@radix-ui/themes';
import { formatDateTime, formatRelativeTime } from '@/lib/utils/formatters';
import { useToastStore } from '@/lib/store/toast-store';
import { useAuthStore } from '@/lib/store/auth-store';
import { getUserIdFromToken } from '@/lib/utils/jwt';
import type { ProcessedError } from '@/lib/api/api-error';
import { ConnectorsApi } from '../../api';
import { CONNECTOR_INSTANCE_STATUS } from '../../constants';
import { useConnectorsStore } from '../../store';
import type { Connector, ConnectorInstance } from '../../types';

export const DELETION_POLL_MS = 10_000;

/**
 * Connectors whose removal this tab started (the panel marks one on a 202): a 404 for them means gone, whatever came
 * before. Keyed by the signed-in account, so another account in the same window (the desktop app) is not affected.
 */
const removalsStartedHere = new Set<string>();
// The token, not `user`: a reload restores only the tokens. No account, no marker.
const currentAccount = (): string | null => getUserIdFromToken() ?? useAuthStore.getState().user?.id ?? null;
const removalKey = (connectorId: string): string | null => {
  const account = currentAccount();
  return account ? `${account}:${connectorId}` : null;
};
useAuthStore.subscribe((state) => {
  if (!state.accessToken) removalsStartedHere.clear();
});
export const removalStarted = {
  mark: (connectorId: string) => {
    const key = removalKey(connectorId);
    if (key) removalsStartedHere.add(key);
  },
  has: (connectorId: string) => {
    const key = removalKey(connectorId);
    return key !== null && removalsStartedHere.has(key);
  },
  forget: (connectorId: string) => {
    const key = removalKey(connectorId);
    if (key) removalsStartedHere.delete(key);
  },
  clear: () => removalsStartedHere.clear(),
};

/**
 * Shown on a card whose connector is being removed: records left, when it started, and the next retry when a step
 * keeps failing. When the connector is gone the card goes with a "removed" toast; when its status leaves DELETING the
 * removal failed and it was put back, which is said too. A 404 before any answer means the connector is gone when this
 * tab started its removal; otherwise this person may not follow the removal (only an admin or the creator may), so the
 * card stays as it is and polling stops.
 */
export function DeletionProgress({ instance }: { instance: ConnectorInstance }) {
  const { t } = useTranslation();
  const addToast = useToastStore((s) => s.addToast);
  const upsertConnectorInstance = useConnectorsStore((s) => s.upsertConnectorInstance);
  const removeConnectorInstance = useConnectorsStore((s) => s.removeConnectorInstance);
  const id = instance._key;
  const name = instance.name?.trim() || instance.type;
  const [stopped, setStopped] = useState(false);
  // The account that saw this removal under way: another account signed in meanwhile has not.
  const followedBy = useRef<string | null>(null);

  // Per mount: a removal asked for again must not start from the last one's cached answer (a put-back status).
  const [mountedAt] = useState(() => Date.now());

  const { data, error } = useSWR(
    id && !stopped ? ['connector-deletion', id, mountedAt] : null,
    () => ConnectorsApi.getDeletionStatus(id as string),
    {
      refreshInterval: DELETION_POLL_MS,
      revalidateOnFocus: false,
      // SWR runs no interval refresh while an error is cached, so a failed poll is retried here; a 404 is final.
      onErrorRetry: (err, _key, _config, revalidate, { retryCount }) => {
        if ((err as ProcessedError | undefined)?.statusCode === 404) return;
        setTimeout(() => void revalidate({ retryCount }), DELETION_POLL_MS);
      },
    }
  );
  useEffect(() => {
    if (data?.status === CONNECTOR_INSTANCE_STATUS.DELETING) followedBy.current = currentAccount();
  }, [data]);
  const notFound = (error as ProcessedError | undefined)?.statusCode === 404;
  const revertedTo = data && data.status !== CONNECTOR_INSTANCE_STATUS.DELETING ? data.status : undefined;

  useEffect(() => {
    if (!id || !notFound) return;
    setStopped(true);
    const followed = followedBy.current !== null && followedBy.current === currentAccount();
    if (!followed && !removalStarted.has(id)) return;
    removalStarted.forget(id);
    removeConnectorInstance(id);
    addToast({ variant: 'success', title: t('workspace.connectors.removeInstanceDialog.removedTitle', { name }) });
  }, [id, notFound, name, removeConnectorInstance, addToast, t]);

  useEffect(() => {
    if (!id || revertedTo === undefined) return;
    setStopped(true);
    removalStarted.forget(id);
    upsertConnectorInstance({ _key: id, status: revertedTo } as Connector);
    addToast({
      variant: 'error',
      title: t('workspace.connectors.removeInstanceDialog.revertedTitle', { name }),
      description: t('workspace.connectors.removeInstanceDialog.revertedDescription'),
    });
  }, [id, revertedTo, name, upsertConnectorInstance, addToast, t]);

  if (data?.status !== CONNECTOR_INSTANCE_STATUS.DELETING) return null;
  const started = formatRelativeTime(data.startedAt);
  return (
    <Flex direction="column" gap="1" role="status" aria-live="polite">
      <Text size="1" style={{ color: 'var(--gray-11)' }}>
        {data.recordsLeft === null
          ? t('workspace.connectors.instanceCard.removalStarted', { time: started })
          : t('workspace.connectors.instanceCard.removalProgress', {
              records: data.recordsLeft.toLocaleString(),
              time: started,
            })}
      </Text>
      {data.retry && (
        <Text size="1" style={{ color: 'var(--amber-11)' }}>
          {data.retry.nextAttemptAt
            ? t('workspace.connectors.instanceCard.removalRetrying', { time: formatDateTime(data.retry.nextAttemptAt) })
            : t('workspace.connectors.instanceCard.removalRetryingSoon')}
        </Text>
      )}
    </Flex>
  );
}
