import type React from 'react';

/** Side padding of every workspace page: one gutter and one content width (`--page-inset`, app/design-system.css). */
export const PAGE_INSET = 'var(--page-inset)';
export const TOUCH_TARGET_PX = 44;

/** Overlay width that never exceeds the viewport minus 16px gutters. */
export const overlayWidth = (px: number): string => `min(${px}px, calc(100vw - 32px))`;

/**
 * Radix buttons are content-box, so without border-box their padding lands on top of the
 * minimum: a ghost IconButton came out 56px and overran gutters sized for 44.
 */
export const touchTarget = (enabled: boolean): React.CSSProperties | undefined =>
  enabled ? { minWidth: TOUCH_TARGET_PX, minHeight: TOUCH_TARGET_PX, boxSizing: 'border-box' } : undefined;

/** Right-docked side panel: inset 0 and square on phones, 10px-inset card (never wider than the viewport) elsewhere. */
export const sidePanelFrame = (isMobile: boolean): React.CSSProperties =>
  isMobile
    ? { position: 'fixed', inset: 0, width: '100%', maxWidth: 'none', maxHeight: 'none', borderRadius: 0 }
    : {
        position: 'fixed',
        top: 10,
        right: 10,
        bottom: 10,
        width: '37.5rem',
        maxWidth: 'calc(100vw - 20px)',
        maxHeight: 'calc(100vh - 20px)',
      };
