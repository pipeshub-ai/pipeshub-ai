'use client';

import { ListSkeleton, SkeletonGlyph } from '@/app/components/ui/list-skeleton';

/** Replaces the expand chevron while a row’s children are loading (no Lottie). */
export function SidebarChevronSlotShimmer() {
  return (
    <span aria-hidden="true" style={{ display: 'inline-flex', flexShrink: 0 }}>
      <SkeletonGlyph size={14} />
    </span>
  );
}

/**
 * Placeholder rows while sidebar list data loads: the shared sidebar-row skeleton at the
 * {@link FolderTreeItem} row's 24px height, with its 14px icon slot.
 */
export function SidebarListShimmerRows({
  count = 4,
  compact,
}: {
  count?: number;
  /** Tighter padding for legacy `components/sidebar` sections */
  compact?: boolean;
}) {
  // Each row adds its own var(--space-3) inset, so this lines the bars up with the real rows.
  const padding = compact ? 'var(--space-1) 0' : 'var(--space-1) var(--space-2)';
  return (
    <ListSkeleton
      variant="sidebar-row"
      count={count}
      rowHeight={24}
      glyphSize={14}
      style={{ padding, minWidth: 0, boxSizing: 'border-box' }}
    />
  );
}
