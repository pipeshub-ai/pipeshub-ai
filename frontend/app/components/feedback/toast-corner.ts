'use client';

import { useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react';

/** Every toast sits this far from the screen's bottom and right edges (or the device's safe area, if larger). */
export const TOAST_EDGE = 'var(--space-4)';

/** What sits under a toast in the corner: the composer's and the cards' measured heights, and a --space-3 gap above each. */
export interface CornerStack {
  px: number;
  gaps: number;
}

const EMPTY: CornerStack = { px: 0, gaps: 0 };

/** The bottom edge of a toast with `below` under it in the corner. */
export function toastBottom(below: CornerStack = EMPTY): string {
  const edge = `max(${TOAST_EDGE}, env(safe-area-inset-bottom, 0px))`;
  return below.gaps > 0 ? `calc(${edge} + ${below.px}px + ${below.gaps} * var(--space-3))` : edge;
}

/** The right edge every toast shares. */
export const TOAST_RIGHT = `max(${TOAST_EDGE}, env(safe-area-inset-right, 0px))`;

/*
 * Toast cards drawn outside the app's toast store share its bottom-right corner. While one shows it is registered here
 * with its height; they stack upward from the corner in the order they arrived, and the app's own toast sits above
 * them all, so no toast covers another. Under them all is the chat composer where it reaches under the corner
 * (`composer`), so no toast covers Send.
 */
interface Corner {
  cards: ReadonlyArray<readonly [symbol, number]>;
  composer: number;
}
const cards = new Map<symbol, number>();
const listeners = new Set<() => void>();
let composer = 0;
let corner: Corner = { cards: [], composer };

function emit(): void {
  corner = { cards: [...cards], composer };
  listeners.forEach((listener) => listener());
}

/** `TOAST_EDGE` and a toast's width, in px. */
const EDGE_PX = 16;
const WIDTH_PX = 360;
/** A composer whose bottom is higher than this, as a new chat's mid-page, leaves the corner free under it. */
const DOCKED_WITHIN_PX = 160;
const COMPOSER_CHECK_MS = 250;

/** How far the chat composer reaches up from `TOAST_EDGE` under the corner; 0 where it does not reach under it. */
function composerReach(): number {
  const { innerWidth, innerHeight } = window;
  let reach = 0;
  document.querySelectorAll('[data-composer-shell]').forEach((shell) => {
    const box = shell.getBoundingClientRect();
    if (box.height === 0 || box.right <= innerWidth - EDGE_PX - WIDTH_PX || innerHeight - box.bottom > DOCKED_WITHIN_PX) return;
    reach = Math.max(reach, Math.round(innerHeight - box.top) - EDGE_PX);
  });
  return reach;
}

function measureComposer(): void {
  const reach = composerReach();
  if (reach === composer) return;
  composer = reach;
  emit();
}

/**
 * Keeps `composer` right while a toast shows: before it paints, then on a timer, as the composer also moves without a
 * resize (a first send docks it, another page has none).
 */
function useComposerUnder(showing: boolean): void {
  useLayoutEffect(() => {
    if (!showing) return undefined;
    measureComposer();
    const timer = window.setInterval(measureComposer, COMPOSER_CHECK_MS);
    return () => window.clearInterval(timer);
  }, [showing]);
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

const snapshot = () => corner;

/** The composer and the cards before `id` in the corner, or every card when `id` is not given. */
function stackBefore(at: Corner, id?: symbol): CornerStack {
  let px = at.composer;
  let gaps = px > 0 ? 1 : 0;
  for (const [key, height] of at.cards) {
    if (key === id) break;
    px += height;
    gaps += 1;
  }
  return gaps ? { px, gaps } : EMPTY;
}

/** What the app's toast sits above while one is `showing`: the composer and every card registered in the corner. */
export function useToastCornerStack(showing: boolean): CornerStack {
  useComposerUnder(showing);
  return stackBefore(useSyncExternalStore(subscribe, snapshot, snapshot));
}

/**
 * Puts `card` in the corner's stack while it is set (pass null once it hides) and returns what it sits above: the
 * composer and the cards that came before it. A card on its way out keeps the place it had.
 */
export function useToastCornerCard(card: HTMLElement | null): CornerStack {
  const [id] = useState(() => Symbol('toast-corner-card'));
  const at = useSyncExternalStore(subscribe, snapshot, snapshot);
  const last = useRef(EMPTY);
  useComposerUnder(card !== null);
  useLayoutEffect(() => {
    if (!card) return undefined;
    const measure = () => {
      const height = card.offsetHeight;
      if (cards.get(id) === height) return;
      cards.set(id, height);
      emit();
    };
    measure();
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure);
    observer?.observe(card);
    return () => {
      observer?.disconnect();
      cards.delete(id);
      emit();
    };
  }, [card, id]);
  if (at.cards.some(([key]) => key === id)) last.current = stackBefore(at, id);
  return last.current;
}
