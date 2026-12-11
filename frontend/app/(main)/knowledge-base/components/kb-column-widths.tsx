'use client';

import React, { useCallback, useLayoutEffect, useRef, useState } from 'react';
import { Box } from '@radix-ui/themes';

/** The fixed-width columns of the records table; File name takes the rest. */
export type KbColumn = 'status' | 'source' | 'author' | 'size' | 'created' | 'updated';

/** A column an extension adds after Updated: its id (used in `kbColVar`), default and minimum widths in px. */
export interface KbExtraColumnWidth {
  id: string;
  width: number;
  minWidth: number;
}

// Just wide enough for each column's header and values, so File name gets the rest.
const DEFAULT_WIDTHS: Record<KbColumn, number> = {
  status: 56,
  source: 64,
  author: 136,
  size: 84,
  created: 112,
  updated: 116,
};
// Narrowest each column can be without its header or a value ("29 Oct 2026") wrapping or losing letters;
// Size and Updated hold their longest sortable header ("Tamaño", "Aktualizováno") with the sort icon.
const MIN_WIDTHS: Record<KbColumn, number> = {
  status: 56,
  source: 56,
  author: 80,
  size: 82,
  created: 104,
  updated: 114,
};
const MAX_WIDTH = 480;
// v2 keeps only the widths a user set. The old key held every column, old defaults included, so it is not read.
const STORAGE_KEY = 'pipeshub.kb.columnWidths.v2';

/** Width of any column by id as a CSS value, with the default used outside a provider. */
export const kbColVar = (id: string, px: number) => `var(--kb-col-${id}, ${px}px)`;

/** Width of a column as a CSS value; falls back to the default outside a provider. */
export const kbCol = (column: KbColumn) => kbColVar(column, DEFAULT_WIDTHS[column]);

/** Narrowest a column may shrink to when the table is narrower than the saved widths. */
export const kbColMin = (column: KbColumn) => `${MIN_WIDTHS[column]}px`;

/** Sum of the given columns' minimum widths, in px. */
export const kbColsMin = (columns: KbColumn[]) => columns.reduce((n, c) => n + MIN_WIDTHS[c], 0);

/** File name keeps this much room; the other columns shrink to their minimums first. */
export const KB_NAME_MIN_PX = 160;
export const KB_NAME_MIN = `min(${KB_NAME_MIN_PX}px, 15%)`;

/** The widths the user set, by column id; unknown or bad values are dropped. */
function readStored(): Record<string, number> {
  if (typeof window === 'undefined') return {};
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    const parsed = raw ? (JSON.parse(raw) as Record<string, unknown>) : {};
    return Object.fromEntries(
      Object.entries(parsed).filter((e): e is [string, number] => typeof e[1] === 'number' && Number.isFinite(e[1]))
    );
  } catch {
    return {};
  }
}

/**
 * Column widths for the records table (All records and Collections), saved per browser.
 * Spread `style` on an element wrapping the header and the rows; cells read `kbCol(...)`
 * (or `kbColVar(id, px)` for an extension's columns, passed in as `extras`).
 */
export function useKbColumnWidths(extras: KbExtraColumnWidth[] = []) {
  const [saved, setSaved] = useState<Record<string, number>>({});

  // Read before paint (no jump from the defaults) but after hydration, so server and client agree
  useLayoutEffect(() => setSaved(readStored()), []);

  const defaults: Record<string, number> = { ...DEFAULT_WIDTHS };
  const mins: Record<string, number> = { ...MIN_WIDTHS };
  extras.forEach((c) => {
    defaults[c.id] = c.width;
    mins[c.id] = c.minWidth;
  });
  const clamp = (column: string, n: number) => Math.min(MAX_WIDTH, Math.max(mins[column] ?? 0, Math.round(n)));
  const widths: Record<string, number> = Object.fromEntries(
    Object.keys(defaults).map((c) => [c, clamp(c, saved[c] ?? defaults[c])])
  );
  // The callbacks below are stable; they read this render's values through the ref
  const current = useRef({ widths, saved, mins, clamp });
  current.current = { widths, saved, mins, clamp };

  const save = (next: Record<string, number>) => {
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
    } catch {
      // Storage full or blocked: widths still apply for this visit
    }
  };

  /**
   * Drag the boundary between `left` and `right`: the column on the left takes the new width and
   * File name gives or takes the difference. 'name' on the left (the boundary after File name)
   * resizes `right` instead; `right` null means the last fixed column, before the actions.
   */
  const startResize = useCallback(
    (e: React.PointerEvent, left: string, right: string | null) => {
      if (e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();
      const startX = e.clientX;
      const { widths: start, saved: startSaved, clamp: fit } = current.current;
      // The last widths of this drag; state only catches up on the next render
      let latest = startSaved;
      const onMove = (ev: PointerEvent) => {
        const dx = ev.clientX - startX;
        const next = { ...startSaved };
        if (left === 'name') {
          if (right) next[right] = fit(right, start[right] - dx);
        } else {
          next[left] = fit(left, start[left] + dx);
        }
        latest = next;
        setSaved(next);
      };
      const onUp = () => {
        window.removeEventListener('pointermove', onMove);
        window.removeEventListener('pointerup', onUp);
        window.removeEventListener('pointercancel', onUp);
        document.body.style.removeProperty('cursor');
        document.body.style.removeProperty('user-select');
        if (latest !== startSaved) save(latest);
      };
      document.body.style.cursor = 'col-resize';
      document.body.style.userSelect = 'none';
      window.addEventListener('pointermove', onMove);
      window.addEventListener('pointerup', onUp);
      // A cancelled pointer (touch / pen gesture, OS interrupt) ends the drag too
      window.addEventListener('pointercancel', onUp);
    },
    []
  );

  /** Puts the given columns back to their default widths. */
  const reset = useCallback((columns: string[]) => {
    const next = { ...current.current.saved };
    columns.forEach((c) => delete next[c]);
    setSaved(next);
    save(next);
  }, []);

  const style = Object.fromEntries(
    Object.keys(widths).map((c) => [`--kb-col-${c}`, `${widths[c]}px`])
  ) as React.CSSProperties;

  return { style, startResize, reset };
}

/**
 * Zero-width drag target on a header boundary, so it never shifts the columns.
 * Double-click puts the columns either side back to their default widths.
 */
export function ColumnResizeHandle({
  label,
  onPointerDown,
  onReset,
}: {
  label: string;
  onPointerDown: (e: React.PointerEvent) => void;
  onReset: () => void;
}) {
  return (
    // Pointer-only (no focus, no keys), so assistive tech is not offered a control it cannot use;
    // inside a table row it would also sit where only cells belong.
    <Box aria-hidden style={{ position: 'relative', width: 0, alignSelf: 'stretch', flexShrink: 0 }}>
      <Box
        role="separator"
        aria-orientation="vertical"
        aria-label={label}
        className="kb-col-resize"
        onPointerDown={onPointerDown}
        onDoubleClick={onReset}
        onClick={(e) => e.stopPropagation()}
        style={{
          position: 'absolute',
          top: 0,
          bottom: 0,
          left: -4,
          width: 8,
          zIndex: 1,
          cursor: 'col-resize',
          touchAction: 'none',
        }}
      />
    </Box>
  );
}
