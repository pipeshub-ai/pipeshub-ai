'use client';

import React from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { pressable } from '@/app/components/ui/pressable';

/** Header row shared by every right-column card, e.g. "Project setup  0 / 5". */
export function PanelHeader({ title, trailing }: { title: string; trailing?: React.ReactNode }) {
  return (
    <Flex align="center" justify="between" style={{ padding: 'var(--space-3) var(--space-4)' }}>
      <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
        {title}
      </Text>
      {trailing}
    </Flex>
  );
}

interface PanelRowProps {
  icon?: string;
  label: string;
  /** Plain string renders as muted small text; pass a node (e.g. a `Badge`) for richer values. */
  value: React.ReactNode;
  onClick?: () => void;
  isFirst?: boolean;
}

/** A static (non-expandable) label/value row — used by the Chat defaults and About cards. */
export function PanelRow({ icon, label, value, onClick, isFirst = false }: PanelRowProps) {
  return (
    <Flex
      align="center"
      justify="between"
      gap="2"
      {...(onClick ? pressable(onClick) : {})}
      className={onClick ? 'hover-row' : undefined}
      style={{
        padding: 'var(--space-3) var(--space-4)',
        borderTop: isFirst ? 'none' : '1px solid var(--border-subtle)',
      }}
    >
      <Flex align="center" gap="2" style={{ minWidth: 0 }}>
        {icon && <MaterialIcon name={icon} size={16} color="var(--text-secondary)" />}
        <Text size="2" style={{ color: 'var(--text-primary)' }}>
          {label}
        </Text>
      </Flex>
      <Flex align="center" gap="2" style={{ flexShrink: 0 }}>
        {typeof value === 'string' ? (
          <Text size="1" style={{ color: 'var(--text-secondary)', textAlign: 'right' }}>
            {value}
          </Text>
        ) : (
          value
        )}
        {onClick && <MaterialIcon name="chevron_right" size={16} color="var(--text-secondary)" style={{ flexShrink: 0 }} />}
      </Flex>
    </Flex>
  );
}
