'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Flex } from '@radix-ui/themes';
import { Notice } from '@/app/components/ui/notice';
import { ConnectorConfigureExtras } from '@/config';
import { useConnectorsStore } from '../../store';
import { InstanceHeader } from './instance-header';
import { SyncSettingsSection } from './sync-settings-section';
import { CustomSyncFieldsSection } from './custom-sync-fields-section';
import { FiltersSection } from './filters-section';

// ========================================
// Component
// ========================================

export function ConfigureTab({ readOnly = false }: { readOnly?: boolean }) {
  const { t } = useTranslation();
  const {
    connectorSchema,
    connectorConfig,
    panelConnector,
    panelConnectorId,
    instanceName,
    formData,
    formErrors,
    setSyncFormValue,
    setSyncStrategy,
    setSyncInterval,
  } = useConnectorsStore();

  if (!connectorSchema || !panelConnector) return null;

  const schema = connectorSchema;
  const syncConfig = schema.sync;
  const supportedStrategies = syncConfig?.supportedStrategies ?? [];
  const customSyncFields = syncConfig?.customFields ?? [];
  const selectedStrategy = formData.sync.selectedStrategy;

  return (
    <Flex direction="column" gap="5" style={{ padding: 'var(--space-1) 0' }}>
      {readOnly && (
        <Notice>{t('workspace.connectors.configTab.localFsDesktopOnlyBanner')}</Notice>
      )}

      {/* ── A. Instance Header ── */}
      <InstanceHeader connectorName={panelConnector.name} />

      {/* ── B. Sync Settings ── */}
      {supportedStrategies.length > 0 && (
        <SyncSettingsSection
          supportedStrategies={supportedStrategies}
          selectedStrategy={selectedStrategy}
          intervalMinutes={formData.sync.scheduledConfig.intervalMinutes}
          connectorName={panelConnector.name}
          onStrategyChange={setSyncStrategy}
          onIntervalChange={setSyncInterval}
          disabled={readOnly}
        />
      )}

      {/* ── E. Custom Sync Fields (server-driven) ── */}
      {customSyncFields.length > 0 && (
        <CustomSyncFieldsSection
          fields={customSyncFields}
          groups={syncConfig?.customFieldGroups}
          values={formData.sync.customValues}
          errors={formErrors}
          onChange={setSyncFormValue}
          connectorConfig={connectorConfig}
          connectorType={panelConnector.type}
          lastSyncSummary={panelConnector.lastSyncSummary}
          isNewConnector={!connectorConfig?.isConfigured}
          readOnly={readOnly}
        />
      )}

      <FiltersSection key={panelConnectorId ?? 'new'} readOnly={readOnly} />

      <ConnectorConfigureExtras
        connectorId={panelConnectorId ?? null}
        connectorType={panelConnector.type}
        // A new instance's panel still holds the catalog entry; prefer the instance's own name.
        connectorName={connectorConfig?.name || instanceName.trim() || panelConnector.name}
        scope={panelConnector.scope}
      />
    </Flex>
  );
}
