'use client';

import React from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { IconTile } from '@/app/components/ui/icon-tile';
import { ThemeableAssetIcon } from '@/app/components/ui/themeable-asset-icon';
import { useTranslation } from 'react-i18next';
import type { AIModelProvider } from '../types';
import { isRegistryBadgeCapability } from '../types';
import { aiModelsCapabilityBadge } from '../capability-i18n';

interface ProviderRowProps {
  provider: AIModelProvider;
  onConfigure: () => void;
  /** When true, hide the capability chips under the provider name. */
  hideCapabilityBadges?: boolean;
}

/**
 * Horizontal provider row for the Model Providers grid (+ Configure uses active capability tab).
 */
export function ProviderRow({ provider, onConfigure, hideCapabilityBadges = false }: ProviderRowProps) {
  const { t } = useTranslation();

  const badgeCaps = provider.capabilities.filter((c) => isRegistryBadgeCapability(c));

  return (
    <Card data-testid={`ai-provider-${provider.providerId}`} height="100%">
      <Flex
        direction={{ initial: 'column', sm: 'row' }}
        align={{ initial: 'stretch', sm: 'center' }}
        justify="between"
        gap="3"
      >
        <Flex align="center" gap="3" style={{ minWidth: 0, flex: 1 }}>
          <IconTile size="lg">
            <ThemeableAssetIcon src={provider.iconPath} size={24} color="var(--text-primary)" variant="flat" />
          </IconTile>
          <Flex direction="column" gap="1" style={{ minWidth: 0, flex: 1 }}>
            <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
              {provider.name}
            </Text>
            <Text size="1" style={{ color: 'var(--text-secondary)' }}>
              {t('workspace.aiModels.modelProviderKind')}
            </Text>
            {!hideCapabilityBadges && (
              <Flex gap="1" wrap="wrap" mt="1">
                {badgeCaps.map((cap) => {
                  const label = aiModelsCapabilityBadge(t, cap);
                  return label ? <Badge key={cap}>{label}</Badge> : null;
                })}
              </Flex>
            )}
          </Flex>
        </Flex>
        <Button intent="secondary" icon="add" type="button" onClick={onConfigure} style={{ flexShrink: 0 }}>
          {t('workspace.aiModels.configure')}
        </Button>
      </Flex>
    </Card>
  );
}
