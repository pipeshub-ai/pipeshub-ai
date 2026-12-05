'use client';

import { useLayoutEffect, type RefObject } from 'react';

/**
 * Opens or closes a column beside the chat by its width, so the chat narrows or widens instead of jumping. The
 * column's content (its last child) keeps its width and slides in from the right edge. `cancel` puts it back as it was.
 */
export function slideColumn(column: HTMLElement, way: 'in' | 'out'): { finished: Promise<unknown>; cancel: () => void } {
  const content = column.lastElementChild as HTMLElement | null;
  const reduced =
    typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)')?.matches;
  if (typeof column.animate !== 'function' || !content || reduced) return { finished: Promise.resolve(), cancel: () => {} };
  const width = `${column.getBoundingClientRect().width}px`;
  const before = [column.style.overflow, column.style.justifyContent, content.style.minWidth, content.style.flexShrink];
  column.style.overflow = 'hidden';
  column.style.justifyContent = 'flex-end';
  content.style.minWidth = `${content.getBoundingClientRect().width}px`;
  content.style.flexShrink = '0';
  const restore = () => {
    [column.style.overflow, column.style.justifyContent, content.style.minWidth, content.style.flexShrink] = before;
  };
  const frames = [
    { width: '0px', minWidth: '0px' },
    { width, minWidth: width },
  ];
  const animation = column.animate(way === 'in' ? frames : frames.reverse(), {
    duration: way === 'in' ? 240 : 200,
    easing: 'cubic-bezier(0.32, 0.72, 0, 1)',
    // Closing holds at nothing until the column is gone.
    fill: way === 'out' ? 'forwards' : 'none',
  });
  const finished = animation.finished.then(
    () => {
      if (way === 'in') restore();
    },
    () => undefined,
  );
  return {
    finished,
    cancel: () => {
      animation.cancel();
      restore();
    },
  };
}

/**
 * Slides a column in when it mounts and out when `open` turns false. The caller keeps it mounted while it closes
 * (useLingeringValue).
 */
export function useColumnSlide(ref: RefObject<HTMLElement | null>, open: boolean): void {
  useLayoutEffect(() => {
    const column = ref.current;
    if (!column) return undefined;
    return slideColumn(column, open ? 'in' : 'out').cancel;
  }, [ref, open]);
}
