'use client';

import React from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { Card } from '@/app/components/ui/card';

export function StatCard({
  label,
  value,
  subtitle,
  valueColor,
  onClick,
}: {
  label: string;
  value: number;
  subtitle: string;
  valueColor?: string;
  onClick?: () => void;
}) {
  return (
    <Card padding="none" onPress={onClick}>
      <Flex
        direction="column"
        align="center"
        justify="center"
        gap="2"
        px={{ initial: '2', sm: '4' }}
        py={{ initial: '4', sm: '5' }}
        style={{ height: '100%', textAlign: 'center' }}
      >
        <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
          {label}
        </Text>
        <Text size="6" weight="medium" className="figures" style={{ color: valueColor || 'var(--text-primary)' }}>
          {value}
        </Text>
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>
          {subtitle}
        </Text>
      </Flex>
    </Card>
  );
}
