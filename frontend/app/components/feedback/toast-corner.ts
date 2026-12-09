'use client';

import { useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react';

import { TOAST_WIDTH } from './toast';

/** Every toast sits this far from the screen's bottom and right edges (or the device's safe area, if larger). */
export const TOAST_EDGE = 'var(--space-4)';

/** What sits under a toast in the corner: the cards' measured heights, and a --space-3 gap above each. */
export interface CornerStack {
  px: number;
  gaps: number;
}

const EMPTY: CornerStack = { px: 0, gaps: 0 };

/**
 * Set while a chat composer shows at the foot of the page under the toast corner: how far its top is above the screen's
 * bottom edge.
 */
const CLEARANCE = '--ph-toast-clearance';

/** The bottom edge of a toast with `below` under it in the corner. */
export function toastBottom(below: CornerStack = EMPTY): string {
  const edge = `max(${TOAST_EDGE}, env(safe-area-inset-bottom, 0px), calc(var(${CLEARANCE}, 0px) + var(--space-3)))`;
  return below.gaps > 0 ? `calc(${edge} + ${below.px}px + ${below.gaps} * var(--space-3))` : edge;
}

/** The right edge every toast shares. */
export const TOAST_RIGHT = `max(${TOAST_EDGE}, env(safe-area-inset-right, 0px))`;

/*
 * Toast cards drawn outside the app's toast store share its bottom-right corner. While one shows it is registered here
 * with its height; they stack upward from the corner in the order they arrived, and the app's own toast sits above
 * them all, so no toast covers another.
 */
type Entries = ReadonlyArray<readonly [symbol, number]>;
const cards = new Map<symbol, number>();
const listeners = new Set<() => void>();
let entries: Entries = [];

function emit(): void {
  entries = [...cards];
  listeners.forEach((listener) => listener());
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

const snapshot = () => entries;

/** The cards before `id` in the corner, or every card when `id` is not given. */
function stackBefore(list: Entries, id?: symbol): CornerStack {
  let px = 0;
  let gaps = 0;
  for (const [key, height] of list) {
    if (key === id) break;
    px += height;
    gaps += 1;
  }
  return gaps ? { px, gaps } : EMPTY;
}

/** What the app's toast sits above: every card registered in the corner. */
export function useToastCornerStack(): CornerStack {
  return stackBefore(useSyncExternalStore(subscribe, snapshot, snapshot));
}

/**
 * Puts `card` in the corner's stack while it is set (pass null once it hides) and returns what it sits above: the
 * cards that came before it. A card on its way out keeps the place it had.
 */
export function useToastCornerCard(card: HTMLElement | null): CornerStack {
  const [id] = useState(() => Symbol('toast-corner-card'));
  const list = useSyncExternalStore(subscribe, snapshot, snapshot);
  const last = useRef(EMPTY);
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
  if (list.some(([key]) => key === id)) last.current = stackBefore(list, id);
  return last.current;
}

/**
 * Where a bottom toast's left edge falls: a box as wide as a toast, laid out in the corner the toasts share. Corner
 * cards are no wider than the app's toast. It is laid out inside the theme `from` is in, as the toasts are: the
 * spacing their sizes use is defined there, not on the page's body.
 */
function toastCornerLeft(from: Element): number {
  const probe = document.createElement('div');
  probe.setAttribute('aria-hidden', 'true');
  probe.dataset.phToastProbe = '';
  Object.assign(probe.style, {
    position: 'fixed',
    visibility: 'hidden',
    pointerEvents: 'none',
    bottom: '0',
    right: TOAST_RIGHT,
    width: TOAST_WIDTH,
    maxWidth: `calc(100vw - 2 * ${TOAST_EDGE})`,
  });
  (from.closest('.radix-themes') ?? document.body).appendChild(probe);
  const left = probe.getBoundingClientRect().left;
  probe.remove();
  return left;
}

/**
 * While `composer` shows at the foot of the page and reaches under the toast corner, bottom toasts and corner cards
 * sit above it, so none covers its Send button or model picker. A composer that ends left of the corner (a wide
 * window) leaves them in the corner, as do pages without a composer.
 */
export function useToastClearance(composer: HTMLElement | null): void {
  useLayoutEffect(() => {
    if (!composer) return undefined;
    const root = document.documentElement.style;
    const measure = () => {
      const box = composer.getBoundingClientRect();
      // The column's side gutter is empty: only what is in it can be covered.
      const right = box.right - (parseFloat(getComputedStyle(composer).paddingRight) || 0);
      // Not laid out (hidden), or wholly left of the toasts: nothing to keep clear of.
      if (box.height === 0 || right <= toastCornerLeft(composer)) root.removeProperty(CLEARANCE);
      else root.setProperty(CLEARANCE, `${Math.max(0, Math.round(window.innerHeight - box.top))}px`);
    };
    measure();
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure);
    observer?.observe(composer);
    // A centred composer moves without resizing when a panel beside the chat opens or closes; its pane resizes.
    if (composer.parentElement) observer?.observe(composer.parentElement);
    window.addEventListener('resize', measure);
    return () => {
      observer?.disconnect();
      window.removeEventListener('resize', measure);
      root.removeProperty(CLEARANCE);
    };
  }, [composer]);
}
