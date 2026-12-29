'use client';

import { Box, Flex } from '@radix-ui/themes';
import { SkeletonBar, SkeletonGlyph } from '@/app/components/ui/list-skeleton';
import { SrLabel } from '@/app/components/data-display/page-skeletons';

const LABEL_WIDTHS = ['60%', '45%', '70%', '52%'];

export function AgentBuilderPaletteSkeletonList({ count = 5 }: { count?: number }) {
  return (
    <Box aria-busy="true" style={{ display: 'flex', flexDirection: 'column', gap: 2, position: 'relative' }}>
      <SrLabel />
      {Array.from({ length: count }, (_, i) => (
        <Flex
          key={i}
          align="center"
          aria-hidden="true"
          className="agent-builder-draggable-row"
          style={{ gap: 'var(--space-2)', padding: '0 var(--space-3)' }}
        >
          <SkeletonGlyph size={18} />
          <SkeletonBar width={LABEL_WIDTHS[i % LABEL_WIDTHS.length]} />
        </Flex>
      ))}
    </Box>
  );
}
