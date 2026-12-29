'use client';

import { Flex, Grid } from '@radix-ui/themes';
import { ShimmerBar, SrLabel } from '@/app/components/data-display/page-skeletons';

/** Mirrors `StatCard` in overview-tab (padding, gap, and text scale). */
function StatCardShimmer() {
  return (
    <Flex
      direction="column"
      align="center"
      justify="center"
      gap="2"
      style={{
        flex: 1,
        minWidth: 0,
        padding: 'var(--space-6) var(--space-4)',
        backgroundColor: 'var(--surface-subtle)',
        border: '1px solid var(--border-subtle)',
        borderRadius: 'var(--radius-1)',
        minHeight: 160,
      }}
    >
      {/* label (Text size="2") */}
      <ShimmerBar width="50%" height={16} />
      {/* value (Text size="6") */}
      <ShimmerBar width="36%" height={42} />
      {/* subtitle (Text size="1") */}
      <ShimmerBar width="72%" height={14} />
    </Flex>
  );
}

/** Skeleton for the Records Status stat grid (matches loaded layout). */
export function OverviewStatsGridShimmer() {
  return (
    <Flex direction="column" gap="2" style={{ width: '100%', position: 'relative' }} aria-busy="true">
      <SrLabel />
      <Grid columns="2" gap="2" width="100%">
        <StatCardShimmer />
        <StatCardShimmer />
      </Grid>
      <Grid columns={{ initial: '2', sm: '4' }} gap="2" width="100%">
        <StatCardShimmer />
        <StatCardShimmer />
        <StatCardShimmer />
        <StatCardShimmer />
      </Grid>
      <Grid columns={{ initial: '2', sm: '3' }} gap="2" width="100%">
        <StatCardShimmer />
        <StatCardShimmer />
        <StatCardShimmer />
      </Grid>
    </Flex>
  );
}

/** Skeleton rows for Records by Type list. */
export function OverviewRecordTypesShimmer({ rows = 4 }: { rows?: number }) {
  const labelWidths = ['58%', '42%', '52%', '48%'];
  return (
    <Flex direction="column" gap="1" aria-hidden="true">
      {Array.from({ length: rows }, (_, i) => (
        <Flex
          key={i}
          align="center"
          justify="between"
          style={{
            padding: 'var(--space-2) 0',
            borderBottom: '1px solid var(--border-subtle)',
          }}
        >
          <ShimmerBar width={labelWidths[i % labelWidths.length]} height={12} style={{ maxWidth: 160 }} />
          <ShimmerBar width={40} height={12} />
        </Flex>
      ))}
    </Flex>
  );
}

/** Small pill placeholder for the "N Types" badge. */
export function OverviewTypesBadgeShimmer() {
  return (
    <ShimmerBar width={56} height={20} />
  );
}
