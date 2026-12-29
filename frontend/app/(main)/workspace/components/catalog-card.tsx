'use client';

import React, { useState } from 'react';
import { Box, Flex, Grid, Text } from '@radix-ui/themes';
import { Card } from '@/app/components/ui/card';
import { IconTile } from '@/app/components/ui/icon-tile';
import { ShimmerBar, SrLabel, TextLine } from '@/app/components/data-display/page-skeletons';

const lineClamp = (lines: number): React.CSSProperties => ({
  display: '-webkit-box',
  WebkitLineClamp: lines,
  WebkitBoxOrient: 'vertical',
  overflow: 'hidden',
  overflowWrap: 'anywhere',
});

export interface CatalogCardProps extends Omit<React.ComponentPropsWithoutRef<typeof Card>, 'title' | 'onPress' | 'interactive' | 'padding'> {
  /** The service's mark, drawn at 18px inside the tile. */
  logo: React.ReactNode;
  title: string;
  /** One small line under the title: a category, a type. */
  meta?: React.ReactNode;
  description?: React.ReactNode;
  /** At the end of the title row: a status badge, a menu. */
  corner?: React.ReactNode;
  /** Small lines under the description. */
  children?: React.ReactNode;
  /** At the start of the bottom row: how many are set up, a switch. */
  status?: React.ReactNode;
  /** At the end of the bottom row: one small button. */
  action?: React.ReactNode;
  /** The whole card opens this, and its title is the link for the keyboard. Controls inside must stop their own click. */
  onOpen?: () => void;
}

/** One thing that can be set up or opened: a connector, an app's actions, an MCP server, a skill, a bot. */
export function CatalogCard({ logo, title, meta, description, corner, children, status, action, onOpen, style, ...rest }: CatalogCardProps) {
  const name = (
    <Text as="span" size="2" weight="medium" title={title} style={{ color: 'var(--text-primary)', ...lineClamp(2) }}>
      {title}
    </Text>
  );
  return (
    <Card
      {...rest}
      {...(onOpen ? { onClick: onOpen } : {})}
      interactive={!!onOpen}
      style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-3)', width: '100%', ...style }}
    >
      <Flex align="start" gap="3" style={{ minWidth: 0 }}>
        <IconTile>{logo}</IconTile>
        <Flex direction="column" justify="center" style={{ flex: 1, minWidth: 0, minHeight: 32 }}>
          {onOpen ? (
            <button
              type="button"
              role="link"
              className="title-link"
              onClick={(e) => {
                e.stopPropagation();
                onOpen();
              }}
            >
              {name}
            </button>
          ) : (
            name
          )}
          {meta && (
            <Text size="1" truncate style={{ color: 'var(--text-secondary)' }}>
              {meta}
            </Text>
          )}
        </Flex>
        {corner && (
          <Flex align="center" gap="1" flexShrink="0" style={{ minHeight: 32 }}>
            {corner}
          </Flex>
        )}
      </Flex>
      {description && (
        <Text as="div" size="2" style={{ color: 'var(--text-secondary)', ...lineClamp(2) }}>
          {description}
        </Text>
      )}
      {children}
      {(status || action) && (
        <Flex align="center" justify="between" wrap="wrap" gap="2" style={{ marginTop: 'auto', minHeight: 'var(--control-sm)' }}>
          <Flex align="center" gap="2" wrap="wrap" style={{ minWidth: 0 }}>
            {status}
          </Flex>
          {action}
        </Flex>
      )}
    </Card>
  );
}

/** The row between a page's header and its cards: filter tabs first, the search at the end, one under the other on a phone. */
export function CatalogToolbar({ tabs, search }: { tabs?: React.ReactNode; search?: React.ReactNode }) {
  return (
    <Flex align="center" justify="between" wrap="wrap" gap="3" style={{ width: '100%' }}>
      {tabs && (
        // The tabs scroll sideways instead of running off a narrow screen.
        <Box className="no-scrollbar tab-scroll-fade" style={{ maxWidth: '100%', overflowX: 'auto' }}>
          {tabs}
        </Box>
      )}
      {search && <Box width={{ initial: '100%', sm: '240px' }}>{search}</Box>}
    </Flex>
  );
}

const GRID_COLUMNS = 'repeat(auto-fill, minmax(min(280px, 100%), 1fr))';

export interface CatalogGridProps extends React.ComponentPropsWithoutRef<'div'> {
  /** In place of the grid when it has no cards. Keep the grid mounted while a filter runs, so its cards arrive once only. */
  empty?: React.ReactNode;
}

/** The grid of catalogue cards. They follow one another in the first time; cards a filter brings back are just there. */
export function CatalogGrid({ children, empty = null, style, ...rest }: CatalogGridProps) {
  const [arrived, setArrived] = useState(false);
  if (React.Children.toArray(children).length === 0) return <>{empty}</>;
  return (
    <Grid
      gap="4"
      {...rest}
      className={arrived ? undefined : 'stagger'}
      onAnimationEnd={(e) => {
        if (e.target === e.currentTarget.lastElementChild) setArrived(true);
      }}
      style={{ width: '100%', gridTemplateColumns: GRID_COLUMNS, ...style }}
    >
      {children}
    </Grid>
  );
}

/** Stands in for a CatalogGrid while its data loads, card for card. */
export function CatalogGridSkeleton({ count = 12, label }: { count?: number; label: string }) {
  return (
    <Grid role="status" aria-busy="true" gap="4" style={{ position: 'relative', width: '100%', gridTemplateColumns: GRID_COLUMNS }}>
      <SrLabel label={label} />
      {Array.from({ length: count }, (_, i) => (
        <Card key={i} style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-3)' }}>
          <Flex align="center" gap="3">
            <ShimmerBar width={32} height={32} radius="var(--radius-2)" delay={i * 70} />
            <TextLine width="56%" lh={20} delay={i * 70 + 40} />
          </Flex>
          <div>
            <TextLine width="94%" lh={20} delay={i * 70 + 70} />
            <TextLine width="62%" lh={20} delay={i * 70 + 90} />
          </div>
          <Flex justify="end">
            <ShimmerBar width={78} height={28} radius="var(--radius-2)" delay={i * 70 + 120} />
          </Flex>
        </Card>
      ))}
    </Grid>
  );
}
