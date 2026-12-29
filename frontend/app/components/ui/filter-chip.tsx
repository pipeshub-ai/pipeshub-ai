'use client';

import React from 'react';
import { Flex, Popover } from '@radix-ui/themes';
import { Button } from './button';
import { IconButton } from './icon-button';

interface FilterChipProps {
  /** Material icon before the filter's name. */
  icon?: string;
  /** The filter's name: "Author". */
  label: string;
  /** How the value applies: "is", "before". */
  verb: string;
  /** The value, or how many there are. */
  children: React.ReactNode;
  clearLabel: string;
  onClear: (event: React.MouseEvent) => void;
}

/** A filter that is set, inside its `Popover.Root`: "Author is Priya Shah" opens the popover, the cross clears it. */
export function FilterChip({ icon, label, verb, children, clearLabel, onClear }: FilterChipProps) {
  return (
    <Flex align="center" gap="1px" style={{ flexShrink: 0 }}>
      <Popover.Trigger>
        <Button
          type="button"
          intent="accent"
          size="sm"
          icon={icon}
          style={{ borderStartEndRadius: 0, borderEndEndRadius: 0, whiteSpace: 'nowrap' }}
        >
          <span>{label}</span>{' '}
          <span style={{ fontWeight: 'var(--font-weight-regular)' }}>{verb}</span>{' '}
          {children}
        </Button>
      </Popover.Trigger>
      <IconButton
        type="button"
        intent="accent"
        icon="close"
        aria-label={clearLabel}
        onClick={onClear}
        style={{ borderStartStartRadius: 0, borderEndStartRadius: 0 }}
      />
    </Flex>
  );
}
