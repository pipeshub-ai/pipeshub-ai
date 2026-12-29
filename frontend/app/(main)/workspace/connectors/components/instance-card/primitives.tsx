'use client';

import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text, Tooltip } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';
import { useToastStore } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { runConnectorResync, stopConnectorSync } from '../../utils/connector-sync-actions';
import { localFsDesktopToast } from '../../utils/local-fs-helpers';
import { CONNECTOR_INSTANCE_STATUS } from '../../constants';

/**
 * A sync the backend is running right now, as opposed to the optimistic
 * "syncing" a button shows for a couple of seconds after being clicked.
 */
export function isSyncRunning(status?: string | null): boolean {
  const normalized = (status ?? '').toUpperCase();
  return (
    normalized === CONNECTOR_INSTANCE_STATUS.SYNCING ||
    normalized === CONNECTOR_INSTANCE_STATUS.FULL_SYNCING ||
    // Queued counts as in progress for the controls: a second request would be
    // refused, and Stop is what cancels the queued one.
    normalized === CONNECTOR_INSTANCE_STATUS.QUEUED
  );
}

/** One label and its value, side by side; one under the other on a phone. */
export const InfoRow = React.forwardRef<
  HTMLDivElement,
  { label: React.ReactNode; children?: React.ReactNode } & Omit<React.HTMLAttributes<HTMLDivElement>, 'color'>
>(function InfoRow({ label, children, ...rest }, ref) {
  return (
    <Flex
      ref={ref}
      {...rest}
      direction={{ initial: 'column', sm: 'row' }}
      align={{ initial: 'start', sm: 'center' }}
      gap={{ initial: '1', sm: '4' }}
      style={{ minHeight: 'var(--space-5)' }}
    >
      <Text size="1" weight="medium" style={{ color: 'var(--text-secondary)', width: 164, flexShrink: 0 }}>
        {label}
      </Text>
      {typeof children === 'string' ? (
        <Text size="2" style={{ color: 'var(--text-primary)', minWidth: 0, overflowWrap: 'anywhere' }}>
          {children}
        </Text>
      ) : (
        children
      )}
    </Flex>
  );
});

// ========================================
// SyncButton
// ========================================

type SyncState = 'idle' | 'syncing' | 'failed';

/** Self-contained button that triggers resync API and manages its own state */
export function SyncButton({
  connectorId,
  connectorType,
  status,
}: {
  connectorId: string;
  /** Registry connector type (e.g. "Google Drive"), not the instance display name */
  connectorType: string;
  /** Instance status from the backend; drives the swap to Stop. */
  status?: string | null;
}) {
  const { t } = useTranslation();
  const [state, setState] = useState<SyncState>('idle');
  const addToast = useToastStore((s) => s.addToast);

  const handleClick = async () => {
    if (state === 'syncing') return;
    setState('syncing');
    try {
      const outcome = await runConnectorResync({ connectorId, connectorType });
      if (outcome.kind === 'requires-desktop') {
        setState('idle');
        addToast(localFsDesktopToast(outcome));
        return;
      }
      addToast({ variant: 'success', title: 'Sync started' });
      await new Promise((resolve) => setTimeout(resolve, 2000));
      setState('idle');
    } catch (error) {
      console.error('Sync failed', { connectorId, error });
      await new Promise((resolve) => setTimeout(resolve, 2000));
      setState('failed');
      toastApiFailure(error, t('workspace.connectors.toasts.syncError'));
    }
  };

  // Declared after the hooks above so hook order stays stable across renders.
  const normalized = (status ?? '').toUpperCase();
  if (
    normalized === CONNECTOR_INSTANCE_STATUS.SYNCING ||
    // Queued is stoppable for the same reason it is visible: a sync is owed.
    // Without this the button invites a second request the API then refuses.
    normalized === CONNECTOR_INSTANCE_STATUS.QUEUED
  ) {
    return <StopSyncButton connectorId={connectorId} status={status} />;
  }
  if (normalized === CONNECTOR_INSTANCE_STATUS.FULL_SYNCING) {
    // A full sync is running; it is stopped from the Full sync button, so this
    // one is simply unavailable rather than pretending to control it.
    return (
      <Tooltip
        content={t('workspace.connectors.sync.disabledTooltip', {
          defaultValue: 'Stop the running full sync first',
        })}
      >
        <span style={{ display: 'inline-flex' }}>
          <Button intent="secondary" size="sm" icon="sync" disabled>
            Sync
          </Button>
        </span>
      </Tooltip>
    );
  }

  return (
    <Button
      intent={state === 'failed' ? 'dangerQuiet' : 'accent'}
      size="sm"
      icon="sync"
      onClick={handleClick}
      loading={state === 'syncing'}
      loadingLabel="Syncing..."
    >
      {state === 'failed' ? 'Sync Failed, Try Again' : 'Sync'}
    </Button>
  );
}

