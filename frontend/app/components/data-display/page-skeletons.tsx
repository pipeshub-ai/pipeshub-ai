'use client';

import React from 'react';
import { Box, Flex, Grid } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { pagePaddingX } from '@/app/components/ui/responsive';

/**
 * Shimmer placeholders for pages that load data before showing it. They mirror the shape of
 * what replaces them (card grids, instance cards, list rows, settings forms) so the page does
 * not jump when data arrives. Their bars are the list skeleton's (`.skeleton-shimmer` on
 * --fill-active), staggered so neighbouring bars ripple, and carry `aria-busy` with a label so assistive tech announces the load.
 */

/** Visually hidden text so the status region has a readable name, not only bars. */
export function SrLabel({ label }: { label?: string }) {
  const { t } = useTranslation();
  const text = label || t('common.loading');
  return (
    <span
      style={{
        position: 'absolute',
        width: 1,
        height: 1,
        margin: -1,
        padding: 0,
        overflow: 'hidden',
        clip: 'rect(0 0 0 0)',
        whiteSpace: 'nowrap',
        border: 0,
      }}
    >
      {text}
    </span>
  );
}

export function ShimmerBar({
  width = '100%',
  height = 14,
  delay = 0,
  radius = 'var(--radius-1)',
  style,
}: {
  width?: string | number;
  height?: number;
  /** Stagger in ms so neighbouring bars do not pulse in lockstep. */
  delay?: number;
  radius?: string;
  style?: React.CSSProperties;
}) {
  return (
    <Box
      aria-hidden="true"
      className="skeleton-shimmer"
      style={{
        width,
        maxWidth: '100%',
        height,
        flexShrink: 0,
        borderRadius: radius,
        backgroundColor: 'var(--fill-active)',
        animationDelay: `${delay}ms`,
        ...style,
      }}
    />
  );
}

/** Holds the place of one sign-in button while its provider's settings load. */
export function SignInButtonSkeleton() {
  return (
    <Box role="status" aria-busy="true" style={{ position: 'relative', width: '100%' }}>
      <SrLabel />
      <ShimmerBar height={40} radius="var(--radius-3)" />
    </Box>
  );
}

type GridColumns = React.ComponentProps<typeof Grid>['columns'];

/** A line of text: a box as tall as the line, a bar a little shorter inside it. */
export function TextLine({ width, lh, delay = 0 }: { width: string | number; lh: number; delay?: number }) {
  return (
    <Flex align="center" style={{ height: lh, width: '100%' }}>
      <ShimmerBar width={width} height={lh - 8} delay={delay} />
    </Flex>
  );
}

export type CatalogCardVariant = 'catalog' | 'skill' | 'mcp' | 'oauth';

const CARD_FRAME: React.CSSProperties = {
  width: '100%',
  padding: 12,
  backgroundColor: 'var(--olive-2)',
  border: '1px solid var(--olive-3)',
  borderRadius: 'var(--radius-1)',
};

/**
 * One catalog card as the real ones are laid out (measured at 1440px):
 * - `catalog` (connectors, actions): 32px icon tile, name, two lines of description, 32px button; 190px tall.
 * - `skill`: 48px header row (icon, status toggle), name, two small lines, version line, button; 230px tall.
 * - `mcp`: icon beside the name, two small lines, a right-aligned button; 142px tall.
 */
