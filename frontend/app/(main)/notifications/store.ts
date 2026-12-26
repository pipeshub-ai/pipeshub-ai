import { create } from 'zustand';
import { resetStoreOnSessionEnd } from '@/lib/api/session-cache';
import {
  DEFAULT_NOTIFICATION_PAGE_SIZE,
  NotificationsApi,
  type NotificationListFilter,
  type NotificationListItem,
  type NotificationListResponse,
  type NotificationStatsResponse,
} from './api';

const MAX_BACKFILL_PAGES = 5;
const MIN_VISIBLE = DEFAULT_NOTIFICATION_PAGE_SIZE;

function visibleForFilter(
  notifications: NotificationListItem[],
  filter: NotificationListFilter,
): NotificationListItem[] {
  if (filter === 'unread') {
    return notifications.filter((n) => n.status === 'unread');
  }
  if (filter === 'archived') {
    return notifications.filter((n) => n.status === 'archived');
  }
  return notifications.filter((n) => n.status !== 'archived');
}

export function getVisibleNotifications(
  notifications: NotificationListItem[],
  filter: NotificationListFilter,
): NotificationListItem[] {
  return visibleForFilter(notifications, filter);
}

function listParamsForFilter(
  filter: NotificationListFilter,
  extra?: { cursor?: string },
) {
  return {
    limit: DEFAULT_NOTIFICATION_PAGE_SIZE,
    ...(filter === 'unread' ? { status: 'unread' as const } : {}),
    ...(filter === 'archived' ? { status: 'archived' as const } : {}),
    ...extra,
  };
}

interface NotificationState {
  notifications: NotificationListItem[];
  unreadCount: number;
  readCount: number;
  archivedCount: number;
  /** What is unread is known from the server (its counts, or a page of all of it); until then 0 says nothing. */
  statsLoaded: boolean;
  cursor: string | null;
  hasMore: boolean;
  isLoadingMore: boolean;
  listFilter: NotificationListFilter;
  isPanelOpen: boolean;
  openPanel: () => void;
  closePanel: () => void;
  togglePanel: () => void;
  setListFilter: (filter: NotificationListFilter) => void;
  setInitialPage: (response: NotificationListResponse) => void;
  setStats: (stats: NotificationStatsResponse) => void;
  /** `rows` is everything the server has unread: with what came live since, that is the count. */
  setAllUnread: (rows: readonly NotificationListItem[]) => void;
  appendPage: (response: NotificationListResponse) => void;
  loadMore: () => Promise<void>;
  ensureBackfill: () => Promise<void>;
  addNotification: (item: NotificationListItem) => void;
  /** Rows found after a reconnect, newest first on top; the counts come from the server's stats instead. */
  mergeMissed: (items: readonly NotificationListItem[]) => void;
  upsertNotification: (item: NotificationListItem) => void;
  markRead: (id: string) => void;
  markUnread: (id: string) => void;
  markAllRead: () => void;
  remove: (id: string) => void;
  archive: (id: string) => void;
  unarchive: (id: string) => void;
}

function dedupeAppend(
  existing: NotificationListItem[],
  incoming: NotificationListItem[],
): NotificationListItem[] {
  const seen = new Set(existing.map((n) => n._id));
  const merged = [...existing];
  for (const item of incoming) {
    if (item._id && seen.has(item._id)) {
      const at = merged.findIndex((n) => n._id === item._id);
      if (item.context && !merged[at].context) merged[at] = { ...merged[at], context: item.context };
    } else if (item._id) {
      seen.add(item._id);
      merged.push(item);
    }
  }
  return merged;
}

