'use client';

import React from 'react';
import { Flex } from '@radix-ui/themes';
import { SkeletonBar } from '@/app/components/ui/list-skeleton';
import { SrLabel } from '@/app/components/data-display/page-skeletons';

function SkeletonLine({ width }: { width: string }) {
  return <SkeletonBar width={width} />;
}

/** Skeleton row with title + date (matches SearchResultRow) */
function SkeletonItemWithDate({ titleWidth, dateWidth }: { titleWidth: string; dateWidth: string }) {
  return (
    <Flex direction="column" gap="1" style={{ padding: '6px var(--space-2)' }}>
      <SkeletonLine width={titleWidth} />
      <SkeletonLine width={dateWidth} />
    </Flex>
  );
}

/** Skeleton row with title only (matches ChatRow with showDate={false}) */
function SkeletonItemTitleOnly({ titleWidth }: { titleWidth: string }) {
  return (
    <Flex direction="column" style={{ padding: '6px var(--space-2)' }}>
      <SkeletonLine width={titleWidth} />
    </Flex>
  );
}

/** Skeleton for search results — flat list of title + date rows */
export function SearchResultsSkeleton() {
  return (
    <Flex direction="column" gap="1" aria-busy="true" style={{ position: 'relative' }}>
      <SrLabel />
      <Flex direction="column" gap="1" aria-hidden="true">
        <SkeletonItemWithDate titleWidth="85%" dateWidth="90px" />
        <SkeletonItemWithDate titleWidth="70%" dateWidth="80px" />
        <SkeletonItemWithDate titleWidth="90%" dateWidth="95px" />
        <SkeletonItemWithDate titleWidth="60%" dateWidth="85px" />
        <SkeletonItemWithDate titleWidth="75%" dateWidth="75px" />
      </Flex>
    </Flex>
  );
}

/** Skeleton for time-grouped recent chats — grouped sections with title-only rows */
export function TimeGroupedSkeleton() {
  return (
    <Flex direction="column" gap="2" aria-busy="true" style={{ position: 'relative' }}>
      <SrLabel />
      {/* Group 1 */}
      <Flex direction="column" aria-hidden="true">
        <Flex align="center" style={{ height: 32, padding: '0 var(--space-2)' }}>
          <SkeletonLine width="60px" />
        </Flex>
        <Flex direction="column" gap="1">
          <SkeletonItemTitleOnly titleWidth="85%" />
          <SkeletonItemTitleOnly titleWidth="70%" />
        </Flex>
      </Flex>

      {/* Group 2 */}
      <Flex direction="column" aria-hidden="true">
        <Flex align="center" style={{ height: 32, padding: '0 var(--space-2)' }}>
          <SkeletonLine width="100px" />
        </Flex>
        <Flex direction="column" gap="1">
          <SkeletonItemTitleOnly titleWidth="90%" />
          <SkeletonItemTitleOnly titleWidth="75%" />
          <SkeletonItemTitleOnly titleWidth="80%" />
        </Flex>
      </Flex>
    </Flex>
  );
}

/** @deprecated Use SearchResultsSkeleton or TimeGroupedSkeleton instead */
export function SkeletonGroup() {
  return <TimeGroupedSkeleton />;
}
