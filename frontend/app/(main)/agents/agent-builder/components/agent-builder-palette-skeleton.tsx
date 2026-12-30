'use client';

import { Box, Flex } from '@radix-ui/themes';
import { SkeletonBar, SkeletonGlyph } from '@/app/components/ui/list-skeleton';
import { SrLabel } from '@/app/components/data-display/page-skeletons';

const ROW_MIN_HEIGHT = 44;
const LABEL_WIDTHS = ['60%', '45%', '70%', '52%'];

export function AgentBuilderPaletteSkeletonList({ count = 5 }: { count?: number }) {
  return (
    <Box aria-busy="true" style={{ display: 'flex', flexDirection: 'column', gap: 6, position: 'relative' }}>
      <SrLabel />
      {Array.from({ length: count }, (_, i) => (
        <Flex
          key={i}
          align="center"
          aria-hidden="true"
          style={{
            gap: 10,
            minHeight: ROW_MIN_HEIGHT,
            padding: '0 14px',
            borderRadius: 'var(--radius-2)',
            border: '1px solid var(--olive-3)',
            background: 'var(--olive-2)',
          }}
        >
          <SkeletonGlyph size={36} />
          <SkeletonBar width={LABEL_WIDTHS[i % LABEL_WIDTHS.length]} />
        </Flex>
      ))}
    </Box>
  );
}
