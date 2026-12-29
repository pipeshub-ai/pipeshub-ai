'use client';

import type { TFunction } from 'i18next';
import React, { useMemo, useState } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { Badge } from '@/app/components/ui/badge';
import { Card } from '@/app/components/ui/card';
import { EmptyState } from '@/app/components/ui/empty-state';
import { IconTile } from '@/app/components/ui/icon-tile';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { EntityRowActionMenu } from '../../components/entity-row-action-menu';
import { ModelRowsSkeleton } from './model-rows-skeleton';
import { ThemeableAssetIcon } from '@/app/components/ui/themeable-asset-icon';
import { aiModelsCapabilityLabel } from '../capability-i18n';
import type { AIModelProvider, ConfiguredModel } from '../types';
import type { CapabilitySection } from '../types';
import {
  modelTypesForSection,
  registryCapabilityForModelType,
  supportsIdentityForwarding,
} from '../types';

const EMBEDDING_BUILTIN_PLACEHOLDER_MODEL_KEY = 'builtin-default' as const;

/** Shown when no embedding models are configured; matches backend built-in default shape. */
const EMBEDDING_BUILTIN_PLACEHOLDER: ConfiguredModel = {
  modelKey: EMBEDDING_BUILTIN_PLACEHOLDER_MODEL_KEY,
  provider: 'default',
  modelType: 'embedding',
  configuration: { model: 'default' },
  isMultimodal: false,
  isReasoning: false,
  isDefault: false,
  contextLength: null,
};

function isEmbeddingBuiltinPlaceholder(model: ConfiguredModel): boolean {
  return (
    model.modelKey === EMBEDDING_BUILTIN_PLACEHOLDER_MODEL_KEY &&
    model.modelType === 'embedding' &&
    model.provider === 'default' &&
    model.configuration?.model === 'default'
  );
}

function capabilityLabelForModelType(mt: string, t: TFunction): string {
  const cap = registryCapabilityForModelType(mt);
  return aiModelsCapabilityLabel(t, cap);
}

interface ConfiguredModelsGridProps {
  providers: AIModelProvider[];
  configuredModels: Record<string, ConfiguredModel[]>;
  capabilitySection: CapabilitySection;
  searchQuery: string;
  onEdit: (provider: AIModelProvider, capability: string, model: ConfiguredModel) => void;
  onSetDefault: (modelType: string, modelKey: string) => Promise<void>;
  onDelete: (modelType: string, modelKey: string, modelName: string) => void;
  onRotate?: (model: ConfiguredModel) => void;
  onIdentityForwarding?: (model: ConfiguredModel) => void;
  isLoading?: boolean;
  /** When true (default), empty embedding shows the system built-in row. Disable on onboarding. */
  showEmbeddingBuiltinPlaceholder?: boolean;
}

export function ConfiguredModelsGrid({
  providers,
  configuredModels,
  capabilitySection,
  searchQuery,
  onEdit,
  onSetDefault,
  onDelete,
  onRotate,
  onIdentityForwarding,
  isLoading = false,
  showEmbeddingBuiltinPlaceholder = true,
}: ConfiguredModelsGridProps) {
  const { t } = useTranslation();
  const rows = useMemo(() => {
    const types = modelTypesForSection(capabilitySection);
    const list: ConfiguredModel[] = [];
    for (const mt of types) {
      const arr = configuredModels[mt] ?? [];
      for (const m of arr) {
        list.push({ ...m, modelType: m.modelType || mt });
      }
    }

    if (
      showEmbeddingBuiltinPlaceholder &&
      capabilitySection === 'embedding' &&
      (configuredModels.embedding ?? []).length === 0
    ) {
      list.push(EMBEDDING_BUILTIN_PLACEHOLDER);
    }

    if (!searchQuery.trim()) return list;
    const q = searchQuery.toLowerCase();
    return list.filter((m) => {
      const p = providers.find((x) => x.providerId === m.provider);
      const name =
        m.modelFriendlyName ||
        (m.configuration?.model as string) ||
        m.provider ||
        '';
      const capLabel = capabilityLabelForModelType(m.modelType, t).toLowerCase();
      return (
        name.toLowerCase().includes(q) ||
        m.provider.toLowerCase().includes(q) ||
        (p?.name.toLowerCase().includes(q) ?? false) ||
        capLabel.includes(q)
      );
    });
  }, [
    configuredModels,
    capabilitySection,
    searchQuery,
    providers,
    t,
    showEmbeddingBuiltinPlaceholder,
  ]);

  if (isLoading) {
    return (
      <ModelRowsSkeleton variant="configured" count={4} label={t('workspace.aiModels.loadingModels')} />
    );
  }

  if (rows.length === 0) {
    return (
      <EmptyState
        icon={<MaterialIcon name="tune" size={32} color="var(--text-tertiary)" />}
        title={t('workspace.aiModels.emptyConfiguredCategory')}
      />
    );
  }

  return (
    <Flex direction="column" gap="2" width="100%" className="enter-fade">
      {rows.map((model) => (
        <ConfiguredModelRow
          key={`${model.modelType}-${model.modelKey}`}
          model={model}
          provider={providers.find((p) => p.providerId === model.provider)}
          onEdit={onEdit}
          onSetDefault={onSetDefault}
          onDelete={onDelete}
          onRotate={onRotate}
          onIdentityForwarding={onIdentityForwarding}
        />
      ))}
    </Flex>
  );
}

