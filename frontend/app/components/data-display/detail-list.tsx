'use client';

import type { ReactNode } from 'react';
import { Flex, Text } from '@radix-ui/themes';

/** One bordered list of label and value lines, for a details panel. Rows with no value draw nothing. */
export function DetailList({ children }: { children: ReactNode }) {
  return <div className="detail-list">{children}</div>;
}

export function DetailRow({ label, value }: { label: string; value: ReactNode }) {
  if (value === null || value === undefined || value === '') return null;
  return (
    <Flex align="baseline" gap="3" px="3" py="2" minWidth="0">
      <Text size="2" style={{ width: '38%', flexShrink: 0, color: 'var(--text-secondary)' }}>
        {label}
      </Text>
      <Text size="2" style={{ flex: 1, minWidth: 0, color: 'var(--text-primary)', overflowWrap: 'anywhere' }}>
        {value}
      </Text>
    </Flex>
  );
}