function CatalogCardSkeleton({ variant, i }: { variant: CatalogCardVariant; i: number }) {
  const d = i * 70;
  if (variant === 'skill') {
    return (
      <Flex direction="column" gap="6" style={CARD_FRAME}>
        <Flex direction="column" gap="3">
          <Flex align="center" justify="between" style={{ height: 48 }}>
            <ShimmerBar width={32} height={32} radius="var(--radius-1)" delay={d} />
            <Flex align="center" gap="2">
              <ShimmerBar width={52} height={12} delay={d + 30} />
              <ShimmerBar width={28} height={16} radius="999px" delay={d + 60} />
            </Flex>
          </Flex>
          <Flex direction="column" gap="1">
            <TextLine width="62%" lh={20} delay={d + 40} />
            <Box>
              <TextLine width="94%" lh={16} delay={d + 70} />
              <TextLine width="70%" lh={16} delay={d + 90} />
            </Box>
            <Box style={{ marginTop: 4 }}>
              <TextLine width="48%" lh={16} delay={d + 110} />
            </Box>
          </Flex>
        </Flex>
        <ShimmerBar width="100%" height={32} radius="var(--radius-2)" delay={d + 130} />
      </Flex>
    );
  }
  if (variant === 'oauth') {
    return (
      <Flex direction="column" style={{ ...CARD_FRAME, gap: 24 }}>
        <Flex direction="column" gap="3">
          <ShimmerBar width={32} height={32} radius="var(--radius-1)" delay={d} />
          <Flex direction="column" gap="2">
            <Box>
              <TextLine width="46%" lh={20} delay={d + 40} />
              <TextLine width="90%" lh={20} delay={d + 70} />
              <TextLine width="58%" lh={20} delay={d + 90} />
            </Box>
            <TextLine width="52%" lh={16} delay={d + 110} />
            <ShimmerBar width={96} height={20} radius="var(--radius-2)" delay={d + 130} />
          </Flex>
        </Flex>
        <ShimmerBar width="100%" height={32} radius="var(--radius-2)" delay={d + 150} />
      </Flex>
    );
  }
  if (variant === 'mcp') {
    return (
      <Flex direction="column" gap="3" style={CARD_FRAME}>
        <Flex direction="column" gap="2">
          <Flex align="center" gap="2">
            <ShimmerBar width={32} height={32} radius="var(--radius-1)" delay={d} />
            <Box style={{ flex: 1 }}>
              <TextLine width="48%" lh={20} delay={d + 40} />
            </Box>
          </Flex>
          <Box>
            <TextLine width="94%" lh={16} delay={d + 70} />
            <TextLine width="62%" lh={16} delay={d + 90} />
          </Box>
        </Flex>
        <Flex justify="end">
          <ShimmerBar width={91} height={32} radius="var(--radius-2)" delay={d + 120} />
        </Flex>
      </Flex>
    );
  }
  return (
    <Flex direction="column" style={{ ...CARD_FRAME, gap: 24 }}>
      <Flex direction="column" gap="3">
        <ShimmerBar width={32} height={32} radius="var(--radius-1)" delay={d} />
        <Flex direction="column" gap="1">
          <TextLine width="42%" lh={20} delay={d + 40} />
          <Box>
            <TextLine width="94%" lh={20} delay={d + 70} />
            <TextLine width="66%" lh={20} delay={d + 90} />
          </Box>
        </Flex>
      </Flex>
      <ShimmerBar width="100%" height={32} radius="var(--radius-2)" delay={d + 120} />
    </Flex>
  );
}

