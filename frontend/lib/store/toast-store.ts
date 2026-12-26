'use client';

import type { ReactNode } from 'react';
import { create } from 'zustand';
import { devtools } from 'zustand/middleware';
import { immer } from 'zustand/middleware/immer';
import { onSessionEnd } from '@/lib/api/session-cache';
import {
  describeFailure,
  errorToastIdOf,
  forgetApiErrorToast,
  isUntoldFailure,
  recentApiErrorToast,
} from '@/lib/api/error-description';
import { isProcessedError } from '@/lib/api/api-error';
import { i18n } from '@/lib/i18n';
// ========================================
// Toast Types
// ========================================

export type ToastVariant = 'loading' | 'success' | 'error' | 'info' | 'warning';
export type ToastPlacement = 'top' | 'bottom' | 'clear';

/**
 * Why a toast ended, as its `onClose` hears it. `timeout`: its clock ran out. `close`: the close button, or a press on the card.
 * `action`: its action button was pressed. `dismissed`: a caller dismissed it by id. `replaced`: a newer toast took its place.
 * `dropped`: it was still waiting for its turn and never showed. `cleared`: every toast was cleared at once.
 */
export type ToastCloseReason = 'timeout' | 'close' | 'action' | 'dismissed' | 'replaced' | 'dropped' | 'cleared';

export interface ToastAction {
  label: string;
  icon?: string;
  onClick?: () => void;
  /** Renders as a link when set (use with `openInNewTab` for external/same-app new tab). */
  href?: string;
  openInNewTab?: boolean;
}

export interface Toast {
  id: string;
  variant: ToastVariant;
  title: string;
  description?: string;
  // Rich content rendered instead of `description` when set. A FUNCTION (not a
  // node) so the immer store never holds/auto-freezes React elements — fresh
  // elements are created at render time, avoiding frozen-element crashes.
  renderDescription?: () => ReactNode;
  icon?: string;                    // Custom icon (e.g., connector icon like 'chat')
  showCloseButton?: boolean;        // Default: every toast but a loading one; a caller may pass false
  action?: ToastAction;             // Optional action button
  duration?: number | null;         // Auto-dismiss duration in ms (null = persist)
  /** Kept for callers; every toast now has the one width. */
  contentLayout?: 'default' | 'expanded';
  /**
   * Screen edge for the toast stack. Default `bottom`; use `top` when the bottom is occupied (e.g. upload tray), and `clear`
   * for a notice the reader did not ask for: far enough from the edge to leave the page's header and footer buttons free.
   */
  placement?: ToastPlacement;
  /**
   * Toasts on one topic follow each other: a new one takes the place of the one before, its Undo included, so Undo takes back
   * what the reader did last. Without a topic a toast waits for an Undo that shows.
   */
  topic?: string;
  createdAt: number;                // Timestamp for ordering
  isExiting?: boolean;              // For exit animation
  /** Raised while an Undo toast showed, or news that made way for the reader's own toast; it comes up, in order, once that one has gone. */
  isWaiting?: boolean;
  /**
   * Called once, with the reason, when the toast ends by any route (see `ToastCloseReason`). Held outside the immer state, like
   * `renderDescription`. It runs after the toast has left the store's list of live toasts, so it may add a toast of its own.
   */
  onClose?: (reason: ToastCloseReason) => void;
}

export interface ToastOptions {
  description?: string;
  renderDescription?: () => ReactNode;
  icon?: string;
  showCloseButton?: boolean;
  action?: ToastAction;
  duration?: number | null;         // Override default duration
  contentLayout?: 'default' | 'expanded';
  placement?: ToastPlacement;
  topic?: string;
  onClose?: (reason: ToastCloseReason) => void;
}

// Immer cannot safely hold render callbacks; keep them outside the draft state.
const renderDescriptionByToastId = new Map<string, () => ReactNode>();
// A toast's `onClose`, until it has been called: taking it out of this map is what makes it run exactly once.
const onCloseByToastId = new Map<string, (reason: ToastCloseReason) => void>();

