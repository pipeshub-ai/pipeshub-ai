'use client';

import React from 'react';
import { TextField } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

/** The search box at the top of each filter panel tab. Every tab uses this one; only the placeholder differs. */
export function PanelSearchInput({
  value,
  onChange,
  placeholder,
}: {
  value: string;
  onChange: (value: string) => void;
  placeholder: string;
}) {
  return (
    <TextField.Root
      size="2"
      radius="small"
      value={value}
      onChange={(e) => onChange(e.target.value)}
      placeholder={placeholder}
      aria-label={placeholder}
      style={{ flex: 1, width: '100%', minWidth: 0, flexShrink: 0 }}
    >
      <TextField.Slot>
        <MaterialIcon name="search" size={16} color="var(--text-secondary)" />
      </TextField.Slot>
    </TextField.Root>
  );
}