/** A grid of catalog cards sized like the real ones. `count` should fill about a screen. */
export function CardGridSkeleton({
  count = 12,
  variant = 'catalog',
  columns = { initial: '1', sm: '2', md: '3', lg: '3' },
  minCardWidth,
  gap = '4',
  label,
}: {
  count?: number;
  variant?: CatalogCardVariant;
  columns?: GridColumns;
  /** Use an auto-fill grid with this minimum card width (px) instead of `columns`. */
  minCardWidth?: number;
  gap?: React.ComponentProps<typeof Grid>['gap'];
  label?: string;
}) {
  return (
    <Grid
      role="status"
      aria-busy="true"
      columns={minCardWidth ? undefined : columns}
      gap={gap}
      style={{
        width: '100%',
        position: 'relative',
        ...(minCardWidth
          ? { gridTemplateColumns: `repeat(auto-fill, minmax(min(${minCardWidth}px, 100%), 1fr))` }
          : null),
      }}
    >
      <SrLabel label={label} />
      {Array.from({ length: count }).map((_, i) => (
        <CatalogCardSkeleton key={i} variant={variant} i={i} />
      ))}
    </Grid>
  );
}
/** The instance cards on a connector's page: header row, a few label/value rows, an action row. */
export function InstanceCardsSkeleton({ count = 2, label }: { count?: number; label?: string }) {
  return (
    <Box
      role="status"
      aria-busy="true"
      style={{
        display: 'grid',
        gridTemplateColumns: 'repeat(auto-fill, minmax(min(100%, 480px), 1fr))',
        gap: 'var(--space-4)',
        width: '100%',
        position: 'relative',
      }}
    >
      <SrLabel label={label} />
      {Array.from({ length: count }).map((_, i) => (
        <Flex
          key={i}
          direction="column"
          gap="4"
          style={{
            padding: 16,
            backgroundColor: 'var(--gray-2)',
            border: '1px solid var(--gray-3)',
            borderRadius: 'var(--radius-4)',
          }}
        >
          <Flex align="center" gap="2">
            <ShimmerBar width={32} height={32} radius="var(--radius-2)" delay={i * 100} />
            <ShimmerBar width="35%" height={16} delay={i * 100 + 40} />
            <Box style={{ flex: 1 }} />
            <ShimmerBar width={32} height={32} radius="var(--radius-2)" delay={i * 100 + 80} />
          </Flex>
          <Box style={{ height: 1, backgroundColor: 'var(--gray-a3)' }} />
          {[0.28, 0.34, 0.3, 0.22].map((labelWidth, r) => (
            <Flex key={r} align="center" gap="4">
              <ShimmerBar width={`${labelWidth * 100}%`} height={12} delay={i * 100 + r * 60} />
              <ShimmerBar width="30%" height={14} delay={i * 100 + r * 60 + 30} />
            </Flex>
          ))}
        </Flex>
      ))}
    </Box>
  );
}

/** Plain list rows (avatar-less): a leading mark, a title and a shorter subtitle. */
export function ListRowsSkeleton({
  rows = 8,
  label,
  padding = 'var(--space-3) var(--space-4)',
}: {
  rows?: number;
  label?: string;
  padding?: string;
}) {
  return (
    <Flex role="status" aria-busy="true" direction="column" style={{ width: '100%', position: 'relative' }}>
      <SrLabel label={label} />
      {Array.from({ length: rows }).map((_, i) => (
        <Flex
          key={i}
          align="center"
          gap="3"
          style={{ padding, borderBottom: '1px solid var(--gray-a3)' }}
        >
          <ShimmerBar width={16} height={16} radius="var(--radius-1)" delay={i * 70} />
          <Flex direction="column" gap="2" style={{ flex: 1, minWidth: 0 }}>
            <ShimmerBar width={`${55 + ((i * 13) % 30)}%`} height={14} delay={i * 70 + 30} />
            <ShimmerBar width={`${30 + ((i * 7) % 25)}%`} height={11} delay={i * 70 + 60} />
          </Flex>
        </Flex>
      ))}
    </Flex>
  );
}

/**
 * A framed table (header row + body rows) like the token and service-account lists:
 * columns share the width by `flex`, an optional fixed-width action column ends each row.
 */
