'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Tooltip } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import {
  deriveInstanceSetupStatus,
  deriveInstanceSyncOperation,
  type InstanceSetupStatusKey,
  type InstanceSyncOperationKey,
} from './instance-status';
import { InfoRow } from './primitives';
import type { ConnectorConfig, ConnectorInstance } from '../../types';
import { useUserStore, selectRefreshedIsAdmin } from '@/lib/store/user-store';

const SYNC_TONE = { blue: 'info', amber: 'warning', red: 'danger' } as const;

const SETUP_TONE = { gray: 'neutral', amber: 'warning', red: 'danger', green: 'success' } as const;

const SETUP_I18N: Record<InstanceSetupStatusKey, string> = {
  not_configured: 'workspace.connectors.instanceStatus.setup.notConfigured',
  needs_authentication: 'workspace.connectors.instanceStatus.setup.needsAuth',
  action_needed: 'workspace.connectors.instanceStatus.setup.actionNeeded',
  desktop_offline: 'workspace.connectors.instanceStatus.setup.desktopOffline',
  not_tried: 'workspace.connectors.instanceStatus.setup.notTried',
  ready: 'workspace.connectors.instanceStatus.setup.ready',
};

const SETUP_TOOLTIP_I18N: Record<InstanceSetupStatusKey, string> = {
  not_configured: 'workspace.connectors.instanceStatus.setup.notConfiguredTooltip',
  needs_authentication: 'workspace.connectors.instanceStatus.setup.needsAuthTooltip',
  action_needed: 'workspace.connectors.instanceStatus.setup.actionNeededTooltip',
  desktop_offline: 'workspace.connectors.instanceStatus.setup.desktopOfflineTooltip',
  not_tried: 'workspace.connectors.instanceStatus.setup.notTriedTooltip',
  ready: 'workspace.connectors.instanceStatus.setup.readyTooltip',
};

const SYNC_I18N: Record<InstanceSyncOperationKey, string> = {
  syncing: 'workspace.connectors.instanceStatus.sync.syncing',
  full_syncing: 'workspace.connectors.instanceStatus.sync.fullSyncing',
  queued: 'workspace.connectors.instanceStatus.sync.queued',
  deleting: 'workspace.connectors.instanceStatus.sync.removing',
};

const SYNC_TOOLTIP_I18N: Record<InstanceSyncOperationKey, string> = {
  syncing: 'workspace.connectors.instanceStatus.sync.syncingTooltip',
  full_syncing: 'workspace.connectors.instanceStatus.sync.fullSyncingTooltip',
  queued: 'workspace.connectors.instanceStatus.sync.queuedTooltip',
  deleting: 'workspace.connectors.instanceStatus.sync.removingTooltip',
};

const SYNC_LABEL_DEFAULTS: Record<InstanceSyncOperationKey, string> = {
  syncing: 'Sync in progress',
  full_syncing: 'Full sync in progress',
  queued: 'Queued',
  deleting: 'Removing',
};

const SYNC_TOOLTIP_DEFAULTS: Record<InstanceSyncOperationKey, string> = {
  syncing: 'This connector is syncing new and updated content.',
  full_syncing: 'This connector is running a full re-sync from the source.',
  queued:
    'Waiting for a free sync slot. It will start automatically when one frees up.',
  deleting: 'This connector instance is being removed.',
};

/** Sync-in-progress indicator for the instance card action row. Hidden when idle. */
export function InstanceSyncOperationIndicator({ instance }: { instance: ConnectorInstance }) {
  const { t } = useTranslation();
  const syncOp = deriveInstanceSyncOperation(instance);
  if (!syncOp) return null;

  const label = t(SYNC_I18N[syncOp.key], { defaultValue: SYNC_LABEL_DEFAULTS[syncOp.key] });

  return (
    <Tooltip content={t(SYNC_TOOLTIP_I18N[syncOp.key], { defaultValue: SYNC_TOOLTIP_DEFAULTS[syncOp.key] })}>
      <Badge tone={SYNC_TONE[syncOp.badgeColor]} dot role="status" aria-live="polite" style={{ flexShrink: 0 }}>
        {label}
      </Badge>
    </Tooltip>
  );
}

/** Configuration / auth readiness in the property list. */
export function InstanceSetupStatusRow({
  instance,
  config,
}: {
  instance: ConnectorInstance;
  config?: ConnectorConfig;
}) {
  const { t } = useTranslation();
  const setup = deriveInstanceSetupStatus(instance, config);
  const valueLabel = t(SETUP_I18N[setup.key]);

  // The items' own titles say what to do; the generic text only frames them.
  const tooltip =
    setup.key === 'action_needed'
      ? t(SETUP_TOOLTIP_I18N[setup.key], {
          items: (instance.actionItems ?? []).map((item) => item.title).join('; '),
        })
      : t(SETUP_TOOLTIP_I18N[setup.key]);

  return (
    <Tooltip content={tooltip}>
      <InfoRow label={t('workspace.connectors.instanceStatus.setup.rowLabel')}>
        <Badge tone={SETUP_TONE[setup.badgeColor]} icon={setup.icon}>
          {valueLabel}
        </Badge>
      </InfoRow>
    </Tooltip>
  );
}

/** Header badge of an instance with something for its admin to do; opens the instance panel. */
export function InstanceActionNeededBadge({
  instance,
  onOpen,
}: {
  instance: ConnectorInstance;
  onOpen?: (instance: ConnectorInstance) => void;
}) {
  const { t } = useTranslation();
  const items = instance.actionItems ?? [];
  if (items.length === 0) return null;
  const anError = items.some((item) => item.severity === 'error');
  const label = t('workspace.connectors.actionItems.badge');

  return (
    <Tooltip content={items.map((item) => item.title).join('; ')}>
      <Button
        type="button"
        intent={anError ? 'dangerQuiet' : 'secondary'}
        size="sm"
        icon="priority_high"
        aria-label={label}
        onClick={() => onOpen?.(instance)}
        disabled={!onOpen}
        style={{ flexShrink: 0 }}
      >
        {label}
      </Button>
    </Tooltip>
  );
}

/** Header badge of a limited instance (accessLimit set), for an admin: members never see one they cannot open. */
export function InstanceLimitedBadge({ instance }: { instance: ConnectorInstance }) {
  const { t } = useTranslation();
  const isAdmin = useUserStore(selectRefreshedIsAdmin);
  if (isAdmin !== true || instance.accessLimit == null) return null;

  return (
    <Tooltip content={t('workspace.connectors.instanceStatus.limitedTooltip')}>
      <Badge icon="lock" tabIndex={0} style={{ flexShrink: 0 }}>
        {t('workspace.connectors.instanceStatus.limited')}
      </Badge>
    </Tooltip>
  );
}

/** Header badge of an instance being removed: the card's other actions are off until it is gone. */
export function InstanceRemovingBadge({ describedBy }: { describedBy?: string }) {
  const { t } = useTranslation();
  const label = t(SYNC_I18N.deleting, { defaultValue: SYNC_LABEL_DEFAULTS.deleting });
  return (
    <Tooltip content={t('workspace.connectors.instanceCard.removing')}>
      <Badge
        tone="danger"
        icon="delete"
        role="status"
        aria-describedby={describedBy}
        style={{ flexShrink: 0 }}
      >
        {label}
      </Badge>
    </Tooltip>
  );
}
