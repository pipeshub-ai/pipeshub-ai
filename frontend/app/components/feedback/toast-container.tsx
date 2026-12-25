'use client';

import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import ReactDOM from 'react-dom';
import { Theme } from '@radix-ui/themes';
import {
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
      // A button with no clock stays until used, so a later notice needs a card of its own beside it.
      take(toast.id, toast.action && !toast.duration && toast.variant !== 'loading' ? 'pinned' : 'status');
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
  onHeight: (kind: RegionKind, height: number) => void;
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
function ToastRegion({ kind, toast, placement, stacked, onHeight, pointerAt, onHoverChange, onDismiss }: ToastRegionProps) {
  const isTop = placement === 'top';
  const isClear = toast?.placement === 'clear';
  const topEdge = isClear
    ? `calc(${TOAST_CLEAR_EDGE} + env(safe-area-inset-top, 0px))`
    : `max(${TOAST_EDGE}, env(safe-area-inset-top, 0px))`;
  const top = stacked.gaps > 0 ? `calc(${topEdge} + ${stacked.px}px + ${stacked.gaps} * var(--space-3))` : topEdge;
  const bottom = isClear ? `max(${TOAST_CLEAR_EDGE}, ${toastBottom(stacked)})` : toastBottom(stacked);
  const regionRef = useRef<HTMLDivElement>(null);
  const cameUpUnderPointer = useRef(false);
  const toastId = toast?.id;
  useLayoutEffect(() => {
    const region = regionRef.current;
    if (!region) return undefined;
    const measure = () => onHeight(kind, region.offsetHeight);
    measure();
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure);
    observer?.observe(region);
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
        zIndex: 9999,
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
  const onHeight = useCallback((kind: RegionKind, height: number) => {
    setHeights((was) => (was[kind] === height ? was : { ...was, [kind]: height }));
  }, []);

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
    return cards.reduce(
      (below, other) =>
        other.toast && other.placement === placement && rank(other.toast) > rank(toast)
          ? { px: below.px + heights[other.kind], gaps: below.gaps + 1 }
          : below,
      external,
    );
  };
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
        <ToastRegion key={card.kind} {...card} stacked={stackUnder(card)} {...shared} />
      ))}
    </Theme>,
    document.body
  );
}
