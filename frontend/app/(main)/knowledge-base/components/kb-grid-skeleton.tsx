'use client';

import { Box, Flex } from '@radix-ui/themes';
import { ProgressiveBlur } from '@/app/components/ui/progressive-blur';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';

const CARDS = 18;

function Bar({ width, height, delay, radius = 4 }: { width: string | number; height: number; delay: number; radius?: number }) {
  return (
    <Box
      className="skeleton-shimmer"
      style={{
        width,
        height,
        borderRadius: radius,
        backgroundColor: 'var(--fill-active)',
        animationDelay: `${delay}ms`,
      }}
    />
  );
}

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
            <Bar width={16} height={16} delay={0} radius={3} />
            <Bar width={56} height={8} delay={0} />
          </Flex>
          <Box
            style={{
              display: 'grid',
              gridTemplateColumns: `repeat(auto-fill, minmax(${isMobile ? 150 : 200}px, 1fr))`,
              gap: 'var(--space-3)',
            }}
          >
            {Array.from({ length: CARDS }, (_, i) => {
              const delay = (i % 6) * 80;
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
                    <Bar width={20} height={20} delay={delay} radius={4} />
                    <Bar width={16} height={4} delay={delay} />
                  </Flex>
                  <Flex direction="column" justify="center" gap="2" style={{ minHeight: 'calc(2 * var(--line-height-2))' }}>
                    <Bar width="70%" height={10} delay={delay} />
                  </Flex>
                  <Flex align="center" style={{ minHeight: 20 }}>
                    <Bar width="45%" height={10} delay={delay} />
                  </Flex>
                  <Flex align="center" style={{ minHeight: 16 }}>
                    <Bar width="60%" height={8} delay={delay} />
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