/**
 * Replaces Sync while the backend reports a run in flight.
 *
 * Stopping is best-effort: the request only signals the running task, which then
 * unwinds at its own pace. So the button stays on "Stopping…" until the instance
 * actually reads IDLE rather than flipping straight back to Sync and inviting a
 * click the backend would decline.
 */
export function StopSyncButton({
  connectorId,
  status,
  isFull = false,
}: {
  connectorId: string;
  /**
   * The connector's current status, so the button can clear itself when the run
   * ends. A stop the backend could not perform synchronously answers
   * `stopped: false` — which is the normal reply for a sync parked in a
   * blocking SDK call — and without this the control stayed on "Stopping…",
   * disabled, for the rest of the session.
   */
  status?: string;
  /**
   * Which run this button owns. Each sync button carries its own stop, so the
   * control appears in the slot of the run that is actually going — a full sync
   * is stopped from the Full sync button, not from Sync.
   */
  isFull?: boolean;
}) {
  const { t } = useTranslation();
  const [stopping, setStopping] = useState(false);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const addToast = useToastStore((s) => s.addToast);

  // Clear once the run is actually over. `stopped: false` is a real answer, not
  // a failure, so the response alone cannot tell us when to re-enable.
  const normalizedStatus = (status ?? '').toUpperCase();
  useEffect(() => {
    if (
      normalizedStatus !== CONNECTOR_INSTANCE_STATUS.SYNCING &&
      normalizedStatus !== CONNECTOR_INSTANCE_STATUS.FULL_SYNCING &&
      normalizedStatus !== CONNECTOR_INSTANCE_STATUS.QUEUED
    ) {
      setStopping(false);
    }
  }, [normalizedStatus]);

  const handleConfirmStop = async () => {
    setStopping(true);
    try {
      const { stopped } = await stopConnectorSync(connectorId);
      addToast(
        stopped
          ? { variant: 'success', title: 'Sync stopped' }
          : { variant: 'info', title: 'Stopping sync — it will finish shortly' }
      );
      if (stopped) {
        setStopping(false);
      }
    } catch (error) {
      setStopping(false);
      toastApiFailure(error, t('workspace.connectors.toasts.stopSyncError'));
    } finally {
      setConfirmOpen(false);
    }
  };

  return (
    <>
      <Button
        intent="dangerQuiet"
        size="sm"
        icon="stop_circle"
        onClick={() => {
          if (!stopping) setConfirmOpen(true);
        }}
        disabled={stopping}
      >
        {stopping
          ? t('workspace.connectors.stopSync.stopping', { defaultValue: 'Stopping…' })
          : isFull
            ? t('workspace.connectors.stopSync.labelFull', {
                defaultValue: 'Stop full sync',
              })
            : t('workspace.connectors.stopSync.label', { defaultValue: 'Stop sync' })}
      </Button>
      <ConfirmationDialog
        open={confirmOpen}
        onOpenChange={setConfirmOpen}
        title={
          isFull
            ? t('workspace.connectors.stopSyncConfirm.titleFull', {
                defaultValue: 'Stop the running full sync?',
              })
            : t('workspace.connectors.stopSyncConfirm.title', {
                defaultValue: 'Stop the running sync?',
              })
        }
        message={t('workspace.connectors.stopSyncConfirm.message', {
          defaultValue:
            'Records already synced are kept, but the rest of this run is abandoned. The sync may take a moment to wind down. You can start it again afterwards.',
        })}
        confirmLabel={
          isFull
            ? t('workspace.connectors.stopSyncConfirm.confirmFull', {
                defaultValue: 'Stop full sync',
              })
            : t('workspace.connectors.stopSyncConfirm.confirm', {
                defaultValue: 'Stop sync',
              })
        }
        cancelLabel={t('common.cancel', { defaultValue: 'Cancel' })}
        confirmVariant="danger"
        isLoading={stopping}
        onConfirm={() => void handleConfirmStop()}
      />
    </>
  );
}

