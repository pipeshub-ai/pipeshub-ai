'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Box, Text } from '@radix-ui/themes';
import { IconTile } from '@/app/components/ui/icon-tile';
import { Card } from '@/app/components/ui/card';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { IconButton } from '@/app/components/ui/icon-button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type {
  WebSearchProviderMeta,
  ConfigurableProvider,
  ConfiguredWebSearchProvider,
} from '../types';

// ========================================
// Types
// ========================================

interface WebSearchProviderRowProps {
  meta: WebSearchProviderMeta;
  configured: ConfiguredWebSearchProvider | null;
  isDefault: boolean;
  isSettingDefault: boolean;
  anyActionInProgress: boolean;
  inherited?: boolean;
  onSetDefault: () => void;
  onConfigure: (type: ConfigurableProvider) => void;
  onDelete: () => void;
}

// ========================================
// Component
// ========================================

export function WebSearchProviderRow({
  meta,
  configured,
  isDefault,
  isSettingDefault,
  anyActionInProgress,
  inherited = false,
  onSetDefault,
  onConfigure,
  onDelete,
}: WebSearchProviderRowProps) {
  const { t } = useTranslation();
  const isConfigurable = meta.configurable;
  // DuckDuckGo needs no settings, but it counts as set up only once an admin has chosen it.
  const isConfigured = !!configured;

  const renderBadge = () => {
    if (isDefault) {
      return (
        <Badge tone="accent">
          {t('workspace.webSearch.badges.default')}
        </Badge>
      );
    }
    if (!isConfigurable) {
      return (
        <Badge>
          {t('workspace.webSearch.badges.builtIn')}
        </Badge>
      );
    }
    return (
      <Badge tone={isConfigured ? 'success' : 'neutral'}>
        {isConfigured ? t('workspace.webSearch.badges.configured') : t('workspace.webSearch.badges.notConfigured')}
      </Badge>
    );
  };

  const setDefaultDisabled = isDefault || anyActionInProgress;
  const configureLabel = isConfigured
    ? t('workspace.webSearch.actions.editConfiguration')
    : t('workspace.webSearch.configureTip');
  const deleteLabel = t('workspace.webSearch.actions.deleteConfiguration');

  return (
    <Card padding="sm">
      <Flex align="center" gap="3" wrap="wrap">
        <IconTile>
          {meta.iconType === 'image' ? (
            <img src={meta.icon} alt="" style={{ width: 18, height: 18, objectFit: 'contain' }} />
          ) : (
            <MaterialIcon name={meta.icon} size={18} />
          )}
        </IconTile>

        {/* Label + description */}
        {/* Basis 160px: on narrow rows the actions wrap below instead of squeezing the name. */}
        <Box style={{ flex: '1 1 160px', minWidth: 0 }}>
          <Text size="2" weight="medium" style={{ color: 'var(--text-primary)', display: 'block' }}>
            {meta.label}
          </Text>
          <Text
            size="1"
            style={{ color: 'var(--text-secondary)', display: 'block', marginTop: 2, textWrap: 'pretty' }}
          >
            {t(meta.descriptionKey)}
          </Text>
          {meta.warningKey && (
            <Flex align="start" gap="1" style={{ marginTop: 4 }}>
              <MaterialIcon name="warning" size={14} color="var(--amber-11)" />
              <Text size="1" style={{ color: 'var(--amber-11)' }}>
                {t(meta.warningKey)}
              </Text>
            </Flex>
          )}
        </Box>

        {/* Right side: badge + set-default + configure + delete */}
        <Flex align="center" gap="2" style={{ flexShrink: 0, marginLeft: 'auto' }}>
          {renderBadge()}

          {/* Set as Default */}
          {/* A provider that only reads pages backs up page reading; it is never the default search. */}
          {/* Hidden until configured: the "Not configured" badge and the gear already say what to do. */}
          {meta.searches && (isConfigured || !isConfigurable) && !isDefault && !(inherited && isConfigurable) && (
            <Button
              intent="secondary"
              size="sm"
              icon="star"
              loading={isSettingDefault}
              loadingLabel={t('workspace.webSearch.actions.settingDefault')}
              onClick={onSetDefault}
              disabled={setDefaultDisabled}
            >
              {t('workspace.webSearch.actions.setDefault')}
            </Button>
          )}

          {/* Configure (gear) */}
          {isConfigurable && (
            <IconButton
              icon={isConfigured ? 'edit' : 'settings'}
              tooltip={configureLabel}
              aria-label={`${configureLabel}: ${meta.label}`}
              onClick={() => onConfigure(meta.type as ConfigurableProvider)}
              disabled={anyActionInProgress}
            />
          )}

          {/* Delete */}
          {isConfigured && (
            <IconButton
              intent="dangerGhost"
              icon="delete"
              tooltip={deleteLabel}
              aria-label={`${deleteLabel}: ${meta.label}`}
              onClick={onDelete}
              disabled={anyActionInProgress}
            />
          )}
        </Flex>
      </Flex>
    </Card>
  );
}