/** Calls (once) the `onClose` a toast was raised with. A handler that throws must not stop the toast store or the other handlers. */
function fireClose(id: string, reason: ToastCloseReason): void {
  const handler = onCloseByToastId.get(id);
  if (!handler) return;
  onCloseByToastId.delete(id);
  try {
    handler(reason);
  } catch (error) {
    console.error('Toast onClose failed:', error);
  }
}
/** While a replacement is under way, the `onClose` calls it owes: they run once the new toast is in place (see `presentToast`). */
let deferredCloses: [string, ToastCloseReason][] | null = null;
function closeOrDefer(id: string, reason: ToastCloseReason): void {
  if (deferredCloses) deferredCloses.push([id, reason]);
  else fireClose(id, reason);
}

/** The toast whose action is running now: a `dismiss` it makes of its own toast is the action's doing, not a dismissal. */
let actingOn: string | null = null;

/**
 * Runs a toast's action. A handler that closes its own toast (`toast.dismiss(id)`) makes the toast end as `action`, as
 * if the button had closed it; the action still runs before `onClose`.
 */
export function runToastAction(id: string, run: () => void): void {
  const before = actingOn;
  const outer = deferredCloses;
  const owed: [string, ToastCloseReason][] = [];
  actingOn = resolveToastId(id);
  // The closes the action brings about (its own `dismiss`) are told once it has finished, not in the middle of it.
  deferredCloses = owed;
  try {
    run();
  } finally {
    actingOn = before;
    deferredCloses = outer;
    for (const [closedId, reason] of owed) closeOrDefer(closedId, reason);
  }
}

// One auto-dismiss timer per toast, so a variant change replaces the old one instead of racing it.
// A timer pauses while the reader points at or focuses the toast, and resumes with the time it had left.
interface RemovalTimer {
  handle: ReturnType<typeof setTimeout> | null;
  remaining: number;
  startedAt: number;
  remove: (id: string) => void;
}
const removalTimers = new Map<string, RemovalTimer>();
let timersPaused = false;

function startTimer(id: string, entry: RemovalTimer): void {
  entry.startedAt = Date.now();
  entry.handle = setTimeout(() => {
    removalTimers.delete(id);
    entry.remove(id);
  }, entry.remaining);
}

function scheduleRemoval(id: string, duration: number | null | undefined, remove: (id: string) => void): void {
  const existing = removalTimers.get(id);
  if (existing?.handle) clearTimeout(existing.handle);
  removalTimers.delete(id);
  if (!duration) return;
  const entry: RemovalTimer = { handle: null, remaining: duration, startedAt: Date.now(), remove };
  removalTimers.set(id, entry);
  if (!timersPaused) startTimer(id, entry);
}

// One toast at a time means a newer toast can replace a loading toast whose
// outcome is still to come (toast.promise, or a caller's own update). The
// outcome must still be seen, so a replaced loading toast is remembered here,
// and its success or error comes back as the current toast when it arrives.
type ToastSnapshot = Omit<Toast, 'id' | 'createdAt' | 'isExiting'> & { renderDescription?: () => ReactNode };
const replacedLoading = new Map<string, ToastSnapshot>();
/** A handler given to a loading toast after it was replaced: it goes to the outcome. (The one it had fired at replacement.) */
const closeForReplaced = new Map<string, (reason: ToastCloseReason) => void>();
// A returned outcome has a new id; updates and dismissals sent to the old id follow it.
const forwardedIds = new Map<string, string>();

// The API client's toast for a failed call carries the server's reason. The
// component that made the call usually raises its own "Failed to …" toast in its
// `catch`, and with one toast at a time that would replace the reason. So an
// error toast with nothing under its title, raised while that failure is still
// being handled (the same task, see `markApiErrorToast`), is folded into the API
// toast instead: its title, the server's reason under it. A bare error toast
// raised later is about something else and replaces it as any toast would.
const API_ERROR_FOLD_MS = 2000;
// Set while `toast.promise` shows the outcome of a promise whose error the API
// client did not show. That error is known not to be the API toast's failure, so
// its toast must not take that toast's reason and reference (see `addToast`).
let unmatchedOutcome = false;

type NewToast = Omit<Toast, 'id' | 'createdAt' | 'isExiting'>;
/** Fields to change on a toast. `renderDescription: null` drops the rich content so `description` shows. */
type ToastUpdate = Partial<Omit<Toast, 'id' | 'createdAt' | 'renderDescription'>> & {
  renderDescription?: (() => ReactNode) | null;
};

