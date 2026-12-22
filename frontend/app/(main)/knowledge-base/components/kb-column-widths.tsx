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
/** File name's widest setting; it also grows into any room the other columns leave. */
const NAME_MAX_WIDTH = 960;
// v2 keeps only the widths a user set. The old key held every column, old defaults included, so it is not read.
const STORAGE_KEY = 'pipeshub.kb.columnWidths.v2';

/** Width of any column by id as a CSS value, with the default used outside a provider. */
export const kbColVar = (id: string, px: number) => `var(--kb-col-${id}, ${px}px)`;

/** Width of a column as a CSS value; falls back to the default outside a provider. */
export const kbCol = (column: KbColumn) => kbColVar(column, DEFAULT_WIDTHS[column]);

/** A column's floor is its own width: it keeps what was set; the table drops columns before squeezing one. */
export const kbColMin = (column: KbColumn) => kbCol(column);

/** File name keeps this much room; past that the table drops columns rather than squeeze one. */
export const KB_NAME_MIN_PX = 160;
export const KB_NAME_MIN = `min(${KB_NAME_MIN_PX}px, 15%)`;
/**
 * File name fills whatever room the other columns leave, until any column is sized by hand: from then on it keeps
 * its own width and the room left over goes to an empty filler after the last column (KB_FILL_FLEX), so every
 * column edge follows the pointer instead of the table pivoting around File name. A narrower window still
 * shrinks it, down to its minimum.
 */
export const KB_NAME_FLEX = `var(--kb-name-grow, 1) 1 ${kbColVar('name', 0)}`;
export const KB_FILL_FLEX = 'var(--kb-fill-grow, 0) 0 0px';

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
  const clamp = (column: string, n: number) =>
    column === 'name'
      ? Math.min(NAME_MAX_WIDTH, Math.max(KB_NAME_MIN_PX, Math.round(n)))
      : Math.min(MAX_WIDTH, Math.max(mins[column] ?? 0, Math.round(n)));
  const widths: Record<string, number> = Object.fromEntries(
    Object.keys(defaults).map((c) => [c, clamp(c, saved[c] ?? defaults[c])])
  );
  if (saved.name !== undefined) widths.name = clamp('name', saved.name);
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
   * Drag the right edge of `column`: it follows the pointer 1:1, from the width it has on screen,
   * between its minimum and maximum. The table never runs past its frame: a column grows into the
   * blank room after the last column first, then narrows the columns to its right down to their
   * minimums, then stops. Narrowing a column gives its room to that blank space.
   */
  const startResize = useCallback(
    (e: React.PointerEvent, column: string) => {
      if (e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();
      const handle = e.currentTarget as HTMLElement;
      const startX = e.clientX;
      const { widths: start, saved: startSaved, clamp: fit } = current.current;
      // What is on screen: the header cell just before a handle's wrapper
      const onScreen = (h: Element | null | undefined) =>
        h?.parentElement?.previousElementSibling?.getBoundingClientRect().width ?? 0;
      const from = onScreen(handle) || start[column] || KB_NAME_MIN_PX;
      const row = handle.closest('[role="row"]');
      const handles = Array.from(row?.querySelectorAll<HTMLElement>('.kb-col-resize') ?? []);
      // Sizing any column fixes File name at the width it has now, also when a narrow window squeezed it below
      // its saved width (it would spring back into any room the drag frees, dragging this column's left edge along)
      const base = { ...startSaved };
      const nameHandle = handles.find((h) => h.dataset.column === 'name');
      if (column !== 'name' && nameHandle) base.name = fit('name', onScreen(nameHandle));
      const spare = row?.querySelector('[data-kb-fill]')?.getBoundingClientRect().width ?? 0;
      // The columns to the right, as on screen, and how far each can narrow
      const right = handles.slice(handles.indexOf(handle) + 1).map((h) => {
        const id = h.dataset.column ?? '';
        const w = onScreen(h);
        return { id, w, give: Math.max(0, w - (id === 'name' ? KB_NAME_MIN_PX : current.current.mins[id] ?? w)) };
      });
      // The last widths of this drag; state catches up once per frame
      let latest = startSaved;
      let frame = 0;
      const onMove = (ev: PointerEvent) => {
        const want = fit(column, from + ev.clientX - startX);
        let short = Math.max(0, want - from - spare);
        const next = { ...base };
        for (const r of right) {
          const take = Math.min(short, r.give);
          if (take > 0) next[r.id] = Math.round(r.w - take);
          short -= take;
        }
        next[column] = Math.round(want - short);
        latest = next;
        if (!frame) {
          frame = requestAnimationFrame(() => {
            frame = 0;
            setSaved(latest);
          });
        }
      };
      const onUp = () => {
        window.removeEventListener('pointermove', onMove);
        window.removeEventListener('pointerup', onUp);
        window.removeEventListener('pointercancel', onUp);
        if (frame) cancelAnimationFrame(frame);
        delete handle.dataset.active;
        document.body.style.removeProperty('cursor');
        document.body.style.removeProperty('user-select');
        setSaved(latest);
        if (latest !== startSaved) save(latest);
      };
      handle.dataset.active = '';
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

  const nameSet = widths.name !== undefined;
  const style = {
    ...Object.fromEntries(Object.keys(widths).map((c) => [`--kb-col-${c}`, `${widths[c]}px`])),
    '--kb-name-grow': nameSet ? 0 : 1,
    '--kb-fill-grow': nameSet ? 1 : 0,
  } as React.CSSProperties;

  return { style, startResize, reset, widths };
}

/**
 * Zero-width drag target on a header boundary, so it never shifts the columns.
 * Double-click puts the column back to its default width.
 */
export function ColumnResizeHandle({
  column,
  label,
  onPointerDown,
  onReset,
}: {
  /** The id of the column to the handle's left; a drag reads it to narrow the columns after the dragged one. */
  column?: string;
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
        data-column={column}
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
