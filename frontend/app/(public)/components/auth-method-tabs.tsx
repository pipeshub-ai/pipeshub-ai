'use client';

import React, { useRef } from 'react';
import { Box } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { SegmentedTabs } from '@/app/components/ui/segmented-tabs';

export interface AuthMethodTab<M extends string> {
  value: M;
  label: string;
  /** A Material icon name, or the path of an image. */
  icon: string;
}

export interface AuthMethodTabsProps<M extends string> {
  tabs: AuthMethodTab<M>[];
  value: M;
  onChange: (method: NoInfer<M>) => void;
}

/** Picks one of several sign-in methods. A strip wider than the form scrolls, and brings the chosen one into view. */
export default function AuthMethodTabs<M extends string>({ tabs, value, onChange }: AuthMethodTabsProps<M>) {
  const scroller = useRef<HTMLDivElement>(null);
  return (
    <Box ref={scroller} mb="5" className="no-scrollbar tab-scroll-fade" style={{ overflowX: 'auto' }}>
      <SegmentedTabs
        kind="tabs"
        fill
        value={value}
        onValueChange={(next) => {
          onChange(next);
          scroller.current
            ?.querySelectorAll('[role="tab"]')
            [tabs.findIndex((tab) => tab.value === next)]?.scrollIntoView?.({ behavior: 'smooth', block: 'nearest', inline: 'center' });
        }}
        items={tabs.map((tab) => ({
          value: tab.value,
          label: tab.label,
          icon: tab.icon.startsWith('/') ? (
            <img src={tab.icon} alt="" width={14} height={14} style={{ objectFit: 'contain', flexShrink: 0 }} />
          ) : (
            <MaterialIcon name={tab.icon} size={16} />
          ),
        }))}
        style={{ width: 'max-content', minWidth: '100%', maxWidth: 'none' }}
      />
    </Box>
  );
}
