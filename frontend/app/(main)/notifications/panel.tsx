'use client';

import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
} from 'react';
import { SidebarLoadMoreButton } from '@/app/(main)/knowledge-base/sidebar/sidebar-load-more-button';
import { createPortal } from 'react-dom';
import { Theme, Flex, Text, Box, IconButton, Tooltip } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Spinner } from '@/app/components/ui/spinner';
import { NotificationsApi, type NotificationListFilter, type NotificationListItem } from './api';
import { useNotificationStore, getVisibleNotifications } from './store';
import { NotificationRow, chatConversationIdFromHref, type NotificationRowAction } from './notification-row';
import { CONNECT_DIALOG_ATTR } from '@/app/(main)/workspace/connectors/components/user-access/connect-account';
import { useChatStore } from '@/chat/store';
import {
  NotificationFilterMenu,
  NOTIFICATIONS_PANEL_TOOLTIP_CLASS,
} from './notification-filter-menu';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { useDeferredLoading } from '@/app/components/ui/use-deferred-loading';
import { useTranslation } from 'react-i18next';
import { notificationExtension } from '@/config';
import { usePathname, useSearchParams } from 'next/navigation';
import { useSidebarWidthStore } from '@/lib/store/sidebar-width-store';
import { useNavHidden } from '@/app/components/sidebar/use-nav-hidden';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { isProcessedError } from '@/lib/api/api-error';
import { asSentence, describeFailure } from '@/lib/api/error-description';
import {
  PANEL_COMPACT_TIME_WIDTH,
  PANEL_MAX_WIDTH,
  PANEL_MIN_WIDTH,
  useNotificationPanelWidthStore,
} from './panel-width-store';

/** Square on the rail side, rounded on the open side. */
/** What failed, then why in the server's words (with its reference) when the server wrote them for a reader. */
function withReason(what: string, error: unknown): string {
  const reason = isProcessedError(error) ? describeFailure(error) : '';
  return reason ? `${asSentence(what)} ${reason}` : what;
}

const PANEL_RADIUS = '0 var(--radius-4) var(--radius-4) 0';

/** Opening and closing ride the motion roles, so reduced motion makes both instant. */
const OPEN_ANIMATION = 'notif-panel-slide-in var(--motion-surface) var(--motion-ease)';
const CLOSE_ANIMATION = 'notif-panel-slide-out var(--motion-control) var(--motion-ease) forwards';

const prefersReducedMotion = () =>
  typeof window !== 'undefined' &&
  typeof window.matchMedia === 'function' &&
  window.matchMedia('(prefers-reduced-motion: reduce)').matches;

/** The Inbox button that opened the panel, if it is on screen (the rail may be collapsed). */
function findVisibleInboxTrigger(): HTMLElement | null {
  const triggers = document.querySelectorAll<HTMLElement>('[data-ph-notifications-trigger]');
  return Array.from(triggers).find((el) => el.getClientRects().length > 0) ?? null;
}

/** The drawer's Open sidebar button, when the rail is a closed drawer. */
function findVisibleOpenSidebar(label: string): HTMLElement | null {
  const buttons = document.querySelectorAll<HTMLElement>('button[aria-label]');
  return (
    Array.from(buttons).find((el) => el.getAttribute('aria-label') === label && el.getClientRects().length > 0) ??
    null
  );
}

/**
 * Floating notification panel.
 *
 * Portaled to document.body and positioned with `position: fixed` so it
 * overlays the main content area instead of pushing it. The left offset
 * tracks the sidebar width so the panel always appears just to the right
 * of the sidebar.
 */