/** The API error toast a bare error toast folds into, if there is one. */
function apiToastToFoldInto(toast: NewToast): string | null {
  if (unmatchedOutcome) return null;
  if (toast.variant !== 'error' || toast.description || toast.renderDescription || toast.action || toast.onClose) return null;
  const apiToastId = recentApiErrorToast(API_ERROR_FOLD_MS);
  return apiToastId && isToastActive(apiToastId) ? apiToastId : null;
}

/**
 * What a caller's toast brings to the API toast it is folded into: its title,
 * and the icon, lifetime (`duration: null` keeps it up), close button and screen
 * edge it set. The API toast's description stays, and so does a close button an
 * earlier fold set when this one does not say.
 */
function foldedUpdate(
  foldInto: string,
  title: string,
  options: Pick<ToastOptions, 'icon' | 'duration' | 'showCloseButton' | 'placement' | 'onClose'> | undefined,
): Partial<Omit<Toast, 'id' | 'createdAt'>> {
  const current = useToastStore.getState().toasts.find((t) => t.id === foldInto);
  const showCloseButton = options?.showCloseButton ?? current?.showCloseButton;
  return {
    title,
    // The caller's close handler goes with its title: it is told when this toast closes.
    ...(options?.onClose ? { onClose: options.onClose } : {}),
    ...(options?.icon ? { icon: options.icon } : {}),
    ...(showCloseButton !== undefined ? { showCloseButton } : {}),
    ...(options?.placement ? { placement: options.placement } : {}),
    // Re-stating the variant restarts the clock with this duration. It would also
    // reset an omitted close button, which is why the current one is carried above.
    ...(options?.duration !== undefined ? { variant: 'error' as const, duration: options.duration } : {}),
  };
}

function resolveToastId(id: string): string {
  let current = id;
  const seen = new Set<string>();
  while (forwardedIds.has(current) && !seen.has(current)) {
    seen.add(current);
    current = forwardedIds.get(current)!;
  }
  return current;
}

function pauseRemovalTimers(): void {
  if (timersPaused) return;
  timersPaused = true;
  const now = Date.now();
  removalTimers.forEach((entry) => {
    if (!entry.handle) return;
    clearTimeout(entry.handle);
    entry.handle = null;
    entry.remaining = Math.max(0, entry.remaining - (now - entry.startedAt));
  });
}

function resumeRemovalTimers(): void {
  if (!timersPaused) return;
  timersPaused = false;
  removalTimers.forEach((entry, id) => {
    if (!entry.handle) startTimer(id, entry);
  });
}

export function getToastRenderDescription(
  id: string,
): (() => ReactNode) | undefined {
  return renderDescriptionByToastId.get(id);
}

// ========================================
// Store State & Actions
// ========================================

interface ToastState {
  toasts: Toast[];
  isHovered: boolean;               // Pointer or focus is on the toast: its timer is paused
  maxVisibleToasts: number;         // One toast at a time: a new one replaces the one showing
}

interface ToastActions {
  addToast: (toast: Omit<Toast, 'id' | 'createdAt' | 'isExiting'>) => string;
  /** Puts a built toast on screen now (internal: addToast decides whether it waits). */
  presentToast: (toast: Toast) => void;
  /** Ends a toast. `reason` is what its `onClose` hears: a caller dismissing by id is `dismissed`, the clock is `timeout`, a press of the close button is `close`. */
  removeToast: (id: string, reason?: ToastCloseReason) => void;
  updateToast: (id: string, updates: ToastUpdate) => void;
  clearAll: () => void;
  setHovered: (hovered: boolean) => void;
}

type ToastStore = ToastState & ToastActions;

// ========================================
// Constants
// ========================================

const generateId = () => `toast-${Date.now()}-${Math.random().toString(36).substr(2, 9)}`;

// A toast never outlives the action that raised it, so it cannot sit on a
// control the reader needs next. Errors stay a little longer to be read.
/** Auto-dismiss per variant; a toast with an action (Undo, View) uses its variant's too. */
export const TOAST_DEFAULT_DURATIONS: Record<ToastVariant, number | null> = {
  loading: null,      // Persist until updated/removed
  success: 4000,
  error: 6000,
  info: 4000,
  warning: 4000,
};