export function ListTableSkeleton({
  flex,
  actionsWidth,
  rows = 8,
  twoLineFirstColumn = true,
  label,
}: {
  flex: number[];
  actionsWidth?: number;
  rows?: number;
  /** First column carries a name and a second, smaller line. */
  twoLineFirstColumn?: boolean;
  label?: string;
}) {
  return (
    <Flex
      role="status"
      aria-busy="true"
      direction="column"
      style={{
        width: '100%',
        position: 'relative',
        border: '1px solid var(--olive-3)',
        borderRadius: 'var(--radius-3)',
        overflow: 'hidden',
      }}
    >
      <SrLabel label={label} />
      <Flex
        align="center"
        style={{
          padding: 'var(--space-3) var(--space-4)',
          backgroundColor: 'var(--olive-2)',
          borderBottom: '1px solid var(--olive-3)',
        }}
      >
        {flex.map((f, c) => (
          <Box key={c} style={{ flex: f, minWidth: 0 }}>
            <TextLine width={`${40 + ((c * 17) % 30)}%`} lh={16} delay={c * 40} />
          </Box>
        ))}
        {actionsWidth ? <Box style={{ width: actionsWidth }} /> : null}
      </Flex>
      {Array.from({ length: rows }).map((_, r) => (
        <Flex
          key={r}
          align="center"
          style={{
            padding: 'var(--space-3) var(--space-4)',
            borderBottom: r === rows - 1 ? undefined : '1px solid var(--olive-3)',
          }}
        >
          {flex.map((f, c) => (
            <Box key={c} style={{ flex: f, minWidth: 0, paddingRight: 12 }}>
              {c === 0 && twoLineFirstColumn ? (
                <>
                  <TextLine width={`${46 + ((r * 11) % 30)}%`} lh={20} delay={r * 60} />
                  <TextLine width={`${30 + ((r * 7) % 25)}%`} lh={16} delay={r * 60 + 30} />
                </>
              ) : (
                <TextLine width={`${50 + ((r * 13 + c * 7) % 40)}%`} lh={20} delay={r * 60 + c * 20} />
              )}
            </Box>
          ))}
          {actionsWidth ? (
            <Flex gap="1" justify="end" style={{ width: actionsWidth }}>
              <ShimmerBar width={28} height={28} radius="var(--radius-2)" delay={r * 60} />
              <ShimmerBar width={28} height={28} radius="var(--radius-2)" delay={r * 60 + 30} />
            </Flex>
          ) : null}
        </Flex>
      ))}
    </Flex>
  );
}

/** Labelled form fields stacked in one column, as in a side panel's body. */
export function FormFieldsSkeleton({ fields = 5, label }: { fields?: number; label?: string }) {
  return (
    <Flex role="status" aria-busy="true" direction="column" gap="5" style={{ width: '100%', position: 'relative' }}>
      <SrLabel label={label} />
      {Array.from({ length: fields }).map((_, i) => (
        <Flex key={i} direction="column" gap="2">
          <ShimmerBar width={`${22 + ((i * 9) % 18)}%`} height={13} delay={i * 80} />
          <ShimmerBar width="100%" height={32} radius="var(--radius-2)" delay={i * 80 + 40} />
          <ShimmerBar width={`${45 + ((i * 11) % 30)}%`} height={11} delay={i * 80 + 80} />
        </Flex>
      ))}
    </Flex>
  );
}

/**
 * A settings page: heading + description, then a few cards, each with a title and field rows.
 * `heading={false}` leaves only the cards, for a section inside a page whose header stays; `style`
 * matches the real page's container (padding, max width) so nothing moves when it loads.
 */
export function SettingsPageSkeleton({
  sections = 3,
  label,
  heading = true,
  style,
}: {
  sections?: number;
  label?: string;
  heading?: boolean;
  style?: React.CSSProperties;
}) {
  return (
    <Flex
      role="status"
      aria-busy="true"
      direction="column"
      gap="5"
      style={{
        width: '100%',
        padding: `var(--space-6) ${pagePaddingX(100)}`,
        boxSizing: 'border-box',
        position: 'relative',
        ...style,
      }}
    >
      <SrLabel label={label} />
      {heading && (
        <Flex direction="column" gap="2">
          <ShimmerBar width={180} height={24} />
          <ShimmerBar width="48%" height={13} delay={60} />
        </Flex>
      )}
      {Array.from({ length: sections }).map((_, s) => (
        <Flex
          key={s}
          direction="column"
          gap="4"
          style={{
            padding: 16,
            backgroundColor: 'var(--olive-2)',
            border: '1px solid var(--olive-3)',
            borderRadius: 'var(--radius-2)',
          }}
        >
          <ShimmerBar width={`${24 + ((s * 8) % 14)}%`} height={16} delay={s * 100} />
          <ShimmerBar width="58%" height={11} delay={s * 100 + 40} />
          <ShimmerBar width="100%" height={32} radius="var(--radius-2)" delay={s * 100 + 80} />
          <ShimmerBar width="100%" height={32} radius="var(--radius-2)" delay={s * 100 + 120} />
        </Flex>
      ))}
    </Flex>
  );
}
