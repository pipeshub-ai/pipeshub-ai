'use client';

import type { ReactNode } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { pressable } from '@/app/components/ui/pressable';
import { SECTION_HEADER_PADDING } from '@/app/components/sidebar';

interface SidebarBackHeaderProps {
  /** Title displayed next to the back arrow */
  title: string;
  /** Called when the user clicks the back arrow / header */
  onBack: () => void;
  backgroundColor?: string;
  /** Controls on the right (e.g. inbox, collapse); their clicks do not go back. */
  actions?: ReactNode;
}

/**
 * SidebarBackHeader — a fixed-height back-navigation header
 * designed for the SidebarBase `header` slot.
 *
 * Renders a chevron-left icon + title. Everything but `actions` goes back.
 */
export function SidebarBackHeader({ title, onBack, backgroundColor, actions }: SidebarBackHeaderProps) {
  return (
    <Flex
      align="center"
      style={{
        height: '100%',
        borderRadius: 'var(--radius-2)',
        padding: SECTION_HEADER_PADDING,
        backgroundColor: backgroundColor || 'var(--surface-raised)',
      }}
    >
      <Flex
        align="center"
        {...pressable(onBack)}
        style={{ flex: 1, minWidth: 0, height: '100%', cursor: 'pointer', borderRadius: 'var(--radius-2)' }}
      >
        <MaterialIcon name="chevron_left" size={24} color="var(--text-secondary)" />
        {/* One line: a long app or collection name ends in "…", and shows whole on hover. */}
        <Text
          size="2"
          weight="medium"
          truncate
          title={typeof title === 'string' ? title : undefined}
          style={{ flex: 1, minWidth: 0, color: 'var(--text-primary)' }}
        >
          {title}
        </Text>
      </Flex>
      {actions && (
        <Flex align="center">
          {actions}
        </Flex>
      )}
    </Flex>
  );
}
