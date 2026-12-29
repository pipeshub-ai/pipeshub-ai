'use client';

import React, { useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react';
import ReactDOM from 'react-dom';
import { Theme } from '@radix-ui/themes';
import {
  isPinned,
  useToastStore,
  selectToasts,
  type Toast as ToastType,
  type ToastCloseReason,
  type ToastHoldSource,
  type ToastPlacement,
} from '@/lib/store/toast-store';
import { useThemeAppearance } from '@/app/components/theme-provider';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { Toast, TOAST_WIDTH } from './toast';
import {
  TOAST_CLEAR_EDGE,
  TOAST_EDGE,
  TOAST_RIGHT,
  toastBottom,
  useToastCornerStack,
  type CornerStack,
} from './toast-corner';

/** Where the pointer last was on the page: null before it has moved there, and once it has left. */
type PointerAt = React.MutableRefObject<{ x: number; y: number } | null>;

/** A press on one of these does its own job; a press anywhere else on a card closes it. */
const TOAST_CONTROLS = 'button, a, input, textarea, select, [role="button"], [role="link"]';

const ERROR_KINDS = ['alert', 'action', 'standing'] as const;
const REGION_KINDS = ['status', 'pinned', ...ERROR_KINDS] as const;
type RegionKind = (typeof REGION_KINDS)[number];
const NO_HEIGHTS: Record<RegionKind, number> = { status: 0, pinned: 0, alert: 0, action: 0, standing: 0 };
const NO_STACK: CornerStack = { px: 0, gaps: 0 };

/** In px: --space-3 between cards, --space-9 plus --space-6 of screen no card takes, and how much further in a `clear` one starts. */
const GAP_PX = 12;
const SCREEN_EDGES_PX = 96;
const CLEAR_PX = 128;
/** A line of text and the card's padding: on a screen too short for even this, the furthest card may pass its edge. */
const LEAST_CARD_PX = 48;

/**
 * The height above which a card scrolls, so that all of them fit in `room`; undefined when they do. The short ones keep
 * their height and the long ones share the rest, so every card can be read while its clock runs.
 */
function sharedCap(naturals: number[], room: number): number | undefined {
  if (naturals.reduce((sum, h) => sum + h, 0) <= room) return undefined;
  let left = room;
  const long = [...naturals].sort((a, b) => a - b);
  while (long.length > 1 && long[0] <= left / long.length) left -= long.shift()!;
  return Math.max(LEAST_CARD_PX, Math.floor(left / long.length));
}

const onResize = (listener: () => void) => {
  window.addEventListener('resize', listener);
  return () => window.removeEventListener('resize', listener);
};
const useScreenHeight = () => useSyncExternalStore(onResize, () => window.innerHeight, () => 0);

/** A clear card's bottom edge: past the page's buttons, and above the cards under it. */
const clearBottom = (stacked: CornerStack) =>
  stacked.from ? toastBottom(stacked) : `max(${TOAST_CLEAR_EDGE}, ${toastBottom(stacked)})`;

/**
 * The region each card is drawn in. A card keeps its region for as long as it shows, so it is never read twice. An
 * error takes the region that suits it, or another error region that is free. `drawn` is newest first.
 */
function placeCards(drawn: ToastType[], places: Map<string, RegionKind>): Map<string, RegionKind> {
  const next = new Map<string, RegionKind>();
  const taken = new Set<RegionKind>();
  const take = (id: string, kind: RegionKind) => {
    next.set(id, kind);
    taken.add(kind);
  };
  for (const toast of drawn) {
    const was = places.get(toast.id);
    if (toast.variant === 'error' && was && ERROR_KINDS.some((k) => k === was)) take(toast.id, was);
  }
  for (const toast of [...drawn].reverse()) {
    if (next.has(toast.id)) continue;
    if (toast.variant !== 'error') {
      // One that stays until used has a card of its own, so that a later notice can show beside it.
      take(toast.id, isPinned(toast) ? 'pinned' : 'status');
      continue;
    }
    const suits: RegionKind = !toast.action ? 'alert' : toast.duration ? 'action' : 'standing';
    const free = taken.has(suits) ? ERROR_KINDS.find((k) => !taken.has(k)) : suits;
    if (free) take(toast.id, free);
  }
  return next;
}

interface ToastRegionProps {
  /**
   * `status` is polite; `alert` interrupts, for errors. Each has one card. Errors are never replaced, so there are two
   * more regions for them (`action` and `standing`): a later error is then new content in a free one, and a screen
   * reader hears each once. `pinned` holds a notice with a button and no clock. Those three carry no role: there is one
   * `alert` on the page.
   */
  kind: RegionKind;
  toast: ToastType | null;
  placement: Exclude<ToastPlacement, 'clear'>;
  /** The cards under this one: those other hosts put in the corner, and ours that were there first. */
  stacked: CornerStack;
  /** The most the card may take, in px, when the cards together do not fit the screen. */
  maxHeight: number | undefined;
  /** The card's height as drawn, and what it would be with nothing scrolled out of sight. */
  onHeight: (kind: RegionKind, height: number, natural: number) => void;
  pointerAt: PointerAt;
  onHoverChange: (source: ToastHoldSource, id: string | null) => void;
  onDismiss: (id: string, reason?: ToastCloseReason) => void;
}

/**
 * A live region, mounted for as long as the app is, so a screen reader is
 * already listening when a toast arrives. It is the toast's own size and lets
 * clicks through wherever there is no toast. It stays in its place whatever
 * the page shows: open panels and the chat composer do not move it. A `clear`
 * toast's place is further in, past where pages and panels keep their buttons.
 *
 * Pointing at a card or focusing it pauses that card's clock, so Undo and View can be
 * reached. A card that comes up under the resting pointer, as over the button
 * the hand goes to next, does not pause while the pointer stays on it, or it
 * would never leave that button: it pauses once the pointer has left it and
 * come back. A press on a card's text closes it, as its close button does.
 */
function ToastRegion({ kind, toast, placement, stacked, maxHeight, onHeight, pointerAt, onHoverChange, onDismiss }: ToastRegionProps) {
  const isTop = placement === 'top';
  const isClear = toast?.placement === 'clear';
  const topEdge = isClear
    ? `calc(${TOAST_CLEAR_EDGE} + env(safe-area-inset-top, 0px))`
    : `max(${TOAST_EDGE}, env(safe-area-inset-top, 0px))`;
  const top = stacked.gaps > 0 ? `calc(${topEdge} + ${stacked.px}px + ${stacked.gaps} * var(--space-3))` : topEdge;
  const bottom = isClear ? clearBottom(stacked) : toastBottom(stacked);
  const regionRef = useRef<HTMLDivElement>(null);
  const cameUpUnderPointer = useRef(false);
  const toastId = toast?.id;
  useLayoutEffect(() => {
    const region = regionRef.current;
    if (!region) return undefined;
    const body = region.querySelector<HTMLElement>('[data-ph-toast-body]');
    const measure = () => {
      const hidden = body ? Math.max(0, body.scrollHeight - body.clientHeight) : 0;
      onHeight(kind, region.offsetHeight, region.offsetHeight + hidden);
    };
    measure();
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure);
    observer?.observe(region);
    // Held to a height, the card keeps it when its text changes; what is in it does not.
    for (const part of body?.children ?? []) observer?.observe(part);
    return () => observer?.disconnect();
  }, [kind, toastId, onHeight]);
  useLayoutEffect(() => {
    const at = pointerAt.current;
    const box = toastId ? regionRef.current?.getBoundingClientRect() : undefined;
    cameUpUnderPointer.current =
      !!at && !!box && at.x >= box.left && at.x <= box.right && at.y >= box.top && at.y <= box.bottom;
  }, [toastId, pointerAt]);
  return (
    <div
      ref={regionRef}
      role={kind === 'status' || kind === 'alert' ? kind : undefined}
      aria-live={kind === 'status' || kind === 'pinned' ? 'polite' : 'assertive'}
      aria-atomic="true"
      data-ph-toast-region=""
      data-ph-toast-placement={toast ? placement : undefined}
      onMouseEnter={() => {
        if (!cameUpUnderPointer.current) onHoverChange('pointer', toastId ?? null);
      }}
      onMouseLeave={() => {
        cameUpUnderPointer.current = false;
        onHoverChange('pointer', null);
      }}
      onFocus={() => onHoverChange('focus', toastId ?? null)}
      onBlur={(e) => {
        if (!e.currentTarget.contains(e.relatedTarget as Node | null)) onHoverChange('focus', null);
      }}
      onClick={(e) => {
        if (!toast?.showCloseButton || (e.target as Element).closest(TOAST_CONTROLS)) return;
        // A press that ends a text selection is someone copying the text.
        if (window.getSelection()?.toString()) return;
        onDismiss(toast.id);
      }}
      style={{
        position: 'fixed',
        ...(isTop ? { top } : { bottom }),
        right: TOAST_RIGHT,
        width: TOAST_WIDTH,
        maxWidth: `calc(100vw - 2 * ${TOAST_EDGE})`,
        zIndex: 'var(--z-toast)',
        pointerEvents: 'none',
        display: 'flex',
        justifyContent: 'flex-end',
      }}
    >
      {toast ? (
        <Toast
          key={toast.id}
          toast={toast}
          onDismiss={onDismiss}
          maxHeight={maxHeight}
          style={{
            // A card that is leaving takes no clicks: its action would run after the toast ended.
            pointerEvents: toast.isExiting ? 'none' : 'auto',
            animation: toast.isExiting ? 'none' : 'toastSlideIn var(--motion-surface) var(--motion-ease)',
          }}
        />
      ) : null}
    </div>
  );
}

