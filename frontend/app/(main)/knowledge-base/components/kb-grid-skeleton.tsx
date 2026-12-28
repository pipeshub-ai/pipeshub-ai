'use client';

import { Box, Flex } from '@radix-ui/themes';
import { SkeletonBar, SkeletonGlyph } from '@/app/components/ui/list-skeleton';
import { ProgressiveBlur } from '@/app/components/ui/progressive-blur';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';

const CARDS = 18;

/**
 * The grid's loading picture: placeholder cards on the same grid and card
 * shape as `KbGridView`, so nothing jumps when the real cards arrive.
 */
export function KbGridSkeleton({ label }: { label: string }) {
  const isMobile = useIsMobile();
  return (
    <Flex
      direction="column"
      role="status"
      aria-busy="true"
      aria-label={label}
      style={{ flex: 1, minHeight: 0, backgroundColor: 'var(--olive-1)' }}
    >
      <Box style={{ position: 'relative', flex: 1, minHeight: 0, display: 'flex', flexDirection: 'column' }}>
        <Box
          aria-hidden
          className="no-scrollbar"
          style={{ flex: 1, overflow: 'hidden', padding: 'var(--space-4)' }}
        >
          {/* Where "Select all" sits above the real cards, so they start at the same height. */}
          <Flex align="center" gap="2" style={{ marginBottom: 'var(--space-3)', height: 16 }}>
            <SkeletonGlyph size={16} />
            <SkeletonBar width={56} size="paragraph" />
          </Flex>
          <Box
            style={{
              display: 'grid',
              gridTemplateColumns: `repeat(auto-fill, minmax(${isMobile ? 150 : 200}px, 1fr))`,
              gap: 'var(--space-3)',
            }}
          >
            {Array.from({ length: CARDS }, (_, i) => {
              return (
                <Flex
                  key={i}
                  direction="column"
                  gap="2"
                  style={{
                    border: '1px solid var(--olive-3)',
                    borderRadius: 'var(--radius-2)',
                    backgroundColor: 'var(--olive-1)',
                    padding: 'var(--space-3)',
                  }}
                >
                  <Flex align="center" justify="between" style={{ height: isMobile ? 40 : 24 }}>
                    <SkeletonGlyph size={20} />
                    <SkeletonBar width={16} style={{ height: 4 }} />
                  </Flex>
                  <Flex direction="column" justify="center" gap="2" style={{ minHeight: 'calc(2 * var(--line-height-2))' }}>
                    <SkeletonBar width="70%" />
                  </Flex>
                  <Flex align="center" style={{ minHeight: 20 }}>
                    <SkeletonBar width="45%" />
                  </Flex>
                  <Flex align="center" style={{ minHeight: 16 }}>
                    <SkeletonBar width="60%" size="paragraph" />
                  </Flex>
                </Flex>
              );
            })}
          </Box>
        </Box>
        <ProgressiveBlur height={104} />
      </Box>
    </Flex>
  );
}
