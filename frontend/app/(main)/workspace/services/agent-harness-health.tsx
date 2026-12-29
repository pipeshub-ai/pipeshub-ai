'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { Badge } from '@/app/components/ui/badge';
import { ServiceReason } from './service-reason';
import { IconTile } from '@/app/components/ui/icon-tile';
import { SettingsItem } from '../components/settings-section';

/** `agentHarness` in GET /api/v1/health: whether durable agent runs are on, and why not. */
export type AgentHarnessHealth =
  | { status: 'off' }
  | { status: 'available' }
  | { status: 'unavailable'; reason: string; detail: string };

/** The health answer's `agentHarness`, or null when it is absent or not a shape this page knows. */
export function agentHarnessHealthOf(raw: unknown): AgentHarnessHealth | null {
  if (raw === null || typeof raw !== 'object') return null;
  const value = raw as Record<string, unknown>;
  if (value.status === 'off' || value.status === 'available') return { status: value.status };
  if (value.status === 'unavailable') {
    return {
      status: 'unavailable',
      reason: typeof value.reason === 'string' ? value.reason : '',
      detail: typeof value.detail === 'string' ? value.detail : '',
    };
  }
  return null;
}

/** Why durable runs are off, in the reader's language; a reason this build does not know shows the server's words. */
export function agentHarnessReason(health: AgentHarnessHealth, t: TFunction): string | null {
  if (health.status !== 'unavailable') return null;
  switch (health.reason) {
    case 'standalone':
      return t('workspace.services.app.agentHarness.reason.standalone');
    case 'arbiter':
      return t('workspace.services.app.agentHarness.reason.arbiter');
    case 'majority_unavailable':
      return t('workspace.services.app.agentHarness.reason.majorityUnavailable');
    case 'probe_failed':
      return t('workspace.services.app.agentHarness.reason.probeFailed');
    case 'preparation_failed':
      return t('workspace.services.app.agentHarness.reason.preparationFailed');
    default:
      return health.detail || t('workspace.services.app.agentHarness.reason.unknown');
  }
}

/** The Services page's agent-runs row; nothing when the deployment has not turned the harness on. */
export function AgentHarnessHealthRow({ health }: { health: AgentHarnessHealth | null }) {
  const { t } = useTranslation();
  if (health === null || health.status === 'off') return null;
  const reason = agentHarnessReason(health, t);

  return (
    <SettingsItem
      icon={<IconTile icon="smart_toy" />}
      title={t('workspace.services.app.agentHarness.label')}
      description={
        <>
          {t('workspace.services.app.agentHarness.description')}
          <ServiceReason text={reason} />
        </>
      }
    >
      {health.status === 'available' ? (
        <Badge tone="success">{t('workspace.services.statusHealthy')}</Badge>
      ) : (
        <Badge tone="warning">{t('workspace.services.app.agentHarness.statusUnavailable')}</Badge>
      )}
    </SettingsItem>
  );
}
