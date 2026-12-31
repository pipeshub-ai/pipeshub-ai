'use client';

import { useState, type CSSProperties, type KeyboardEvent, type PointerEvent } from 'react';
import { Text, VisuallyHidden } from '@radix-ui/themes';
import { appLocale } from '@/lib/utils/app-locale';
import { everyNth, ticks } from './scale';
import type { ChartProps } from './types';

const PLOT_HEIGHT = 160;
const MOST_LABELS = 4;

const dot = (left: number, top: number): CSSProperties => ({
  position: 'absolute',
  left: `${left}%`,
  top: `${top}%`,
  width: 8,
  height: 8,
  borderRadius: '50%',
  transform: 'translate(-50%, -50%)',
  background: 'var(--chart-mark)',
  boxShadow: '0 0 0 2px var(--surface-raised)',
});

/** One line over months. The pointer or the arrow keys, which also say it aloud, read it month by month; the table view holds every number. */
export function LineChart({ points, summary, format }: ChartProps) {
  const [reading, setReading] = useState<{ at: number; aloud: boolean } | null>(null);
  const last = points.length - 1;
  if (last < 0) return null;
  const axis = ticks(Math.max(...points.map((p) => p.count)));
  const top = axis[axis.length - 1];
  const x = (i: number) => (last === 0 ? 50 : (i / last) * 100);
  const y = (count: number) => 100 - (count / top) * 100;
  const compact = new Intl.NumberFormat(appLocale(), { notation: top >= 10_000 ? 'compact' : 'standard' });

  // A refresh can bring fewer months than there were when the reading began.
  const at = reading === null ? null : Math.min(reading.at, last);
  const read = at === null ? null : points[at];

  const onKeyDown = (event: KeyboardEvent) => {
    const from = at ?? last;
    const to = { ArrowLeft: Math.max(0, from - 1), ArrowRight: Math.min(last, from + 1), Home: 0, End: last }[event.key];
    if (to === undefined) return;
    event.preventDefault();
    setReading({ at: to, aloud: true });
  };
  const onPointerMove = (event: PointerEvent<HTMLDivElement>) => {
    const box = event.currentTarget.getBoundingClientRect();
    setReading({ at: Math.min(last, Math.max(0, Math.round(((event.clientX - box.left) / (box.width || 1)) * last))), aloud: false });
  };

  return (
    <div style={{ position: 'relative', display: 'grid', gridTemplateColumns: 'auto minmax(0, 1fr)', columnGap: 'var(--space-2)', padding: 'var(--space-4) var(--space-3) 0 0' }}>
      <div aria-hidden="true" style={{ position: 'relative', height: PLOT_HEIGHT }}>
        {/* Holds the column as wide as its widest number. */}
        <Text size="1" style={{ visibility: 'hidden' }}>{compact.format(top)}</Text>
        {axis.map((tick) => (
          <Text key={tick} size="1" style={{ position: 'absolute', right: 0, top: `${y(tick)}%`, transform: 'translateY(-50%)', color: 'var(--text-secondary)', fontVariantNumeric: 'tabular-nums' }}>
            {compact.format(tick)}
          </Text>
        ))}
      </div>
      <div
        role="img"
        aria-label={summary}
        tabIndex={0}
        onKeyDown={onKeyDown}
        onFocus={() => setReading((now) => now ?? { at: last, aloud: false })}
        onBlur={() => setReading(null)}
        onPointerMove={onPointerMove}
        onPointerLeave={() => setReading(null)}
        style={{ position: 'relative', height: PLOT_HEIGHT }}
      >
        {axis.map((tick) => (
          <div key={tick} style={{ position: 'absolute', insetInline: 0, top: `${y(tick)}%`, height: 1, background: 'var(--border-default)' }} />
        ))}
        <svg viewBox="0 0 100 100" preserveAspectRatio="none" width="100%" height="100%" aria-hidden="true" style={{ position: 'absolute', inset: 0, overflow: 'visible' }}>
          <polyline
            points={points.map((p, i) => `${x(i)},${y(p.count)}`).join(' ')}
            fill="none"
            stroke="var(--chart-mark)"
            strokeWidth={2}
            strokeLinejoin="round"
            strokeLinecap="round"
            vectorEffect="non-scaling-stroke"
          />
        </svg>
        <div style={dot(x(last), y(points[last].count))} />
        {read === null ? (
          <Text size="1" weight="medium" style={{ position: 'absolute', right: last === 0 ? '50%' : 0, top: `${y(points[last].count)}%`, transform: 'translate(4px, calc(-100% - 8px))', color: 'var(--text-primary)' }}>
            {format(points[last].count)}
          </Text>
        ) : (
          <>
            <div style={{ position: 'absolute', left: `${x(at!)}%`, top: 0, bottom: 0, width: 1, background: 'var(--text-secondary)' }} />
            <div style={dot(x(at!), y(read.count))} />
            <div
              data-testid="chart-reading"
              style={{
                position: 'absolute', top: 0, left: `${x(at!)}%`, zIndex: 1, pointerEvents: 'none', whiteSpace: 'nowrap',
                transform: `translate(${x(at!) > 50 ? 'calc(-100% - 8px)' : '8px'}, -50%)`,
                padding: 'var(--space-1) var(--space-2)', borderRadius: 'var(--radius-2)',
                background: 'var(--surface-raised)', border: '1px solid var(--border-default)', boxShadow: 'var(--shadow-3)',
              }}
            >
              <Text as="div" size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>{format(read.count)}</Text>
              <Text as="div" size="1" style={{ color: 'var(--text-secondary)' }}>{read.label}</Text>
            </div>
          </>
        )}
      </div>
      <div />
      <div aria-hidden="true" style={{ position: 'relative', height: 24 }}>
        {everyNth(points.length, MOST_LABELS).map((i) => (
          <Text
            key={points[i].key}
            size="1"
            style={{ position: 'absolute', top: 6, left: `${x(i)}%`, whiteSpace: 'nowrap', color: 'var(--text-secondary)', transform: `translateX(${i === last && last > 0 ? 'calc(-100% + 8px)' : i === 0 && last > 0 ? '0' : '-50%'})` }}
          >
            {points[i].label}
          </Text>
        ))}
      </div>
      {/* Outside the picture, whose inside is not read. */}
      <VisuallyHidden aria-live="polite" aria-atomic="true">{read && reading?.aloud ? `${read.label}: ${format(read.count)}` : ''}</VisuallyHidden>
    </div>
  );
}
