'use client';

import { Flex, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { pressable } from '@/app/components/ui/pressable';
import { ConnectorIcon } from '@/app/components/ui/ConnectorIcon';
import { SECTION_HEADER_PADDING, ELEMENT_HEIGHT } from '@/app/components/sidebar';
import type { ConnectorType } from '../types';

interface KBSectionHeaderProps {
  title: string;
  icon?: string;
  connectorType?: ConnectorType;
  isExpanded: boolean;
  onToggle: () => void;
  /** Custom height for the section header. Defaults to ELEMENT_HEIGHT (32px). */
  height?: number;
}

/**
 * Collapsible section header with chevron, icon, and title.
 * Used for Collections, connector groups, and app sections.
 */
export function KBSectionHeader({ title, icon, connectorType, isExpanded, onToggle, height = ELEMENT_HEIGHT }: KBSectionHeaderProps) {
  return (
    <Flex
      align="center"
      gap="2"
      className="sidebar-row-hoverable"
      style={{
        height: `${height}px`,
        padding: SECTION_HEADER_PADDING,
        cursor: 'pointer',
        borderRadius: 'var(--radius-2)',
      }}
      {...pressable(onToggle)} aria-expanded={isExpanded}
    >
      <MaterialIcon name="chevron_right" className="disclosure-chevron" size={16} color="var(--text-secondary)" />
      {connectorType ? (
        <ConnectorIcon type={connectorType} size={16} color="var(--text-secondary)" />
      ) : icon ? (
        <MaterialIcon name={icon} size={16} color="var(--text-secondary)" />
      ) : null}
      <Text
        size="2"
        weight="medium"
        style={{ color: 'var(--text-primary)', flex: 1 }}
      >
        {title}
      </Text>
    </Flex>
  );
}
