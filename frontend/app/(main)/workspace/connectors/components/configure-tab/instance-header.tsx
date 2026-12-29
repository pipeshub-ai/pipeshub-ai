'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text } from '@radix-ui/themes';
import { Card } from '@/app/components/ui/card';

// ========================================
// InstanceHeader
// ========================================

export function InstanceHeader({ connectorName }: { connectorName: string }) {
  const { t } = useTranslation();
  return (
    <Card surface="subtle">
      <Flex align="center" justify="between" gap="3" wrap="wrap">
        <Text size="3" weight="medium" style={{ color: 'var(--text-primary)' }}>
          {t('workspace.connectors.instance')}
        </Text>
        <Text size="2" style={{ color: 'var(--text-primary)' }}>
          {connectorName}
        </Text>
      </Flex>
    </Card>
  );
}
