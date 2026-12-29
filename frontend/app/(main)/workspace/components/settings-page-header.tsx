'use client';

import React from 'react';
import { Flex, Heading, Text } from '@radix-ui/themes';

export interface SettingsPageHeaderProps {
  title: React.ReactNode;
  /** Shown beside the title, e.g. a Beta badge. */
  badge?: React.ReactNode;
  subtitle?: React.ReactNode;
  /** At the end of the same row, under the title when both do not fit: search first, the primary action last. */
  actions?: React.ReactNode;
}

/** The one head of a workspace page, inside `SettingsPageContainer`. A page with a table uses `EntityPageHeader`, which draws this. */
export function SettingsPageHeader({ title, badge, subtitle, actions }: SettingsPageHeaderProps) {
  return (
    <Flex
      direction={{ initial: 'column', sm: 'row' }}
      wrap={{ initial: 'nowrap', sm: 'wrap' }}
      justify="between"
      align="start"
      gap="3"
      mb="5"
    >
      {/* The basis is a width: in the stacked layout it would become a 320px-tall title block. */}
      <Flex direction="column" gap="1" flexGrow="1" flexBasis={{ initial: 'auto', sm: '320px' }} minWidth="0">
        <Flex align="center" gap="2" wrap="wrap">
          <Heading size="5" weight="medium" style={{ color: 'var(--text-primary)', overflowWrap: 'anywhere' }}>
            {title}
          </Heading>
          {badge}
        </Flex>
        {subtitle && (
          <Text as="div" size="2" style={{ color: 'var(--text-secondary)', maxWidth: '72ch', textWrap: 'pretty' }}>
            {subtitle}
          </Text>
        )}
      </Flex>
      {actions && (
        <Flex
          align="center"
          gap="2"
          wrap="wrap"
          width={{ initial: '100%', sm: 'auto' }}
          style={{ maxWidth: '100%' }}
        >
          {actions}
        </Flex>
      )}
    </Flex>
  );
}
