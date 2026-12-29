'use client';

import React from 'react';
import { Text } from '@radix-ui/themes';

/** Why a service row is not ready, wrapped in full under its description (never cut to one line). */
export function ServiceReason({ text }: { text?: string | null }) {
  if (!text) return null;
  return (
    <Text as="div" size="1" mt="1" style={{ color: 'var(--text-secondary)' }}>
      {text}
    </Text>
  );
}

export interface ReasonedServiceMeta {
  key: string;
  icon: string;
  label: string;
  description: string;
  reason?: string;
}
