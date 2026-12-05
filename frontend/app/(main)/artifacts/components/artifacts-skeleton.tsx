'use client';

import { Box, Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { ShimmerBar, SrLabel } from '@/app/components/data-display/page-skeletons';
import { useIsMobile, useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';

// Column metrics mirror `ArtifactsListView`, so rows do not shift when data arrives.
const COLUMN = { type: 140, date: 140, size: 90, actions: 48 };
const ROWS = 9;
const CARDS = 15;

const NAME_WIDTHS = ['58%', '72%', '46%', '66%', '52%', '78%', '42%', '62%', '56%'];
const CHAT_WIDTHS = ['70%', '54%', '82%', '62%', '48%', '76%', '58%', '68%', '44%'];

/** The list's loading picture: the real column header (static text) over rows shaped like `ListRow`. */
export function ArtifactsListSkeleton({ label }: { label: string }) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const belowDesktop = useIsBelowDesktop();

  const headerCell = (text: string, style: React.CSSProperties) => (
    <Flex align="center" style={{ padding: '0 var(--space-2)', boxSizing: 'border-box', ...style }}>
      <Text size="1" weight="medium" style={{ color: 'var(--slate-11)', whiteSpace: 'nowrap' }}>
        {text}
      </Text>
    </Flex>
  );
  const cell = (style: React.CSSProperties, child: React.ReactNode) => (
    <Flex align="center" style={{ padding: '0 var(--space-2)', boxSizing: 'border-box', minWidth: 0, ...style }}>
      {child}
    </Flex>
  );

  return (
    <Flex direction="column" role="status" aria-busy="true" aria-label={label} style={{ flex: 1, minHeight: 0 }}>
      <SrLabel label={label} />
      <Flex
        align="center"
        style={{
          height: 36,
          padding: '0 var(--space-4)',
          borderBottom: '1px solid var(--olive-3)',
          background: 'var(--olive-2)',
          flexShrink: 0,
        }}
      >
        {headerCell(t('artifacts.name'), { flex: '2 1 0' })}
        {!isMobile && (
          <>
            {headerCell(t('filter.type'), { width: COLUMN.type, flexShrink: 0 })}
            {!belowDesktop && headerCell(t('artifacts.conversation'), { flex: '1 1 0' })}
            {headerCell(t('filter.dateCreated'), { width: COLUMN.date, flexShrink: 0 })}
            {headerCell(t('artifacts.size'), { width: COLUMN.size, flexShrink: 0 })}
          </>
        )}
        <Box style={{ width: COLUMN.actions, flexShrink: 0 }} />
      </Flex>
      <Box style={{ flex: 1, overflow: 'hidden' }}>
        {Array.from({ length: ROWS }, (_, i) => {
          const d = i * 60;
          return (
            <Flex
              key={i}
              align="center"
              style={{
                minHeight: isMobile ? 60 : 48,
                padding: '0 var(--space-4)',
                borderBottom: '1px solid var(--olive-3)',
              }}
            >
              <Flex align="center" gap="3" style={{ flex: '2 1 0', minWidth: 0, padding: '0 var(--space-2)' }}>
                <ShimmerBar width={20} height={20} radius="var(--radius-2)" delay={d} />
                <Flex direction="column" gap="1" style={{ flex: 1, minWidth: 0 }}>
                  <ShimmerBar width={NAME_WIDTHS[i % NAME_WIDTHS.length]} height={12} radius="999px" delay={d + 30} />
                  {(isMobile || belowDesktop) && (
                    <ShimmerBar width="40%" height={10} radius="999px" delay={d + 60} />
                  )}
                </Flex>
              </Flex>
              {!isMobile && (
                <>
                  {cell({ width: COLUMN.type, flexShrink: 0 }, <ShimmerBar width="56%" height={12} radius="999px" delay={d + 40} />)}
                  {!belowDesktop &&
                    cell({ flex: '1 1 0' }, <ShimmerBar width={CHAT_WIDTHS[i % CHAT_WIDTHS.length]} height={12} radius="999px" delay={d + 50} />)}
                  {cell({ width: COLUMN.date, flexShrink: 0 }, <ShimmerBar width="64%" height={12} radius="999px" delay={d + 60} />)}
                  {cell({ width: COLUMN.size, flexShrink: 0 }, <ShimmerBar width="46%" height={12} radius="999px" delay={d + 70} />)}
                </>
              )}
              <Box style={{ width: COLUMN.actions, flexShrink: 0 }} />
            </Flex>
          );
        })}
      </Box>
    </Flex>
  );
}

/** The grid's loading picture: cards with `GridCard`'s frame, 132px thumbnail and text block. */
export function ArtifactsGridSkeleton({ label }: { label: string }) {
  return (
    <Box
      role="status"
      aria-busy="true"
      aria-label={label}
      style={{
        flex: 1,
        overflow: 'hidden',
        padding: 'var(--space-4)',
        display: 'grid',
        gridTemplateColumns: 'repeat(auto-fill, minmax(200px, 1fr))',
        gridAutoRows: 'max-content',
        gap: 'var(--space-4)',
        alignContent: 'start',
      }}
    >
      <SrLabel label={label} />
      {Array.from({ length: CARDS }, (_, i) => {
        const d = (i % 5) * 70;
        return (
          <Flex
            key={i}
            direction="column"
            style={{
              border: '1px solid var(--olive-4)',
              borderRadius: 'var(--radius-3)',
              background: 'var(--color-panel-solid)',
              overflow: 'hidden',
            }}
          >
            <Flex
              align="center"
              justify="center"
              style={{ height: 132, background: 'var(--olive-2)', borderBottom: '1px solid var(--olive-3)' }}
            >
              <ShimmerBar width={40} height={40} radius="var(--radius-3)" delay={d} />
            </Flex>
            <Flex direction="column" gap="1" style={{ padding: 'var(--space-3)' }}>
              <Flex align="center" style={{ height: 20 }}>
                <ShimmerBar width={NAME_WIDTHS[i % NAME_WIDTHS.length]} height={12} radius="999px" delay={d + 30} />
              </Flex>
              <Flex align="center" style={{ height: 16 }}>
                <ShimmerBar width="74%" height={10} radius="999px" delay={d + 60} />
              </Flex>
              <Flex align="center" style={{ height: 16 }}>
                <ShimmerBar width={CHAT_WIDTHS[i % CHAT_WIDTHS.length]} height={10} radius="999px" delay={d + 90} />
              </Flex>
            </Flex>
          </Flex>
        );
      })}
    </Box>
  );
}
