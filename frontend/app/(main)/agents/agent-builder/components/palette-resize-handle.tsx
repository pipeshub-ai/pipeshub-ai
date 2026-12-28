'use client';

import React, { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

export const PALETTE_DEFAULT_WIDTH = 332;
export const PALETTE_MIN_WIDTH = 260;
export const PALETTE_MAX_WIDTH = 520;
const STORAGE_KEY = 'pipeshub-agent-palette-width';
const KEY_STEP = 16;

const clampWidth = (w: number) => Math.round(Math.min(PALETTE_MAX_WIDTH, Math.max(PALETTE_MIN_WIDTH, w)));

/** The palette's width on desktop, kept between visits as the chat sidebar's is. */
export function usePaletteWidth(): [number, (width: number) => void] {
  const [width, setWidth] = useState(PALETTE_DEFAULT_WIDTH);
  useEffect(() => {
    const stored = Number(window.localStorage.getItem(STORAGE_KEY));
    if (stored) setWidth(clampWidth(stored));
  }, []);
  const save = useCallback((next: number) => {
    const w = clampWidth(next);
    setWidth(w);
    try {
      window.localStorage.setItem(STORAGE_KEY, String(w));
    } catch {
      // Storage full or blocked: the width still applies for this visit.
    }
  }, []);
  return [width, save];
}

/**
 * The palette's right edge: drag it to resize, as the chat sidebar's edge; with the keyboard, focus it and use the
 * arrow keys (Home and End for the narrowest and widest).
 */
export function PaletteResizeHandle({
  width,
  onResize,
  onDraggingChange,
}: {
  width: number;
  onResize: (width: number) => void;
  /** Lets the palette drop its open/close transition while the edge follows the pointer. */
  onDraggingChange: (dragging: boolean) => void;
}) {
  const { t } = useTranslation();
  const ref = useRef<HTMLDivElement>(null);

  const onPointerDown = (e: React.PointerEvent) => {
    e.preventDefault();
    // The palette's left edge: the width is the pointer's distance from it.
    const left = ref.current?.parentElement?.getBoundingClientRect().left ?? 0;
    onDraggingChange(true);
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';
    const onMove = (ev: PointerEvent) => onResize(ev.clientX - left);
    const onUp = () => {
      onDraggingChange(false);
      document.body.style.cursor = '';
      document.body.style.userSelect = '';
      document.removeEventListener('pointermove', onMove);
      document.removeEventListener('pointerup', onUp);
      document.removeEventListener('pointercancel', onUp);
    };
    document.addEventListener('pointermove', onMove);
    document.addEventListener('pointerup', onUp);
    document.addEventListener('pointercancel', onUp);
  };

  const onKeyDown = (e: React.KeyboardEvent) => {
    const next =
      e.key === 'ArrowLeft'
        ? width - KEY_STEP
        : e.key === 'ArrowRight'
          ? width + KEY_STEP
          : e.key === 'Home'
            ? PALETTE_MIN_WIDTH
            : e.key === 'End'
              ? PALETTE_MAX_WIDTH
              : null;
    if (next === null) return;
    e.preventDefault();
    onResize(next);
  };

  return (
    <div
      ref={ref}
      role="separator"
      aria-orientation="vertical"
      aria-label={t('chat.answerPanel.resize')}
      aria-valuenow={width}
      aria-valuemin={PALETTE_MIN_WIDTH}
      aria-valuemax={PALETTE_MAX_WIDTH}
      tabIndex={0}
      className="agent-builder-palette-resize"
      onPointerDown={onPointerDown}
      onKeyDown={onKeyDown}
      onDoubleClick={() => onResize(PALETTE_DEFAULT_WIDTH)}
    />
  );
}
