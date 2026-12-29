'use client';

import React from 'react';
import { Box, Flex, Text } from '@radix-ui/themes';
import { Card } from '@/app/components/ui/card';

export interface SettingsSectionProps {
  title?: React.ReactNode;
  description?: React.ReactNode;
  rightAction?: React.ReactNode;
  /** Space between the rows. Default 5; 2 for a list of `SettingsItem` cards. */
  gap?: '2' | '3' | '4' | '5';
  children?: React.ReactNode;
}

/** A titled group of settings on the settings ground, with a rule under its head. */
export function SettingsSection({ title, description, rightAction, gap = '5', children }: SettingsSectionProps) {
  return (
    <Card surface="subtle" data-testid="settings-section">
      {title && (
        <Flex
          align="center"
          justify="between"
          wrap="wrap"
          gap="3"
          pb={children ? '4' : undefined}
          mb={children ? '4' : undefined}
          style={children ? { borderBottom: '1px solid var(--border-subtle)' } : undefined}
        >
          <Flex direction="column" gap="1" style={{ flex: '1 1 240px', minWidth: 0 }}>
            <Text asChild size="3" weight="medium" style={{ color: 'var(--text-primary)', margin: 0 }}>
              <h2>{title}</h2>
            </Text>
            {description && (
              <Text size="1" style={{ color: 'var(--text-secondary)', textWrap: 'pretty' }}>
                {description}
              </Text>
            )}
          </Flex>
          {rightAction}
        </Flex>
      )}
      {children && (
        <Flex direction="column" gap={gap}>
          {children}
        </Flex>
      )}
    </Card>
  );
}

export interface SettingsItemProps {
  /** A Material icon in a tile, or the mark itself. */
  icon?: React.ReactNode;
  title: React.ReactNode;
  /** The id of the row's switch: the title is then its label. */
  htmlFor?: string;
  description?: React.ReactNode;
  /** State and controls at the end of the row; under the text when the row is too narrow for both. */
  children?: React.ReactNode;
}

/** One thing a section lists (a service, a sign-in method, a mail server): mark, name, line, then its state and controls. */
export function SettingsItem({ icon, title, htmlFor, description, children }: SettingsItemProps) {
  return (
    <Card padding="sm">
      <Flex align="center" gap="3" wrap="wrap">
        <Flex align="center" gap="3" style={{ flex: '1 1 200px', minWidth: 0 }}>
          {icon}
          <Box style={{ flex: 1, minWidth: 0 }}>
            <Text as="div" size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
              {htmlFor ? (
                <label htmlFor={htmlFor} style={{ cursor: 'pointer' }}>
                  {title}
                </label>
              ) : (
                title
              )}
            </Text>
            {description && (
              <Text as="div" size="1" mt="1" style={{ color: 'var(--text-secondary)', textWrap: 'pretty' }}>
                {description}
              </Text>
            )}
          </Box>
        </Flex>
        {children && (
          <Flex align="center" gap="2" ml="auto" style={{ flexShrink: 0 }}>
            {children}
          </Flex>
        )}
      </Flex>
    </Card>
  );
}
