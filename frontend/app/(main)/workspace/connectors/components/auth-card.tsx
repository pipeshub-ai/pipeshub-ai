'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text } from '@radix-ui/themes';
import type { Tone } from '@/app/components/ui/design-config';
import { IconTile } from '@/app/components/ui/icon-tile';
import { Button } from '@/app/components/ui/button';
import { Badge } from '@/app/components/ui/badge';
import type { AuthCardState } from '../types';

// ========================================
// Types
// ========================================

interface AuthCardProps {
  state: AuthCardState;
  connectorName: string;
  onAuthenticate: () => void;
  onRetry?: () => void;
  loading?: boolean;
}

// ========================================
// State configuration
// ========================================

const STATE_TILE: Record<AuthCardState, { icon: string; tone: Tone }> = {
  empty: { icon: 'shield', tone: 'neutral' },
  success: { icon: 'check', tone: 'success' },
  failed: { icon: 'error_outline', tone: 'danger' },
};

// ========================================
// Component
// ========================================

export function AuthCard({
  state,
  connectorName,
  onAuthenticate,
  onRetry,
  loading = false,
}: AuthCardProps) {
  const { t } = useTranslation();

  return (
    <Flex direction="column" gap="4" width="100%">
      <Flex align="center" gap="3">
        <IconTile {...STATE_TILE[state]} />
        <Flex direction="column" gap="1" style={{ minWidth: 0 }}>
          <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
            {t('workspace.connectors.authCard.title', { name: connectorName })}
          </Text>
          <Text size="1" style={{ color: 'var(--text-secondary)' }}>
            {t('workspace.connectors.authCard.description', { name: connectorName })}
          </Text>
        </Flex>
      </Flex>

      {state === 'empty' && (
        <Button
          onClick={onAuthenticate}
          loading={loading}
          loadingLabel={t('workspace.connectors.authCard.loading')}
          style={{ width: '100%' }}
        >
          {t('workspace.connectors.authCard.title', { name: connectorName })}
        </Button>
      )}

      {state === 'success' && (
        <Badge tone="success" size="md" style={{ alignSelf: 'flex-start' }}>
          {t('workspace.connectors.authCard.successBadge', { name: connectorName })}
        </Badge>
      )}

      {state === 'failed' && (
        <Flex align="center" gap="2">
          <Badge tone="danger" size="md">
            {t('workspace.connectors.authCard.failureBadge', { name: connectorName })}
          </Badge>
          {onRetry && (
            <Button intent="secondary" size="sm" icon="replay" onClick={onRetry}>
              {t('action.tryAgain')}
            </Button>
          )}
        </Flex>
      )}
    </Flex>
  );
}

export type { AuthCardProps };
