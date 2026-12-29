'use client';

import React from 'react';
import { Box, Heading, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { Card } from '@/app/components/ui/card';

export interface StepCardProps {
  /** Left out when the step is shown outside the wizard. */
  title?: string;
  children: React.ReactNode;
  /** The save button; it stays in view while the fields scroll. */
  footer?: React.ReactNode;
  /** `form`: one column of fields. `wide` (default): a grid of choices. */
  width?: 'form' | 'wide';
}

/** One onboarding step: its heading, a body that scrolls, and a save button that does not. */
export function StepCard({ title, children, footer, width = 'wide' }: StepCardProps) {
  const { t } = useTranslation();
  return (
    <Card
      padding="none"
      surface="subtle"
      style={{
        width: width === 'form' ? 'min(576px, 100%)' : '100%',
        maxHeight: '100%',
        display: 'flex',
        flexDirection: 'column',
        overflow: 'hidden',
      }}
    >
      {title && (
        <Box px="5" py="4" style={{ flexShrink: 0, borderBottom: '1px solid var(--border-subtle)' }}>
          <Text as="p" size="1" mb="1" style={{ color: 'var(--text-secondary)' }}>
            {t('onboarding.systemConfig')}
          </Text>
          <Heading as="h1" size="4" weight="medium">
            {title}
          </Heading>
        </Box>
      )}
      <Box p="5" style={{ flex: 1, minHeight: 0, overflowY: 'auto' }}>
        {children}
      </Box>
      {footer && (
        <Box px="5" py="4" style={{ flexShrink: 0, borderTop: '1px solid var(--border-subtle)' }}>
          {footer}
        </Box>
      )}
    </Card>
  );
}