/** Follows the pointer over the page, so a card can tell whether it came up under it. */
function usePointerAt(): PointerAt {
  const at = useRef<{ x: number; y: number } | null>(null);
  useEffect(() => {
    const follow = (e: PointerEvent) => {
      at.current = { x: e.clientX, y: e.clientY };
    };
    // Off the page, or a finger lifted, the pointer is nowhere a card could come up under.
    const leave = (e: PointerEvent) => {
      if (!e.relatedTarget) at.current = null;
    };
    const options = { capture: true, passive: true } as const;
    window.addEventListener('pointermove', follow, options);
    window.addEventListener('pointerdown', follow, options);
    window.addEventListener('pointerout', leave, options);
    return () => {
      window.removeEventListener('pointermove', follow, options);
      window.removeEventListener('pointerdown', follow, options);
      window.removeEventListener('pointerout', leave, options);
    };
  }, []);
  return at;
}

export function ToastContainer() {
  const toasts = useToastStore(selectToasts);
  const { hold, removeToast } = useToastStore();
  const [places, setPlaces] = useState<Map<string, RegionKind>>(() => new Map());
  const { appearance } = useThemeAppearance();
  const isMobile = useIsMobile();
  const pointerAt = usePointerAt();

  const stacked = useToastCornerStack();
  const [mounted, setMounted] = useState(false);
  useEffect(() => {
    setMounted(true);
  }, []);

  const [heights, setHeights] = useState(NO_HEIGHTS);
  const [naturals, setNaturals] = useState(NO_HEIGHTS);
  const onHeight = useCallback((kind: RegionKind, height: number, natural: number) => {
    setHeights((was) => (was[kind] === height ? was : { ...was, [kind]: height }));
    setNaturals((was) => (was[kind] === natural ? was : { ...was, [kind]: natural }));
  }, []);
  const screenHeight = useScreenHeight();

  if (!mounted) return null;

  // Toasts waiting for their turn are not drawn. A card on its way out is drawn only while no other card shows.
  const live = toasts.filter((t) => !t.isWaiting && !t.isExiting);
  const drawn = live.length ? live : toasts.filter((t) => !t.isWaiting).slice(0, 1);
  // Worked out from what is drawn and where each card was, so a card never changes region.
  const placed = placeCards(drawn, places);
  if (placed.size !== places.size || [...placed].some(([id, kind]) => places.get(id) !== kind)) setPlaces(placed);
  const cards = REGION_KINDS.map((kind) => {
    const toast = drawn.find((t) => placed.get(t.id) === kind) ?? null;
    // Bottom right; the top edge for a caller that asks, and on a phone, where side panels fill the screen with their
    // actions in the footer.
    const placement: ToastRegionProps['placement'] = isMobile || toast?.placement === 'top' ? 'top' : 'bottom';
    return { kind, toast, placement };
  });
  // Cards that show together stack from their edge, the oldest nearest it, so none moves when another arrives. A
  // `clear` card goes furthest in. The store keeps the newest first.
  const rank = (t: ToastType) => (t.placement === 'clear' ? -toasts.length : 0) + toasts.indexOf(t);
  const stackUnder = ({ toast, placement }: (typeof cards)[number]): CornerStack => {
    const external = placement === 'bottom' ? stacked : NO_STACK;
    if (!toast) return external;
    return cards
      .flatMap((c) => (c.toast && c.placement === placement && rank(c.toast) > rank(toast) ? [{ kind: c.kind, toast: c.toast }] : []))
      .sort((a, b) => rank(b.toast) - rank(a.toast))
      .reduce<CornerStack>((below, under) => {
        // What sits on a `clear` card starts where that card does.
        const from = under.toast.placement === 'clear' && placement === 'bottom' ? (below.from ?? clearBottom(below)) : undefined;
        return from && !below.from
          ? { px: heights[under.kind], gaps: 1, from }
          : { ...below, px: below.px + heights[under.kind], gaps: below.gaps + 1 };
      }, external);
  };
  const filled = cards.filter((c) => c.toast);
  const cap = sharedCap(
    filled.map((c) => naturals[c.kind]),
    screenHeight -
      SCREEN_EDGES_PX -
      stacked.px -
      GAP_PX * (stacked.gaps + filled.length - 1) -
      (filled.some((c) => c.toast?.placement === 'clear') ? CLEAR_PX : 0),
  );
  const shared = {
    onHeight,
    pointerAt,
    onHoverChange: hold,
    // The close button and a press on the card say `close`; the action button says `action`.
    onDismiss: (id: string, reason: ToastCloseReason = 'close') => removeToast(id, reason),
  };

  // The portal sits outside the app's Theme, so it brings one: the same appearance; accent and gray come from the defaults.
  return ReactDOM.createPortal(
    <Theme appearance={appearance} hasBackground={false}>
      {cards.map((card) => (
        <ToastRegion
          key={card.kind}
          {...card}
          stacked={stackUnder(card)}
          maxHeight={cap !== undefined && naturals[card.kind] > cap ? cap : undefined}
          {...shared}
        />
      ))}
    </Theme>,
    document.body
  );
}
