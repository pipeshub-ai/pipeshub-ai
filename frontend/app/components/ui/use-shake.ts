'use client';

import { useCallback, useRef } from 'react';

/** A short sideways shake for what must be fixed. Put `ref` on the field and call `shake()` when the submit fails. */
export function useShake<T extends HTMLElement = HTMLDivElement>() {
  const ref = useRef<T>(null);
  const shake = useCallback(() => {
    const el = ref.current;
    if (!el?.animate || window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) return;
    el.getAnimations?.().forEach((a) => a.id === 'shake' && a.cancel());
    el.animate({ translate: ['0px', '-6px', '5px', '-3px', '2px', '0px'], easing: 'ease-in-out' }, { duration: 340, id: 'shake' });
  }, []);
  return { ref, shake };
}
