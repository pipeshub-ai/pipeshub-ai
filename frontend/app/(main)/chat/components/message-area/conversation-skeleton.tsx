'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, VisuallyHidden } from '@radix-ui/themes';
import { SkeletonBar, SkeletonGlyph } from '@/app/components/ui/list-skeleton';
import { LOADING_SHOW_DELAY_MS } from '@/app/components/ui/use-deferred-loading';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { chatMessageColumnStyle } from '../../constants';

/** The lines of a turn at their real heights: the question, its time, then an answer with a short list in it. */
const LINES: { width: string; height: number; bar?: number; gap?: number; bullet?: boolean }[] = [
  { width: '38%', height: 27, bar: 18 },
  { width: '88px', height: 24, bar: 8 },
  { width: '30%', height: 22, gap: 12 },
  { width: '98%', height: 22, gap: 12 },
  { width: '74%', height: 22 },
  { width: '26%', height: 28, gap: 14, bullet: true },
  { width: '32%', height: 28, bullet: true },
  { width: '22%', height: 28, bullet: true },
  { width: '70%', height: 22, gap: 10 },
];

/** Bars wait a moment, so a chat that opens at once shows none. */
const fadeIn = {
  animation: `side-panel-fade-in var(--motion-control) var(--motion-ease) ${LOADING_SHOW_DELAY_MS}ms backwards`,
};

/** Row `i` pulses after the rows above, as in ListSkeleton. */
const rowWave = (i: number) => ({ '--skeleton-row': i }) as React.CSSProperties;

/** One turn in the shape of the conversation, as a chat opens on its last one, while the history loads. */
export function ConversationSkeleton() {
  const { t } = useTranslation();
  return (
    <Box aria-busy style={{ width: '100%' }} data-testid="conversation-skeleton">
      <VisuallyHidden>
        <span role="status">{t('loading.default')}</span>
      </VisuallyHidden>
      <Box aria-hidden="true" style={fadeIn}>
        {LINES.map(({ width, height, bar, gap, bullet }, i) => (
          <Flex key={i} align="center" gap="2" style={{ ...rowWave(i), height, marginTop: gap }}>
            {bullet && <SkeletonGlyph size={6} shape="circle" />}
            <SkeletonBar width={width} style={bar ? { height: bar } : undefined} />
          </Flex>
        ))}
        {/* The answer's actions. */}
        <Flex align="center" gap="4" style={{ ...rowWave(LINES.length), height: 24, marginTop: 28, paddingLeft: 'var(--space-2)' }}>
          {Array.from({ length: 5 }, (_, i) => (
            <SkeletonGlyph key={i} size={16} />
          ))}
        </Flex>
      </Box>
    </Box>
  );
}

/** The same in the conversation's own column, for a page that has no message list yet. It fills the pane, so what is under it stays at the foot. */
export function ConversationSkeletonColumn() {
  const isMobile = useIsMobile();
  return (
    <Box style={{ flex: 1, minHeight: 0, width: '100%', overflow: 'hidden' }}>
      {/* The question starts where the loaded one does. */}
      <Box style={{ ...chatMessageColumnStyle(), margin: '0 auto', paddingTop: isMobile ? 23 : 37 }}>
        <ConversationSkeleton />
      </Box>
    </Box>
  );
}

/** The composer's box, empty, while it is not yet known whether the reader may write in this chat. */
export function ComposerSkeleton() {
  const isMobile = useIsMobile();
  return (
    <Box
      aria-hidden="true"
      data-testid="composer-skeleton"
      style={{
        height: isMobile ? 98 : 94,
        boxSizing: 'border-box',
        padding: 'var(--space-4)',
        background: 'var(--effects-translucent)',
        border: '1px solid var(--border-subtle)',
        borderRadius: 'var(--radius-1)',
      }}
    >
      <Flex direction="column" justify="between" style={{ ...fadeIn, height: '100%' }}>
        <SkeletonBar width="min(216px, 60%)" />
        <Flex align="center" justify="between">
          <SkeletonGlyph size={16} />
          <SkeletonGlyph size={24} />
        </Flex>
      </Flex>
    </Box>
  );
}