/** Full resync — parity with legacy "Full Sync" on connector stats card. */
export function FullSyncButton({
  connectorId,
  connectorType,
  status,
}: {
  connectorId: string;
  connectorType: string;
  /** Instance status from the backend; a run in flight blocks a full sync. */
  status?: string | null;
}) {
  const { t } = useTranslation();
  const [state, setState] = useState<SyncState>('idle');
  const [confirmOpen, setConfirmOpen] = useState(false);
  const addToast = useToastStore((s) => s.addToast);

  const handleConfirmFullSync = async () => {
    if (state === 'syncing') return;
    setState('syncing');
    try {
      const outcome = await runConnectorResync({
        connectorId,
        connectorType,
        fullSync: true,
      });
      if (outcome.kind === 'requires-desktop') {
        setState('idle');
        addToast(localFsDesktopToast(outcome));
        return;
      }
      addToast({ variant: 'success', title: 'Full sync started' });
      await new Promise((resolve) => setTimeout(resolve, 2000));
      setState('idle');
    } catch (error) {
      console.error('Full sync failed', { connectorId, error });
      await new Promise((resolve) => setTimeout(resolve, 2000));
      setState('failed');
      toastApiFailure(error, t('workspace.connectors.toasts.fullSyncError'));
    } finally {
      setConfirmOpen(false);
    }
  };

  // This button owns the full-sync run: while one is going it becomes the Stop
  // control, so the action and its cancel live in the same place.
  const normalized = (status ?? '').toUpperCase();
  if (normalized === CONNECTOR_INSTANCE_STATUS.FULL_SYNCING) {
    return <StopSyncButton connectorId={connectorId} status={status} isFull />;
  }

  // A full sync cannot start on top of a normal one, and the backend would
  // decline it anyway. Disabled rather than hidden so the action stays
  // discoverable and the button row does not reflow mid-sync.
  const syncRunning =
    normalized === CONNECTOR_INSTANCE_STATUS.SYNCING ||
    normalized === CONNECTOR_INSTANCE_STATUS.QUEUED;

  const button = (
    <Button
      intent={state === 'failed' ? 'dangerQuiet' : 'secondary'}
      size="sm"
      icon="cloud_sync"
      onClick={() => setConfirmOpen(true)}
      disabled={syncRunning}
      loading={state === 'syncing'}
      loadingLabel="Full syncing…"
    >
      {state === 'failed' ? 'Full sync failed, retry' : 'Full sync'}
    </Button>
  );

  return (
    <>
      {syncRunning ? (
        // Radix Tooltip needs a hoverable child; a disabled button receives no
        // pointer events, so the span carries them instead.
        <Tooltip
          content={t('workspace.connectors.fullSync.disabledTooltip', {
            defaultValue: 'Stop the running sync before starting a full sync',
          })}
        >
          <span style={{ display: 'inline-flex' }}>{button}</span>
        </Tooltip>
      ) : (
        button
      )}
      <ConfirmationDialog
        open={confirmOpen}
        onOpenChange={setConfirmOpen}
        title={t('workspace.connectors.fullSyncConfirm.title', {
          defaultValue: 'Start full sync?',
        })}
        message={t('workspace.connectors.fullSyncConfirm.message', {
          defaultValue:
            'Overwrites and re-syncs all data from scratch and is slower than normal Sync. Use full sync when content is missing, duplicated, or doesn’t match the source. For routine updates, use Sync instead.',
        })}
        confirmLabel={t('workspace.connectors.fullSyncConfirm.confirm', {
          defaultValue: 'Confirm',
        })}
        cancelLabel={t('common.cancel', { defaultValue: 'Cancel' })}
        confirmVariant="primary"
        isLoading={state === 'syncing'}
        onConfirm={() => void handleConfirmFullSync()}
      />
    </>
  );
}
