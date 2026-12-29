'use client';

import type { ReactNode } from 'react';
import { Box, Flex, Text } from '@radix-ui/themes';
import { pressable } from '@/app/components/ui/pressable';
import { ELEMENT_HEIGHT, treeIndentOffset } from '@/app/components/sidebar';
import { renderTreeLines } from './tree-lines';

interface TreeLeafProps {
  icon: ReactNode;
  name: string;
  isSelected: boolean;
  onSelect: () => void;
  /** Hides the guide line at the root, for a list that has no section above it. */
  showRootLine?: boolean;
}

/** A row of the sidebar's flat lists (a collection, a connector) one level in, with nothing under it. */
export function TreeLeaf({ icon, name, isSelected, onSelect, showRootLine = false }: TreeLeafProps) {
  return (
    <Box style={{ position: 'relative' }}>
      {renderTreeLines(1, showRootLine ? 0 : 1)}
      <Flex
        align="center"
        gap="2"
        className="sidebar-row-hoverable"
        {...pressable(onSelect)}
        aria-current={isSelected || undefined}
        style={{
          height: ELEMENT_HEIGHT,
          paddingLeft: treeIndentOffset(1),
          paddingRight: 'var(--space-2)',
          borderRadius: 'var(--radius-2)',
          backgroundColor: isSelected ? 'var(--fill-muted)' : undefined,
          cursor: 'pointer',
        }}
      >
        <Flex style={{ flexShrink: 0 }}>{icon}</Flex>
        <Text
          size="2"
          weight={isSelected ? 'medium' : 'regular'}
          truncate
          title={name}
          style={{ color: isSelected ? 'var(--accent-11)' : 'var(--text-secondary)', minWidth: 0 }}
        >
          {name}
        </Text>
      </Flex>
    </Box>
  );
}