function ConfiguredModelRow({
  model,
  provider,
  onEdit,
  onSetDefault,
  onDelete,
  onRotate,
  onIdentityForwarding,
}: {
  model: ConfiguredModel;
  provider: AIModelProvider | undefined;
  onEdit: (provider: AIModelProvider, capability: string, model: ConfiguredModel) => void;
  onSetDefault: (modelType: string, modelKey: string) => Promise<void>;
  onDelete: (modelType: string, modelKey: string, modelName: string) => void;
  onRotate?: (model: ConfiguredModel) => void;
  onIdentityForwarding?: (model: ConfiguredModel) => void;
}) {
  const { t } = useTranslation();
  const [settingDefault, setSettingDefault] = useState(false);
  const modelName =
    model.modelFriendlyName ||
    (model.configuration?.model as string) ||
    model.provider;
  const capReg = registryCapabilityForModelType(model.modelType);
  const capChip = capabilityLabelForModelType(model.modelType, t);
  const mt = model.modelType;
  const isBuiltinPlaceholder = isEmbeddingBuiltinPlaceholder(model);

  return (
    <Card padding="sm">
      <Flex align="center" gap="3">
        <IconTile size="lg">
          {provider?.iconPath ? (
            <ThemeableAssetIcon src={provider.iconPath} size={24} color="var(--text-primary)" variant="flat" />
          ) : (
            <MaterialIcon name="smart_toy" size={22} />
          )}
        </IconTile>

        <Flex direction="column" gap="1" style={{ minWidth: 0, flex: 1 }}>
          <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }} truncate>
            {modelName}
          </Text>
          <Flex align="center" gap="2" wrap="wrap">
            <Text size="1" style={{ color: 'var(--text-secondary)' }}>
              {provider?.name ?? model.provider}
            </Text>
            <Badge>{capChip}</Badge>
            {model.isDefault && <Badge tone="accent">{t('workspace.aiModels.chipDefault')}</Badge>}
            {model.locality === 'local' && <Badge>{t('workspace.aiModels.locality.chip')}</Badge>}
          </Flex>
        </Flex>

        {!isBuiltinPlaceholder && (
          <EntityRowActionMenu
            actions={[
              {
                icon: 'edit',
                label: t('workspace.aiModels.actionEdit'),
                disabled: !provider || settingDefault,
                onClick: () => {
                  if (provider) onEdit(provider, capReg, model);
                },
              },
              !model.isDefault && {
                icon: 'star_outline',
                label: t('workspace.aiModels.actionSetDefault'),
                onClick: async () => {
                  setSettingDefault(true);
                  try {
                    await onSetDefault(mt, model.modelKey);
                  } finally {
                    setSettingDefault(false);
                  }
                },
              },
              model.connectionId && onRotate
                ? {
                    icon: 'key',
                    label: t('workspace.aiModels.rotateCredentials'),
                    disabled: settingDefault,
                    onClick: () => onRotate(model),
                  }
                : null,
              model.connectionId && onIdentityForwarding && supportsIdentityForwarding(model.provider)
                ? {
                    icon: 'badge',
                    label: t('workspace.aiModels.identity.menuItem'),
                    disabled: settingDefault,
                    onClick: () => onIdentityForwarding(model),
                  }
                : null,
              {
                icon: 'delete',
                label: t('workspace.aiModels.actionDelete'),
                variant: 'danger',
                separatorBefore: true,
                disabled: !provider || settingDefault,
                onClick: () => onDelete(mt, model.modelKey, modelName),
              },
            ]}
          />
        )}
      </Flex>
    </Card>
  );
}
