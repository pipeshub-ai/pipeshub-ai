'use client';

import { useLayoutEffect, useRef, type ReactNode } from 'react';
import { Card } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import type { GraphEngine } from '../engine/types';
import type { NodeId } from '../types';

type Where = 'right' | 'below';

/**
 * A card tied to a node: it is placed beside (or under) the node's disc and moved on every frame the engine draws, so it
 * follows a drag, the zoom, a pan and a layout settling. `from` (the pointer) is only where it starts. Near the edge of
 * the picture it switches side; when the node is out of view it hides.
 */
export function FollowCard({ id, getEngine, from, where = 'right', interactive = false, role, children }: {
  id: NodeId;
  getEngine: () => GraphEngine | null;
  from?: { x: number; y: number };
  where?: Where;
  interactive?: boolean;
  role?: string;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const engine = getEngine();
    const place = () => {
      const el = ref.current;
      if (!el) return;
      const at = engine?.screenPosition?.(id) ?? null;
      const width = el.parentElement?.clientWidth ?? Infinity;
      const height = el.parentElement?.clientHeight ?? Infinity;
      const w = el.offsetWidth;
      const h = el.offsetHeight;
      if (!at) {
        // Not drawn (yet): by the pointer if there is one, else out of the way.
        el.style.visibility = from ? 'visible' : 'hidden';
        if (from) el.style.transform = `translate(${Math.round(from.x + 14)}px, ${Math.round(from.y + 14)}px)`;
        return;
      }
      const sized = width > 0 && height > 0;
      el.style.visibility = sized && (at.x < -at.r || at.y < -at.r || at.x > width + at.r || at.y > height + at.r) ? 'hidden' : 'visible';
      const gap = at.r + 10;
      let left: number;
      let top: number;
      if (where === 'below') {
        left = Math.max(8, Math.min(at.x - w / 2, width - w - 8));
        top = Math.min(at.y + gap, height - h - 8);
      } else {
        left = at.x + gap;
        if (left + w > width - 8) left = Math.max(8, at.x - gap - w);
        top = Math.max(8, Math.min(at.y - h / 2, height - h - 8));
      }
      el.style.transform = `translate(${Math.round(left)}px, ${Math.round(Math.max(8, top))}px)`;
    };
    place();
    return engine?.onFrame?.(place);
  }, [getEngine, id, from?.x, from?.y, where]);
  return (
    <Card
      ref={ref}
      size="1"
      role={role}
      style={{
        // No transform here: the layout effect owns it, and a re-render must not put the card back at the pointer.
        position: 'absolute', left: 0, top: 0, zIndex: interactive ? 5 : 4, visibility: 'hidden',
        pointerEvents: interactive ? 'auto' : 'none', maxWidth: 280, boxShadow: 'var(--shadow-3)', padding: '8px 10px',
      }}
    >
      {children}
    </Card>
  );
}

/** What is left of a group to read: the exact number when the count is exact, otherwise nothing countable. */
export const remaining = (g: { exact: boolean; total: number; members: readonly unknown[] }): number | null =>
  g.exact ? Math.max(0, g.total - g.members.length) : null;

/** The words on a "more" control: "+12 more" when the count is known, "Show more" when it is only a bound. */
export function useMoreText() {
  const { t, i18n } = useTranslation();
  return (g: Parameters<typeof remaining>[0]): string => {
    const n = remaining(g);
    return n ? t('graph.ui.moreCount', { n: n.toLocaleString(i18n.language) }) : t('graph.ui.moreRow');
  };
}