/** The exit transition's length if the motion role cannot be read (tests, no CSS). */
const FALLBACK_EXIT_MS = 240;

/**
 * How long a dismissed toast stays in the store while it fades: the
 * --motion-surface role its exit transition runs on (0 under reduced motion).
 */
function exitMs(): number {
  if (typeof document === 'undefined') return FALLBACK_EXIT_MS;
  const raw = getComputedStyle(document.documentElement).getPropertyValue('--motion-surface').trim();
  const value = parseFloat(raw);
  if (!raw || Number.isNaN(value)) return FALLBACK_EXIT_MS;
  return raw.endsWith('ms') ? value : value * 1000;
}

// A toast with an action (Undo, View) is never replaced, but by the next one on
// its topic: the reader could lose the only way back from what they just did.
// Toasts raised while one shows stay in the store marked `isWaiting`, and come
// up in order, one at a time, once it has gone. Only the newest toast that is
// not waiting is drawn.
const isShowing = (t: Toast) => !t.isExiting && !t.isWaiting;

// News of something elsewhere that its link opens ("Answer ready"). Nobody
// pressed anything for it, so it holds up other news only: it makes way for the
// reader's own toasts, and comes up again after them.
const isNews = (t: Toast) => t.variant === 'info' && Boolean(t.action?.href);

/** Whether a toast is on screen or waiting for its turn. */
export function isToastActive(id: string): boolean {
  return useToastStore.getState().toasts.some((t) => t.id === id && !t.isExiting);
}

const initialState: ToastState = {
  toasts: [],
  isHovered: false,
  maxVisibleToasts: 1,
};

// ========================================
// Store Implementation
// ========================================

