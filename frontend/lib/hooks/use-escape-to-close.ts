import { useEffect, useRef } from 'react';

/**
 * Closes a surface that is part of the page (a side panel, a docked preview) on Escape, wherever the focus is. An
 * Escape that closed something on top of it, or that a field used, does not count: those mark the key as handled, so
 * this waits until every other listener has seen it.
 */
export function useEscapeToClose(enabled: boolean, onClose: () => void): void {
  const close = useRef(onClose);
  useEffect(() => {
    close.current = onClose;
  });
  useEffect(() => {
    if (!enabled) return undefined;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || e.isComposing) return;
      window.setTimeout(() => {
        if (!e.defaultPrevented) close.current();
      });
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [enabled]);
}