export const useNotificationStore = create<NotificationState>((set, get) => ({
  notifications: [],
  unreadCount: 0,
  readCount: 0,
  archivedCount: 0,
  statsLoaded: false,
  cursor: null,
  hasMore: false,
  isLoadingMore: false,
  listFilter: 'all',
  isPanelOpen: false,
  setListFilter: (filter) => set({ listFilter: filter, hasMore: false, cursor: null }),
  openPanel: () =>
    set({ isPanelOpen: true, listFilter: 'all', hasMore: false, cursor: null }),
  closePanel: () => set({ isPanelOpen: false }),
  togglePanel: () =>
    set((s) =>
      s.isPanelOpen
        ? { isPanelOpen: false }
        : { isPanelOpen: true, listFilter: 'all', hasMore: false, cursor: null },
    ),

  setInitialPage: (response) =>
    set({
      notifications: response.notifications,
      cursor: response.cursor,
      hasMore: response.hasMore,
    }),

  setStats: (stats) =>
    set({
      unreadCount: stats.unreadCount,
      readCount: stats.readCount,
      archivedCount: stats.archivedCount,
      statsLoaded: true,
    }),

  setAllUnread: (rows) =>
    set((state) => ({
      // One read here while `rows` were on their way counts as it stands here.
      unreadCount: dedupeAppend(state.notifications, [...rows]).filter((n) => n.status === 'unread').length,
      statsLoaded: true,
    })),

  appendPage: (response) =>
    set((state) => ({
      notifications: dedupeAppend(state.notifications, response.notifications),
      cursor: response.cursor,
      hasMore: response.hasMore,
    })),

  loadMore: async () => {
    const { isLoadingMore, hasMore, cursor } = get();
    if (isLoadingMore || !hasMore || !cursor) {
      return;
    }
    set({ isLoadingMore: true });
    try {
      const response = await NotificationsApi.list(
        listParamsForFilter(get().listFilter, { cursor }),
      );
      get().appendPage(response);
    } finally {
      set({ isLoadingMore: false });
    }
  },

  ensureBackfill: async () => {
    for (let i = 0; i < MAX_BACKFILL_PAGES; i++) {
      const { listFilter, notifications, hasMore, cursor, isLoadingMore } = get();
      if (!hasMore || !cursor || isLoadingMore) break;

      const visible = visibleForFilter(notifications, listFilter);
      if (visible.length >= MIN_VISIBLE) break;

      await get().loadMore();
    }
  },

  addNotification: (item) => {
    const prev = get().notifications;
    const isDuplicate = prev.some((n) => n._id === item._id);
    const wasUnread = item.status === 'unread';
    const kept = prev.find((n) => n._id === item._id);
    const row = !item.context && kept?.context ? { ...item, context: kept.context } : item;
    const next = [row, ...prev.filter((n) => n._id !== item._id)];
    set({
      notifications: next,
      unreadCount: !isDuplicate && wasUnread ? get().unreadCount + 1 : get().unreadCount,
    });
  },

  mergeMissed: (items) => {
    const prev = get().notifications;
    const known = new Set(prev.map((n) => n._id));
    const fresh = items.filter((n) => n._id && !known.has(n._id)).slice().reverse();
    if (fresh.length > 0) set({ notifications: [...fresh, ...prev] });
  },

  upsertNotification: (item) => {
    const prev = get().notifications;
    const existing = prev.find((n) => n._id === item._id);
    const row = !item.context && existing?.context ? { ...item, context: existing.context } : item;
    const delta = existing
      ? Number(item.status === 'unread') - Number(existing.status === 'unread')
      : 0;
    set({
      notifications: [row, ...prev.filter((n) => n._id !== item._id)],
      unreadCount: Math.max(0, get().unreadCount + delta),
    });
    // A row outside the loaded pages has an unknown previous status; the server count is the truth.
    if (!existing) {
      NotificationsApi.getStats().then(get().setStats, () => {});
    }
  },

  markRead: (id) => {
    const next = get().notifications.map((n) =>
      n._id === id ? { ...n, status: 'read' as const } : n,
    );
    set({
      notifications: next,
    });
  },

  markUnread: (id) => {
    const next = get().notifications.map((n) =>
      n._id === id ? { ...n, status: 'unread' as const } : n,
    );
    set({
      notifications: next,
    });
  },

  markAllRead: () => {
    const { listFilter, notifications } = get();
    set({
      notifications: notifications.map((n) => ({ ...n, status: 'read' as const })),
      ...(listFilter === 'unread' ? { hasMore: false, cursor: null } : {}),
    });
  },

  remove: (id) => {
    const next = get().notifications.filter((n) => n._id !== id);
    set({
      notifications: next,
    });
  },

  archive: (id) => {
    const target = get().notifications.find((n) => n._id === id);
    if (!target || target.status === 'archived') return;
    set({
      notifications: get().notifications.map((n) =>
        n._id === id ? { ...n, status: 'archived' as const } : n,
      ),
      archivedCount: get().archivedCount + 1,
    });
  },

  unarchive: (id) => {
    const target = get().notifications.find((n) => n._id === id);
    if (!target || target.status !== 'archived') return;
    set({
      notifications: get().notifications.map((n) =>
        n._id === id ? { ...n, status: 'read' as const } : n,
      ),
      archivedCount: Math.max(0, get().archivedCount - 1),
      readCount: get().readCount + 1,
    });
  },
}));

resetStoreOnSessionEnd(useNotificationStore);
