'use client';

import { Fragment } from 'react';
import { Text } from '@radix-ui/themes';
import type { ChartProps } from './types';

const THICKNESS = 16;

/** Lying bars, one per group, each with its number at the tip: nothing is left for a tooltip to say. */
export function BarChart({ points, summary, format }: ChartProps) {
  const most = Math.max(1, ...points.map((p) => p.count));
  // What the longest number may take, in digits, is kept free beside every bar, so that all bars are shares of one width.
  const digits = Math.max(1, ...points.map((p) => format(p.count).length)) + 1;
  return (
    <div
      role="img"
      aria-label={summary}
      style={{ display: 'grid', gridTemplateColumns: 'fit-content(40%) minmax(0, 1fr)', columnGap: 'var(--space-3)', rowGap: 'var(--space-2)', alignItems: 'center' }}
    >
      {points.map((point) => (
        <Fragment key={point.key}>
          <Text size="1" truncate title={point.label} dir="auto" style={{ color: 'var(--text-secondary)', textAlign: 'end' }}>
            {point.label}
          </Text>
          <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)', minWidth: 0, fontSize: 'var(--font-size-1)' }}>
            <div data-testid="bar" style={{ flexShrink: 0, width: `calc((100% - ${digits}ch - var(--space-2)) * ${point.count / most})`, minWidth: point.count > 0 ? 2 : 0 }}>
              <svg width="100%" height={THICKNESS} style={{ display: 'block' }} aria-hidden="true">
                <rect width="100%" height={THICKNESS} rx={4} fill="var(--chart-mark)" />
                {/* Square where the bar starts. */}
                <rect width="50%" height={THICKNESS} fill="var(--chart-mark)" />
              </svg>
            </div>
            <Text size="1" weight="medium" style={{ flexShrink: 0, color: 'var(--text-primary)', fontVariantNumeric: 'tabular-nums' }}>
              {format(point.count)}
            </Text>
          </div>
        </Fragment>
      ))}
    </div>
  );
}