export function NotificationsPanel() {
  const { t } = useTranslation();
  const isPanelOpen = useNotificationStore((s) => s.isPanelOpen);
  const closePanel = useNotificationStore((s) => s.closePanel);
  const notifications = useNotificationStore((s) => s.notifications);
  const hasMore = useNotificationStore((s) => s.hasMore);
  const isLoadingMore = useNotificationStore((s) => s.isLoadingMore);
  const loadMore = useNotificationStore((s) => s.loadMore);
  const ensureBackfill = useNotificationStore((s) => s.ensureBackfill);
  const setInitialPage = useNotificationStore((s) => s.setInitialPage);
  const setStats = useNotificationStore((s) => s.setStats);
  const markReadStore = useNotificationStore((s) => s.markRead);
  const markUnreadStore = useNotificationStore((s) => s.markUnread);
  const markAllReadStore = useNotificationStore((s) => s.markAllRead);
  const removeStore = useNotificationStore((s) => s.remove);
  const archiveStore = useNotificationStore((s) => s.archive);
  const unarchiveStore = useNotificationStore((s) => s.unarchive);
  const listFilter = useNotificationStore((s) => s.listFilter);
  const setListFilter = useNotificationStore((s) => s.setListFilter);
  const unreadCount = useNotificationStore((s) => s.unreadCount);

  const pathname = usePathname();
  const searchParams = useSearchParams();
  const searchKey = searchParams.toString();

  // Close when route or query changes (e.g. Collections, recent chat ?conversationId=).
  const prevRouteRef = useRef({ pathname, searchKey });
  useEffect(() => {
    const prev = prevRouteRef.current;
    if (prev.pathname === pathname && prev.searchKey === searchKey) return;
    prevRouteRef.current = { pathname, searchKey };
    closePanel();
  }, [pathname, searchKey, closePanel]);

  const sidebarWidth = useSidebarWidthStore((s) => s.sidebarWidth);
  const navHidden = useNavHidden();
  const isMobile = useIsMobile();
  const storedPanelWidth = useNotificationPanelWidthStore((s) => s.panelWidth);
  const setPanelWidth = useNotificationPanelWidthStore((s) => s.setPanelWidth);
  const panelWidth = Math.min(PANEL_MAX_WIDTH, Math.max(PANEL_MIN_WIDTH, storedPanelWidth));
  /** Live rendered width — updates during drag (store `panelWidth` only commits on mouseup). */
  const [layoutPanelWidth, setLayoutPanelWidth] = useState(panelWidth);

  // On mobile the sidebar is a fixed overlay and doesn't consume layout space,
  // so the panel should start from the left edge.
  const leftOffset = isMobile || navHidden ? 0 : sidebarWidth;

  // ── Animation state ────────────────────────────────────────────────────────
  // `isVisible`  — controls whether the portal is in the DOM at all.
  // `isClosing`  — true during the exit animation; keeps portal mounted until
  //                onAnimationEnd fires, then sets isVisible = false.
  const [isVisible, setIsVisible] = useState(false);
  const [isClosing, setIsClosing] = useState(false);
  // Guards against triggering a close animation on the very first render
  // (when isPanelOpen is false but the panel has never been opened).
  const hasOpenedRef = useRef(false);

  useEffect(() => {
    if (isPanelOpen) {
      hasOpenedRef.current = true;
      setIsClosing(false);
      setIsVisible(true);
    } else if (hasOpenedRef.current) {
      // Panel was open before — play exit animation, then unmount. Under reduced
      // motion there is no exit animation to wait for.
      if (prefersReducedMotion()) {
        setIsVisible(false);
        setIsClosing(false);
      } else {
        setIsClosing(true);
      }
    }
  }, [isPanelOpen]);

  const handleAnimationEnd = () => {
    if (isClosing) {
      setIsVisible(false);
      setIsClosing(false);
    }
  };
  // ──────────────────────────────────────────────────────────────────────────

  // ── Live-track sidebar width during drag ───────────────────────────────────
  // The sidebar resize handler mutates DOM styles directly (no store update
  // until mouseup). A ResizeObserver on the sidebar slot element fires every
  // pixel during drag, so we patch style.left in-place instead of waiting for
  // a React re-render triggered by the store update.
  const panelRef = useRef<HTMLDivElement>(null);
  const widthRef = useRef(panelWidth);
  const [isResizingPanel, setIsResizingPanel] = useState(false);
  const [resizeHandleHovered, setResizeHandleHovered] = useState(false);

  useEffect(() => {
    widthRef.current = panelWidth;
  }, [panelWidth]);

  useLayoutEffect(() => {
    setLayoutPanelWidth(panelWidth);
  }, [panelWidth]);

  useLayoutEffect(() => {
    const el = panelRef.current;
    if (!el) return;
    const syncWidth = () => {
      const next = el.getBoundingClientRect().width;
      setLayoutPanelWidth((prev) => (Math.abs(prev - next) < 0.5 ? prev : next));
    };
    syncWidth();
    const ro = new ResizeObserver(syncWidth);
    ro.observe(el);
    return () => ro.disconnect();
  }, [isVisible]);

  const handleResizePointerDown = useCallback(
    (e: ReactPointerEvent) => {
      e.preventDefault();
      const el = panelRef.current;
      if (!el) return;

      const rect = el.getBoundingClientRect();

      setIsResizingPanel(true);
      document.body.style.cursor = 'col-resize';
      document.body.style.userSelect = 'none';

      const onPointerMove = (ev: PointerEvent) => {
        const next = Math.min(PANEL_MAX_WIDTH, Math.max(PANEL_MIN_WIDTH, ev.clientX - rect.left));
        widthRef.current = next;
        el.style.width = `${next}px`;
      };

      const onPointerUp = () => {
        setIsResizingPanel(false);
        document.body.style.cursor = '';
        document.body.style.userSelect = '';
        document.removeEventListener('pointermove', onPointerMove);
        document.removeEventListener('pointerup', onPointerUp);
        document.removeEventListener('pointercancel', onPointerUp);
        setPanelWidth(widthRef.current);
      };

      document.addEventListener('pointermove', onPointerMove);
      document.addEventListener('pointerup', onPointerUp);
      document.addEventListener('pointercancel', onPointerUp);
    },
    [setPanelWidth],
  );

  useEffect(() => {
    if (!isVisible) return;
    const slot = document.querySelector<HTMLElement>('[data-ph-sidebar-slot]');
    if (!slot) return;

    const observer = new ResizeObserver((entries) => {
      const el = panelRef.current;
      if (!el) return;
      const w = isMobile || navHidden ? 0 : Math.round(entries[0].contentRect.width);
      el.style.left = `${w}px`;
    });

    observer.observe(slot);
    return () => observer.disconnect();
  }, [isVisible, isMobile, navHidden]);
  // ──────────────────────────────────────────────────────────────────────────

  const [loading, setLoading] = useState(false);
  const [markingAllRead, setMarkingAllRead] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const pendingActionsRef = useRef(new Map<string, NotificationRowAction>());
  const [pendingActions, setPendingActions] = useState<
    Map<string, NotificationRowAction>
  >(() => new Map());

  const syncPendingActions = useCallback(() => {
    setPendingActions(new Map(pendingActionsRef.current));
  }, []);

  const beginRowAction = useCallback(
    (id: string, action: NotificationRowAction): boolean => {
      if (pendingActionsRef.current.has(id)) return false;
      pendingActionsRef.current.set(id, action);
      syncPendingActions();
      return true;
    },
    [syncPendingActions],
  );

  const endRowAction = useCallback(
    (id: string) => {
      pendingActionsRef.current.delete(id);
      syncPendingActions();
    },
    [syncPendingActions],
  );

  const rowExtension = notificationExtension.usePanelRows({
    isPanelOpen,
    beginRowAction: (id) => beginRowAction(id, 'extra'),
    endRowAction,
    setError,
  });

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [page, stats] = await Promise.all([
        NotificationsApi.list(
          listFilter === 'unread'
            ? { status: 'unread' }
            : listFilter === 'archived'
            ? { status: 'archived' }
            : {},
        ),
        NotificationsApi.getStats(),
      ]);
      setInitialPage(page);
      setStats(stats);
    } catch (e) {
      setError(withReason(t('notifications.loadFailed'), e));
    } finally {
      setLoading(false);
    }
  }, [setInitialPage, setStats, listFilter, t]);

  useEffect(() => {
    if (isPanelOpen) void load();
  }, [isPanelOpen, load]);

  const handleFilterChange = (next: NotificationListFilter) => {
    setListFilter(next);
  };

  const displayNotifications = getVisibleNotifications(notifications, listFilter);

  // The first page, or the backfill behind an empty filter, is loading.
  const listLoading = displayNotifications.length === 0 && (loading || hasMore || isLoadingMore);
  const listSkeleton = useDeferredLoading(listLoading);
  const showListSkeleton = listLoading || listSkeleton.visible;

  useEffect(() => {
    if (!isPanelOpen || loading) return;
    void ensureBackfill();
  }, [isPanelOpen, loading, displayNotifications.length, hasMore, listFilter, ensureBackfill]);

  // Close on Escape
  useEffect(() => {
    if (!isPanelOpen) return;
    const handler = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      // An Escape pressed inside an open menu, popover or dialog (the filter menu) belongs
      // to that layer: only it closes, and the panel stays. Judged by where the key was
      // pressed, not by defaultPrevented: the Filter tooltip that shows when focus returns
      // to its trigger also marks Escape handled, and must not keep the panel open.
      const target = e.target instanceof Element ? e.target : null;
      if (target?.closest('[role="menu"], [role="dialog"], [role="alertdialog"], [data-radix-popper-content-wrapper]')) return;
      closePanel();
    };
    window.addEventListener('keydown', handler);
    return () => window.removeEventListener('keydown', handler);
  }, [isPanelOpen, closePanel]);

  // Focus moves into the panel when it opens, so the keyboard lands where the
  // content is, and back to the Inbox button when it closes from inside.
  useEffect(() => {
    if (!isPanelOpen || !isVisible) return;
    const panel = panelRef.current;
    if (panel && !panel.contains(document.activeElement)) panel.focus({ preventScroll: true });
  }, [isPanelOpen, isVisible]);

  useEffect(() => {
    if (isPanelOpen || !hasOpenedRef.current) return;
    const panel = panelRef.current;
    const active = document.activeElement;
    // Focus was in the panel, in a menu it opened (portalled outside it), or nowhere: hand it
    // back to the Inbox button, or to Open sidebar when the rail is a closed drawer.
    const focusWasOurs =
      active === null ||
      active === document.body ||
      !active.isConnected ||
      Boolean(panel?.contains(active)) ||
      active.closest('[data-ph-notifications-filter-menu], [data-radix-popper-content-wrapper]') !== null;
    if (!focusWasOurs) return;
    (findVisibleInboxTrigger() ?? findVisibleOpenSidebar(t('sidebar.open')))?.focus();
  }, [isPanelOpen, t]);

  // On a phone the panel covers the page, so it behaves as a modal sheet: the page
  // behind is inert (out of the tab order and the accessibility tree) while it is open.
  useEffect(() => {
    if (!isPanelOpen || !isVisible || !isMobile) return;
    const portalRoot = panelRef.current?.closest('body > *');
    const background = Array.from(document.body.children).filter(
      (el): el is HTMLElement =>
        el instanceof HTMLElement &&
        el !== portalRoot &&
        el.tagName !== 'SCRIPT' &&
        el.tagName !== 'STYLE' &&
        !el.hasAttribute('inert'),
    );
    background.forEach((el) => el.setAttribute('inert', ''));
    return () => background.forEach((el) => el.removeAttribute('inert'));
  }, [isPanelOpen, isVisible, isMobile]);

  // Close when clicking outside the panel (main content, sidebar items, etc.).
  // Exclude the notifications toggle so mousedown does not fight with its click handler.
  useEffect(() => {
    if (!isPanelOpen) return;

    const handlePointerDown = (e: MouseEvent) => {
      const target = e.target;
      if (!(target instanceof Node)) return;
      if (panelRef.current?.contains(target)) return;
      if (target instanceof Element) {
        if (target.closest('[data-ph-notifications-trigger]')) return;
        // Filter menu is portaled outside the panel; keep panel open while using it.
        if (
          target.closest('[data-ph-notifications-filter-menu]') ||
          target.closest('.rt-DropdownMenuContent') ||
          // The connect-account token dialog opened from a row.
          target.closest(`.rt-BaseDialogOverlay:has([${CONNECT_DIALOG_ATTR}])`) ||
          // Any other dialog over the panel, portaled outside it: one a row opened (the page behind is inert while the
          // panel is open, so nothing else can open one). Closing the panel would unmount it under the click.
          target.closest('[role="dialog"], [role="alertdialog"], .rt-BaseDialogOverlay') ||
          // A toast, whose Undo may be for what a row just did (a declined request): reaching it keeps the panel.
          target.closest('[data-ph-toast-region]')
        ) {
          return;
        }
      }
      closePanel();
    };

    document.addEventListener('mousedown', handlePointerDown);
    return () => document.removeEventListener('mousedown', handlePointerDown);
  }, [isPanelOpen, closePanel]);

  // A link to the page already open changes no route, so neither the route-change close
  // above nor the chat page's own loading runs: close here, and refetch the conversation
  // whether it is open now or cached from earlier, since the notification says it changed.
  const onOpenLink = (href: string) => {
    closePanel();
    const conversationId = chatConversationIdFromHref(href);
    if (conversationId) useChatStore.getState().invalidateConversation(conversationId);
  };

  const onMarkRead = async (n: NotificationListItem) => {
    if (n.status === 'read' || !n._id || !beginRowAction(n._id, 'markRead')) return;
    try {
      await NotificationsApi.markRead(n._id);
      markReadStore(n._id);
      const stats = await NotificationsApi.getStats();
      setStats(stats);
    } catch (e) {
      setError(withReason(t('notifications.updateFailed'), e));
    } finally {
      endRowAction(n._id);
    }
  };

  const onMarkUnread = async (n: NotificationListItem) => {
    if (n.status === 'unread' || !n._id || !beginRowAction(n._id, 'markUnread')) return;
    try {
      await NotificationsApi.markUnread(n._id);
      markUnreadStore(n._id);
      const stats = await NotificationsApi.getStats();
      setStats(stats);
    } catch (e) {
      setError(withReason(t('notifications.updateFailed'), e));
    } finally {
      endRowAction(n._id);
    }
  };

  const onMarkAllRead = async () => {
    if (unreadCount === 0 || markingAllRead) return;
    setMarkingAllRead(true);
    setError(null);
    try {
      await NotificationsApi.markAllRead();
      markAllReadStore();
      const stats = await NotificationsApi.getStats();
      setStats(stats);
    } catch (e) {
      setError(withReason(t('notifications.updateFailed'), e));
    } finally {
      setMarkingAllRead(false);
    }
  };

  const onDismiss = async (n: NotificationListItem) => {
    if (!n._id || !beginRowAction(n._id, 'dismiss')) return;
    try {
      await NotificationsApi.remove(n._id);
      removeStore(n._id);
      const stats = await NotificationsApi.getStats();
      setStats(stats);
    } catch (e) {
      setError(withReason(t('notifications.removeFailed'), e));
    } finally {
      endRowAction(n._id);
    }
  };

  const onArchive = async (n: NotificationListItem) => {
    if (!n._id || n.status === 'archived' || !beginRowAction(n._id, 'archive')) return;
    try {
      await NotificationsApi.archive(n._id);
      archiveStore(n._id);
      const stats = await NotificationsApi.getStats();
      setStats(stats);
    } catch (e) {
      setError(withReason(t('notifications.updateFailed'), e));
    } finally {
      endRowAction(n._id);
    }
  };

  const onUnarchive = async (n: NotificationListItem) => {
    if (!n._id || n.status !== 'archived' || !beginRowAction(n._id, 'unarchive')) return;
    try {
      await NotificationsApi.unarchive(n._id);
      unarchiveStore(n._id);
    } catch (e) {
      setError(withReason(t('notifications.updateFailed'), e));
    } finally {
      endRowAction(n._id);
    }
  };

  if (!isVisible || typeof document === 'undefined') return null;

  return createPortal(
    <Theme appearance="inherit" hasBackground={false}>
      <style>{`
        @keyframes notif-panel-slide-in {
          from { opacity: 0; transform: translateX(-16px); }
          to   { opacity: 1; transform: translateX(0); }
        }
        @keyframes notif-panel-slide-out {
          from { opacity: 1; transform: translateX(0); }
          to   { opacity: 0; transform: translateX(-16px); }
        }
        [data-ph-notifications-filter-menu],
        [data-ph-notifications-filter-menu] .rt-PopperContent {
          z-index: 9200 !important;
        }
        .rt-TooltipContent.${NOTIFICATIONS_PANEL_TOOLTIP_CLASS} {
          z-index: 9200 !important;
          pointer-events: none;
        }
        .rt-BaseDialogOverlay:has([${CONNECT_DIALOG_ATTR}]) {
          z-index: 9200;
        }
        [data-ph-notifications-header-actions] > * {
          position: relative;
          isolation: isolate;
        }
        [data-ph-notifications-header-actions] > *:hover {
          z-index: 1;
        }
        [data-ph-notification-row][data-read="true"] {
          background-color: var(--gray-a2);
        }
        html.dark [data-ph-notification-row][data-read="true"] {
          background-color: transparent;
        }
        html.dark [data-ph-notification-row][data-read="false"] {
          background-color: var(--gray-a2);
        }
        [data-ph-notification-row]:hover {
          background-color: var(--olive-3);
        }
        html.dark [data-ph-notification-row][data-read="true"]:hover {
          background-color: var(--gray-a3);
        }
        html.dark [data-ph-notification-row][data-read="false"]:hover {
          background-color: var(--gray-a6);
        }
        [data-ph-notification-row-meta] {
          position: relative;
          flex-shrink: 0;
          align-self: flex-start;
          min-width: 88px;
          min-height: var(--space-5);
          display: flex;
          align-items: center;
          justify-content: flex-end;
        }
        [data-ph-notification-row] [data-ph-notification-row-actions] {
          position: absolute;
          right: 0;
          top: 50%;
          transform: translateY(-50%);
          opacity: 0;
          visibility: hidden;
          pointer-events: none;
        }
        [data-ph-notification-row]:hover [data-ph-notification-row-actions] {
          opacity: 1;
          visibility: visible;
          pointer-events: auto;
        }
        [data-ph-notification-row][data-action-pending="true"] [data-ph-notification-row-actions] {
          opacity: 1;
          visibility: visible;
          pointer-events: auto;
        }
        [data-ph-notification-row] [data-ph-notification-row-time] {
          position: absolute;
          right: 0;
          top: 50%;
          transform: translateY(-50%);
          opacity: 1;
          visibility: visible;
          white-space: nowrap;
        }
        [data-ph-notification-row]:hover [data-ph-notification-row-time] {
          opacity: 0;
          visibility: hidden;
          pointer-events: none;
        }
        [data-ph-notification-row][data-action-pending="true"] [data-ph-notification-row-time] {
          opacity: 0;
          visibility: hidden;
          pointer-events: none;
        }
        @media (hover: none) {
          [data-ph-notification-row] [data-ph-notification-row-actions] {
            opacity: 1;
            visibility: visible;
            pointer-events: auto;
          }
          [data-ph-notification-row] [data-ph-notification-row-time] {
            opacity: 0;
            visibility: hidden;
            pointer-events: none;
          }
        }
        [data-ph-notification-row] [data-ph-notification-row-title-link] {
          text-decoration: none;
        }
        [data-ph-notification-row] [data-ph-notification-row-title-link]:hover {
          text-decoration: underline;
        }
      `}</style>
      <Box
        ref={panelRef}
        data-ph-notifications-panel=""
        role="complementary"
        aria-label={t('nav.inbox')}
        tabIndex={-1}
        onAnimationEnd={handleAnimationEnd}
        style={{
          position: 'fixed',
          top: 0,
          left: `${leftOffset}px`,
          bottom: 0,
          width: isMobile ? '100%' : `${panelWidth}px`,
          maxWidth: `calc(100vw - ${leftOffset}px)`,
          zIndex: 9100,
          display: 'flex',
          flexDirection: 'column',
          outline: 'none',
          // Glass over the page, as the other floating chrome; a phone sheet fills the
          // screen with no edge or corner.
          // Frosted like the other side panels (shared frost tokens in globals.css)
          background: 'var(--frost-bg)',
          backdropFilter: 'var(--frost-filter)',
          WebkitBackdropFilter: 'var(--frost-filter)',
          border: isMobile ? 'none' : '1px solid var(--border-subtle)',
          borderLeft: 'none',
          borderRadius: isMobile ? 0 : PANEL_RADIUS,
          boxShadow: 'var(--shadow-5)',
          animation: isClosing ? CLOSE_ANIMATION : OPEN_ANIMATION,
        }}
      >
        {/* Resize handle — right edge */}
        {!isMobile && (
        <Box
          onPointerDown={handleResizePointerDown}
          onMouseEnter={() => setResizeHandleHovered(true)}
          onMouseLeave={() => setResizeHandleHovered(false)}
          aria-hidden
          style={{
            position: 'absolute',
            top: 0,
            right: -2,
            width: 4,
            height: '100%',
            cursor: 'col-resize',
            touchAction: 'none',
            zIndex: 20,
          }}
        >
          <Box
            style={{
              position: 'absolute',
              top: 0,
              left: 1,
              width: 2,
              height: '100%',
              borderRadius: 1,
              transition: 'opacity var(--motion-micro) var(--motion-ease)',
              opacity: resizeHandleHovered || isResizingPanel ? 1 : 0,
              backgroundColor: 'var(--olive-8)',
            }}
          />
        </Box>
        )}
        {/* ── Header ──────────────────────────────────────────── */}
        <Flex
          align="center"
          justify="between"
          gap="2"
          style={{
            height: 'var(--space-8)',
            padding: 'var(--space-2) var(--space-3)',
            boxSizing: 'border-box',
            background: 'var(--surface-raised)',
            borderBottom: '1px solid var(--border-subtle)',
            borderTopRightRadius: isMobile ? 0 : 'var(--radius-4)',
            flexShrink: 0,
            overflow: 'visible',
          }}
        >
          {/* One line: the active filter shows in the Filter tooltip and as the checked item in its menu. */}
          <Text size="2" weight="medium" truncate style={{ color: 'var(--text-primary)', minWidth: 0 }}>
            {t('nav.inbox')}
          </Text>
          <Flex
            align="center"
            gap="1"
            data-ph-notifications-header-actions=""
            style={{ flexShrink: 0 }}
          >
            <Box style={{ display: 'inline-flex', flexShrink: 0, position: 'relative' }}>
              <Tooltip
                className={NOTIFICATIONS_PANEL_TOOLTIP_CLASS}
                content={t('notifications.markAllRead')}
                side="bottom"
              >
                <IconButton
                  variant="ghost"
                  className="touch-hit"
                  size="1"
                  color="gray"
                  disabled={unreadCount === 0 || markingAllRead}
                  aria-label={t('notifications.markAllRead')}
                  onClick={() => void onMarkAllRead()}
                  style={{
                    // Radix trims a ghost button with negative margins; without them the
                    // three buttons sit 4px apart (28px pitch), so their touch areas never
                    // reach a neighbour's centre.
                    margin: 0,
                    cursor: unreadCount === 0 || markingAllRead ? 'not-allowed' : 'pointer',
                    pointerEvents: unreadCount === 0 || markingAllRead ? 'auto' : undefined,
                  }}
                >
                  {markingAllRead ? (
                    <Spinner size={16} />
                  ) : (
                    <MaterialIcon name="done_all" size={16} color="var(--text-secondary)" />
                  )}
                </IconButton>
              </Tooltip>
            </Box>
            <NotificationFilterMenu value={listFilter} onChange={handleFilterChange} />
            <IconButton
              variant="ghost"
              className="touch-hit"
              size="1"
              color="gray"
              aria-label={t('notifications.close')}
              onClick={closePanel}
              style={{ margin: 0 }}
            >
              <MaterialIcon name="close" size={16} color="var(--text-secondary)" />
            </IconButton>
          </Flex>
        </Flex>

        {/* ── Body ────────────────────────────────────────────── */}
        <Box
          className="no-scrollbar"
          style={{
            flex: 1,
            display: 'flex',
            flexDirection: 'column',
            overflowY: 'auto',
            borderBottomRightRadius: isMobile ? 0 : 'var(--radius-4)',
          }}
        >
          {error && (
            <Text
              size="1"
              style={{
                color: 'var(--red-11)',
                padding: 'var(--space-2) var(--space-4)',
                display: 'block',
              }}
            >
              {error}
            </Text>
          )}

          {showListSkeleton ? (
            <ListSkeleton
              variant="two-line"
              glyphSize={28}
              statusLabel={t('notifications.loadingList')}
              exiting={listSkeleton.exiting}
              // The skeleton's rows inset 12px; the real rows inset 16 (--space-4), so the glyph
              // slot lines up with the row's glyph frame.
              style={{ paddingTop: 'var(--space-3)', paddingInline: 'var(--space-1)', boxSizing: 'border-box' }}
            />
          ) : displayNotifications.length === 0 ? (
            <Flex
              direction="column"
              align="center"
              justify="center"
              gap="1"
              style={{
                flex: 1,
                minHeight: 200,
                padding: 'var(--space-7) var(--space-5)',
                textAlign: 'center',
              }}
            >
              <Box style={{ marginBottom: 'var(--space-2)', lineHeight: 0 }}>
                <MaterialIcon name="inbox" size={22} color="var(--text-placeholder)" />
              </Box>
              <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
                {listFilter === 'unread'
                  ? t('notifications.emptyUnread')
                  : listFilter === 'archived'
                  ? t('notifications.emptyArchived')
                  : t('notifications.empty')}
              </Text>
              {listFilter === 'all' && (
                <Text size="2" style={{ color: 'var(--text-secondary)', maxWidth: 300 }}>
                  {t('notifications.emptyBody')}
                </Text>
              )}
            </Flex>
          ) : (
            <Flex direction="column">
              {displayNotifications.map((n) => (
                <NotificationRow
                  key={n._id}
                  notification={n}
                  onOpenLink={onOpenLink}
                  compactTime={layoutPanelWidth < PANEL_COMPACT_TIME_WIDTH}
                  pendingAction={pendingActions.get(n._id) ?? null}
                  onMarkRead={(item) => void onMarkRead(item)}
                  onMarkUnread={(item) => void onMarkUnread(item)}
                  onArchive={(item) => void onArchive(item)}
                  onUnarchive={(item) => void onUnarchive(item)}
                  onDismiss={(item) => void onDismiss(item)}
                  markReadLabel={t('notifications.markRead')}
                  markUnreadLabel={t('notifications.markUnread')}
                  archiveLabel={t('notifications.archive')}
                  unarchiveLabel={t('notifications.unarchive')}
                  dismissLabel={t('notifications.dismiss')}
                  decoration={rowExtension.decorate(n)}
                  extraAction={rowExtension.extraAction(n)}
                />
              ))}
              {hasMore && (
                <Flex justify="center" style={{ padding: 'var(--space-3) var(--space-4)' }}>
                  <Box
                    style={{
                      display: 'inline-flex',
                      border: '1px solid var(--olive-5)',
                      borderRadius: 'var(--radius-2)',
                      padding: 'var(--space-1) var(--space-3)',
                      backgroundColor: 'var(--olive-2)',
                    }}
                  >
                    <SidebarLoadMoreButton
                      onClick={() => void loadMore()}
                      loading={isLoadingMore}
                      disabled={isLoadingMore}
                      flexStyle={{ padding: 0, justifyContent: 'center', width: 'auto' }}
                    />
                  </Box>
                </Flex>
              )}
            </Flex>
          )}
        </Box>
      </Box>
    </Theme>,
    document.body,
  );
}
