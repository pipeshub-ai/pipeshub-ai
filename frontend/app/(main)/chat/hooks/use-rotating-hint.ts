'use client';

import { useEffect, useState } from 'react';

/** How long each hint of the empty composer shows before the next one. */
export const HINT_INTERVAL_MS = 4000;

const REDUCED_MOTION = '(prefers-reduced-motion: reduce)';

function prefersReducedMotion(): boolean {
  return typeof window !== 'undefined' && Boolean(window.matchMedia?.(REDUCED_MOTION).matches);
}

/**
 * The hint the empty composer shows now: `hints[0]` (its placeholder), then each of the others in turn, every
 * `HINT_INTERVAL_MS`, round and round. It rests on the first hint while `active` is false (the box holds text, a
 * dictation or an action runs), while the tab is hidden, and always under reduced motion. A new list starts again at
 * its first hint.
 */
export function useRotatingHint(hints: readonly string[], active: boolean): string {
  const [index, setIndex] = useState(0);
  const [reduced, setReduced] = useState(prefersReducedMotion);
  const [hidden, setHidden] = useState(() => typeof document !== 'undefined' && document.hidden);
  const listKey = hints.join('\u0000');
  const rotates = active && hints.length > 1 && !reduced && !hidden;

  useEffect(() => {
    const query = typeof window !== 'undefined' ? window.matchMedia?.(REDUCED_MOTION) : undefined;
    if (!query) return;
    const onChange = () => setReduced(query.matches);
    query.addEventListener?.('change', onChange);
    return () => query.removeEventListener?.('change', onChange);
  }, []);

  useEffect(() => {
    if (typeof document === 'undefined') return;
    const onVisibility = () => setHidden(document.hidden);
    document.addEventListener('visibilitychange', onVisibility);
    return () => document.removeEventListener('visibilitychange', onVisibility);
  }, []);

  // Back to the placeholder whenever rotation stops or the list changes: typed text cleared later starts from it.
  useEffect(() => {
    setIndex(0);
    if (!rotates) return;
    const timer = window.setInterval(() => setIndex((i) => i + 1), HINT_INTERVAL_MS);
    return () => window.clearInterval(timer);
  }, [rotates, listKey]);

  if (hints.length === 0) return '';
  return hints[rotates ? index % hints.length : 0];
}
