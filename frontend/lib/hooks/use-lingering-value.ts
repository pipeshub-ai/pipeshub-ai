'use client';

import { useEffect, useState } from 'react';

/** How long a closing dialog or side sheet animates (side-panel-out is 180ms; Radix's own dialogs are shorter). */
export const CLOSE_ANIMATION_MS = 240;

/**
 * Keeps the last value for a moment after it goes back to null, so a dialog drawn from it (`{item && <Dialog …/>}`)
 * can play its close animation before it unmounts. `open` turns false at once; `value` stays until the animation ends.
 */
export function useLingeringValue<T>(
  value: T | null | undefined,
  ms: number = CLOSE_ANIMATION_MS,
): { value: T | null | undefined; open: boolean } {
  const [kept, setKept] = useState(value);
  if (value != null && value !== kept) setKept(value);
  const closing = value == null && kept != null;
  useEffect(() => {
    if (!closing) return undefined;
    const timer = setTimeout(() => setKept(null), ms);
    return () => clearTimeout(timer);
  }, [closing, ms]);
  return { value: value ?? kept, open: value != null };
}