export const useToastStore = create<ToastStore>()(
  devtools(
    immer((set, get) => ({
      ...initialState,

      addToast: (toastData) => {
        const foldInto = apiToastToFoldInto(toastData);
        if (foldInto) {
          get().updateToast(foldInto, foldedUpdate(foldInto, toastData.title, toastData));
          return foldInto;
        }
        const id = generateId();
        const { renderDescription, onClose, ...toastFields } = toastData;
        if (renderDescription) {
          renderDescriptionByToastId.set(id, renderDescription);
        }
        if (onClose) onCloseByToastId.set(id, onClose);
        // Action toasts (Undo, View) close on the same clock; the pause on hover or focus gives time to reach them.
        const duration = toastFields.duration !== undefined
          ? toastFields.duration
          : TOAST_DEFAULT_DURATIONS[toastFields.variant];

        const toast: Toast = {
          ...toastFields,
          id,
          createdAt: Date.now(),
          placement: toastFields.placement ?? 'bottom',
          showCloseButton: toastFields.showCloseButton ?? (toastFields.variant !== 'loading'),
          duration,
        };

        const before = toast.topic ? get().toasts.find((t) => !t.isExiting && t.topic === toast.topic) : undefined;
        if (before && !before.isWaiting) {
          get().presentToast(toast);
          return id;
        }
        if (before) get().removeToast(before.id);

        const { toasts, isHovered } = get();
        // News the reader points at stays: their press must not land on a card that took its place.
        const makesWay = (t: Toast) => !isNews(toast) && isNews(t) && (t.isWaiting || !isHovered);
        const holdsUp = (t: Toast) => !makesWay(t) && (t.isWaiting || (isShowing(t) && t.action && t.variant !== 'loading'));
        if (toasts.some(holdsUp)) {
          set((state) => {
            const firstNews = state.toasts.findIndex((t) => t.isWaiting && makesWay(t));
            state.toasts.splice(firstNews === -1 ? state.toasts.length : firstNews, 0, { ...toast, isWaiting: true });
          });
          return id;
        }
        const news = toasts.find((t) => isShowing(t) && makesWay(t));
        if (news) {
          scheduleRemoval(news.id, null, () => {});
          set((state) => {
            const shown = state.toasts.find((t) => t.id === news.id);
            if (shown) shown.isWaiting = true;
          });
        }
        get().presentToast(toast);
        return id;
      },

      presentToast: (toast) => {
        const { id, duration } = toast;
        // A pause belongs to the card that was pointed at or focused. That card is
        // leaving (replaced, closed, or its action pressed), and a removed card
        // fires no leave or blur event, so the pause ends here: the new card
        // starts its full lifetime, and pauses again once the pointer comes to it, or on focus.
        if (get().isHovered) get().setHovered(false);
        // One toast at a time: the one showing makes way for the new one. A
        // loading toast is remembered so its outcome can still be shown.
        // The replaced toasts' `onClose` calls wait until the new one is in place: a handler that raises a toast of its own, or clears them all,
        // then meets the new toast like any other, not a store that is about to get one.
        const outer = deferredCloses;
        const owed: [string, ToastCloseReason][] = [];
        deferredCloses = owed;
        try {
          get()
            .toasts.filter(isShowing)
            .forEach((t) => {
              if (t.variant === 'loading') {
                const { id: replacedId, createdAt: _createdAt, isExiting: _isExiting, isWaiting: _isWaiting, ...fields } = t;
                replacedLoading.set(replacedId, { ...fields, renderDescription: renderDescriptionByToastId.get(replacedId) });
              }
              get().removeToast(t.id, 'replaced');
            });
        } finally {
          deferredCloses = outer;
        }

        set((state) => {
          // Add new toast to the beginning (newest first); a waiting one moves up from the queue.
          state.toasts = state.toasts.filter((t) => t.id !== id);
          state.toasts.unshift({ ...toast, isWaiting: false });
        });

        scheduleRemoval(id, duration, (toastId) => get().removeToast(toastId, 'timeout'));
        for (const [closedId, reason] of owed) closeOrDefer(closedId, reason);
      },

      removeToast: (requestedId, requestedReason = 'dismissed') => {
        const id = resolveToastId(requestedId);
        // A toast that closes itself from its own action ends as that action.
        const reason = requestedReason === 'dismissed' && actingOn === id ? 'action' : requestedReason;
        // Dismissing a replaced loading toast means its outcome is no longer wanted.
        if (!get().toasts.some((t) => t.id === id && isShowing(t))) {
          replacedLoading.delete(requestedId);
          replacedLoading.delete(id);
          closeForReplaced.delete(requestedId);
          closeForReplaced.delete(id);
        }
        // A toast still waiting for its turn is simply dropped.
        if (get().toasts.some((t) => t.id === id && t.isWaiting)) {
          renderDescriptionByToastId.delete(id);
          set((state) => {
            state.toasts = state.toasts.filter((t) => t.id !== id);
          });
          closeOrDefer(id, 'dropped');
          return;
        }
        // Check if toast exists and isn't already exiting
        const existingToast = get().toasts.find((t) => t.id === id);
        if (!existingToast || existingToast.isExiting) return;
        scheduleRemoval(id, null, () => {});

        set((state) => {
          const index = state.toasts.findIndex((t) => t.id === id);
          if (index !== -1) {
            state.toasts[index].isExiting = true;
          }
        });

        // The next waiting toast comes up as this one leaves, with its full lifetime from now; not into a place already taken.
        const next = reason === 'replaced' ? undefined : get().toasts.find((t) => t.isWaiting);
        if (next) get().presentToast({ ...next, createdAt: Date.now() });
        // After the next one is up, so a handler that raises a toast of its own queues behind it instead of cutting in.
        closeOrDefer(id, reason);

        // Remove after the exit transition
        setTimeout(() => {
          // Drop the out-of-state render callback so the module-level map does
          // not retain closures for dismissed toasts (memory leak otherwise).
          renderDescriptionByToastId.delete(id);
          set((state) => {
            state.toasts = state.toasts.filter((t) => t.id !== id);
          });
          // A card removed from under the pointer or focus fires no leave or blur event,
          // so with nothing left on screen the pause ends here.
          if (get().toasts.length === 0 && get().isHovered) get().setHovered(false);
        }, exitMs());
      },

      updateToast: (requestedId, updates) => {
        const id = resolveToastId(requestedId);
        const { renderDescription, onClose: updatedOnClose, ...toastUpdates } = updates;
        // A new `onClose` replaces the old one; the handler never goes into the immer state.
        if (updatedOnClose && get().toasts.some((t) => t.id === id && !t.isExiting)) onCloseByToastId.set(id, updatedOnClose);

        // The toast was replaced while it was loading: keep its progress, and
        // bring its outcome back as the current toast.
        const replaced = replacedLoading.get(id);
        const showing = get().toasts.some((t) => t.id === id && !t.isExiting);
        // (a waiting toast counts as showing here: it is updated where it waits)
        if (replaced && !showing) {
          if (updatedOnClose) closeForReplaced.set(id, updatedOnClose);
          const next: ToastSnapshot = {
            ...replaced,
            ...toastUpdates,
            renderDescription: renderDescription === undefined ? replaced.renderDescription : renderDescription ?? undefined,
          };
          if (!toastUpdates.variant || toastUpdates.variant === 'loading') {
            replacedLoading.set(id, next);
            return;
          }
          replacedLoading.delete(id);
          const outcomeOnClose = updatedOnClose ?? closeForReplaced.get(id);
          closeForReplaced.delete(id);
          // The outcome's own close button and lifetime, not the loading toast's.
          const { duration: _loadingDuration, showCloseButton: _loadingClose, ...outcome } = next;
          const newId = get().addToast({
            ...outcome,
            ...(outcomeOnClose ? { onClose: outcomeOnClose } : {}),
            ...(toastUpdates.duration !== undefined ? { duration: toastUpdates.duration } : {}),
            ...(toastUpdates.showCloseButton !== undefined ? { showCloseButton: toastUpdates.showCloseButton } : {}),
          });
          forwardedIds.set(id, newId);
          return;
        }

        if (renderDescription !== undefined) {
          if (renderDescription) {
            renderDescriptionByToastId.set(id, renderDescription);
          } else {
            renderDescriptionByToastId.delete(id);
          }
        }

        set((state) => {
          const toast = state.toasts.find((t) => t.id === id);
          if (toast) {
            Object.assign(toast, toastUpdates);

            // A changed variant (e.g. loading -> error) gets the new variant's close button and
            // auto-dismiss, with an explicit duration taking precedence over the default.
            if (toastUpdates.variant) {
              const newDuration = toastUpdates.duration !== undefined
                ? toastUpdates.duration
                : TOAST_DEFAULT_DURATIONS[toastUpdates.variant];
              toast.duration = newDuration;
              toast.showCloseButton = toastUpdates.showCloseButton ?? (toastUpdates.variant !== 'loading');

              // A waiting toast's clock starts when it comes up, not now.
              if (!toast.isWaiting) scheduleRemoval(id, newDuration, (toastId) => get().removeToast(toastId, 'timeout'));
            }
          }
        });
      },

      clearAll: () => {
        const closing = [...onCloseByToastId.entries()];
        // Inside an action or a replacement the notifications wait with the others, and a toast already owed its own reason keeps it.
        const deferring = deferredCloses;
        if (deferring) {
          for (const [id] of closing) if (!deferring.some(([owedId]) => owedId === id)) deferring.push([id, 'cleared']);
        } else {
          onCloseByToastId.clear();
        }
        renderDescriptionByToastId.clear();
        replacedLoading.clear();
        closeForReplaced.clear();
        forwardedIds.clear();
        forgetApiErrorToast();
        removalTimers.forEach((timer) => {
          if (timer.handle) clearTimeout(timer.handle);
        });
        removalTimers.clear();
        timersPaused = false;
        set((state) => {
          state.toasts = [];
          state.isHovered = false;
        });
        // With the list already empty, so a handler sees the store as it is now.
        (deferring ? [] : closing).forEach(([, handler]) => {
          try {
            handler('cleared');
          } catch (error) {
            console.error('Toast onClose failed:', error);
          }
        });
      },

      setHovered: (hovered) => {
        if (hovered) pauseRemovalTimers();
        else resumeRemovalTimers();
        set((state) => {
          state.isHovered = hovered;
        });
      },
    })),
    { name: 'ToastStore' }
  )
);

