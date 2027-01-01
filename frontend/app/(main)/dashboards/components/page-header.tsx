'use client';

import type { ReactNode } from 'react';
import { Box, Button, Flex } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { BetaBadge } from '@/app/components/ui/beta-badge';
import { SidebarExpandButton } from '@/app/components/sidebar/sidebar-expand-button';

/** The page itself, as the landmark around everything but the app's own sidebar. */
export function Page({ children }: { children: ReactNode }) {
  return <main data-print="page" style={{ display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0 }}>{children}</main>;
}

/** A button of the bar. On a phone its icon alone is seen, or no room is left for the title. */
export function HeaderButton({ icon, label, busy, onClick }: { icon: string; label: string; busy?: boolean; onClick: () => void }) {
  return (
    <Button variant="soft" color="gray" size="1" className="touch-size" aria-label={label} aria-disabled={busy || undefined} onClick={onClick}>
      <MaterialIcon name={icon} size={14} />
      <Box as="span" display={{ initial: 'none', sm: 'inline' }}>{label}</Box>
    </Button>
  );
}

/** The bar over a page, of the same height as that of All artifacts. */
export function PageHeader({ title, before, children }: { title: string; before?: ReactNode; children?: ReactNode }) {
  return (
    <Flex data-print="header" align="center" justify="between" gap="3" px="3" style={{ minHeight: 40, borderBottom: '1px solid var(--border-subtle)', flexShrink: 0 }}>
      <Flex align="center" gap="2" style={{ minWidth: 0 }}>
        {/* Brings a collapsed sidebar back in place of the app's own button, which would cover the title. */}
        <SidebarExpandButton placement="inline" />
        <span data-print="no" style={{ display: 'contents' }}>{before}</span>
        <h1
          dir="auto"
          title={title}
          style={{
            margin: 0, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', color: 'var(--text-primary)',
            fontSize: 'var(--font-size-2)', lineHeight: 'var(--line-height-2)', fontWeight: 'var(--font-weight-medium)',
          }}
        >
          {title}
        </h1>
        {/* A phone has no room for it beside buttons; the list says it there. */}
        <Box display={children ? { initial: 'none', sm: 'block' } : undefined} style={{ flexShrink: 0 }}><BetaBadge /></Box>
      </Flex>
      {children ? <Flex data-print="no" align="center" gap={{ initial: '1', sm: '2' }} style={{ flexShrink: 0 }}>{children}</Flex> : null}
    </Flex>
  );
}