// ========================================
// Selectors
// ========================================

export const selectToasts = (state: ToastStore) => state.toasts;
export const selectIsHovered = (state: ToastStore) => state.isHovered;
export const selectMaxVisibleToasts = (state: ToastStore) => state.maxVisibleToasts;

// ========================================
// Toast Helper API
// ========================================

export const toast = {
  /**
   * Show a loading toast (persists until updated/removed)
   * @returns Toast ID for later updates
   */
  loading: (title: string, options?: ToastOptions): string => {
    return useToastStore.getState().addToast({
      variant: 'loading',
      title,
      ...options,
    });
  },

  /**
   * Show a success toast (auto-dismiss after 4s)
   */
  success: (title: string, options?: ToastOptions): string => {
    return useToastStore.getState().addToast({
      variant: 'success',
      title,
      ...options,
    });
  },

  /**
   * Show an error toast (auto-dismiss after 6s)
   */
  error: (title: string, options?: ToastOptions): string => {
    return useToastStore.getState().addToast({
      variant: 'error',
      title,
      ...options,
    });
  },

  /**
   * Show an info toast (auto-dismiss after 4s)
   */
  info: (title: string, options?: ToastOptions): string => {
    return useToastStore.getState().addToast({
      variant: 'info',
      title,
      ...options,
    });
  },

  /**
   * Show a warning toast (auto-dismiss after 4s)
   */
  warning: (title: string, options?: ToastOptions): string => {
    return useToastStore.getState().addToast({
      variant: 'warning',
      title,
      ...options,
    });
  },

  /**
   * Update an existing toast (useful for loading -> success/error transitions)
   */
  update: (id: string, updates: ToastUpdate): void => {
    useToastStore.getState().updateToast(id, updates);
  },

  /**
   * Dismiss a specific toast
   */
  dismiss: (id: string): void => {
    useToastStore.getState().removeToast(id);
  },

  /**
   * Dismiss all toasts
   */
  dismissAll: (): void => {
    useToastStore.getState().clearAll();
  },

  /**
   * Promise helper - shows loading, then success/error based on promise result
   */
  promise: async <T>(
    promise: Promise<T>,
    options: {
      loading: string;
      success: string | ((data: T) => string);
      error: string | ((err: unknown) => string);
      loadingOptions?: ToastOptions;
      successOptions?: ToastOptions;
      errorOptions?: ToastOptions;
    }
  ): Promise<T> => {
    const id = toast.loading(options.loading, options.loadingOptions);

    try {
      const result = await promise;
      const successMessage = typeof options.success === 'function'
        ? options.success(result)
        : options.success;

      toast.update(id, {
        variant: 'success',
        title: successMessage,
        ...options.successOptions,
      });

      return result;
    } catch (err) {
      const errorMessage = typeof options.error === 'function'
        ? options.error(err)
        : options.error;
      const { errorOptions } = options;
      const ownDescription = Boolean(errorOptions?.description || errorOptions?.renderDescription);

      // The API client already showed this failure with the server's reason:
      // that toast takes this title, rather than a bare title replacing it.
      const shownId = errorToastIdOf(err);
      if (shownId && isToastActive(shownId) && !ownDescription && !errorOptions?.action) {
        toast.update(shownId, foldedUpdate(shownId, errorMessage, errorOptions));
        toast.dismiss(id);
        throw err;
      }

      // A quiet call's failure, or one whose API toast has already gone (as
      // `toastApiFailure` does): say why under the title (the server's reason when
      // it was written for a reader, else the generic sentence), and the reference.
      const reason =
        !ownDescription && isProcessedError(err) && !isUntoldFailure(err)
          ? describeFailure(err, i18n.t('errorToast.somethingWentWrongDescription'))
          : '';

      // This error is not the one any API toast on screen is about (that case is
      // handled above), so if such a toast replaced the loading one, the outcome
      // comes back on its own rather than folding into it.
      unmatchedOutcome = true;
      try {
        toast.update(id, {
          variant: 'error',
          title: errorMessage,
          ...errorOptions,
          // The loading toast's progress content would render instead of the reason.
          ...(reason ? { description: reason, renderDescription: null } : {}),
        });
      } finally {
        unmatchedOutcome = false;
      }

      throw err;
    }
  },
};

// A loading toast waits on work of the session that just ended, which never settles; other toasts
// (e.g. "Password updated" before a planned sign-out) stay.
onSessionEnd(() => {
  useToastStore
    .getState()
    .toasts.filter((t) => t.variant === 'loading')
    .forEach((t) => toast.dismiss(t.id));
});
