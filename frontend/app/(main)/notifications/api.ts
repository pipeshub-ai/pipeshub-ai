import { apiClient } from '@/lib/api';

export type NotificationSeverity = 'info' | 'warning' | 'error' | 'critical' | 'success';

export type NotificationStatus = 'read' | 'unread' | 'archived';

export type NotificationOriginService =
  | 'Connector Service'
  | 'Indexing Service'
  | 'AI Service'
  | 'External Service';

/** Matches the Mongo/API notification document shape (.lean() / websocket). */
export interface NotificationListItem {
  _id: string;
  orgId?: string;
  type: string;
  title?: string;
  message?: string;
  redirectLink?: string;
  severity?: NotificationSeverity;
  status: NotificationStatus;
  originService?: NotificationOriginService;
  assignedTo?: string;
  payload?: Record<string, unknown>;
  /** Resolved by the list endpoint after a read check; absent on websocket rows and when unresolved. */
  context?: { chatTitle?: string; actorName?: string };
  isDeleted?: boolean;
  createdAt?: string;
  updatedAt?: string;
}

export interface NotificationListResponse {
  notifications: NotificationListItem[];
  cursor: string | null;
  hasMore: boolean;
}

export interface NotificationStatsResponse {
  unreadCount: number;
  readCount: number;
  archivedCount: number;
}

export type NotificationListFilter = 'all' | 'unread' | 'archived';

export interface NotificationListParams {
  limit?: number;
  cursor?: string;
  /** When `'unread'`, only unread notifications are returned. When `'archived'`, only archived. Omit for all. */
  status?: 'unread' | 'archived';
}

export const DEFAULT_NOTIFICATION_PAGE_SIZE = 20;

/** For a read the person did not ask for: it says nothing when it fails. */
export interface NotificationRequestOptions {
  suppressErrorToast?: boolean;
}

export const NotificationsApi = {
  async list(params: NotificationListParams = {}, options?: NotificationRequestOptions): Promise<NotificationListResponse> {
    const limit = params.limit ?? DEFAULT_NOTIFICATION_PAGE_SIZE;
    const searchParams = new URLSearchParams({ limit: String(limit) });
    if (params.cursor) {
      searchParams.set('cursor', params.cursor);
    }
    if (params.status === 'unread') {
      searchParams.set('status', 'unread');
    } else if (params.status === 'archived') {
      searchParams.set('status', 'archived');
    }
    const { data } = await apiClient.get<NotificationListResponse>(
      `/api/v1/notifications?${searchParams.toString()}`,
      options,
    );
    return {
      notifications: data.notifications ?? [],
      cursor: data.cursor ?? null,
      hasMore: data.hasMore ?? false,
    };
  },

  async markAllRead(): Promise<{ success: boolean; modifiedCount: number }> {
    const { data } = await apiClient.patch<{ success: boolean; modifiedCount: number }>(
      '/api/v1/notifications/read-all',
    );
    return {
      success: data.success ?? true,
      modifiedCount: data.modifiedCount ?? 0,
    };
  },

  async markRead(id: string, options?: NotificationRequestOptions): Promise<NotificationListItem> {
    const { data } = await apiClient.patch<{ notification: NotificationListItem }>(
      `/api/v1/notifications/${encodeURIComponent(id)}/read`,
      undefined,
      options,
    );
    return data.notification;
  },

  async markUnread(id: string): Promise<NotificationListItem> {
    const { data } = await apiClient.patch<{ notification: NotificationListItem }>(
      `/api/v1/notifications/${encodeURIComponent(id)}/unread`,
    );
    return data.notification;
  },

  async archive(id: string): Promise<NotificationListItem> {
    const { data } = await apiClient.patch<{ notification: NotificationListItem }>(
      `/api/v1/notifications/${encodeURIComponent(id)}/archive`,
    );
    return data.notification;
  },

  async unarchive(id: string): Promise<NotificationListItem> {
    const { data } = await apiClient.patch<{ notification: NotificationListItem }>(
      `/api/v1/notifications/${encodeURIComponent(id)}/unarchive`,
    );
    return data.notification;
  },

  async remove(id: string): Promise<void> {
    await apiClient.delete(`/api/v1/notifications/${encodeURIComponent(id)}`);
  },

  async getStats(options?: NotificationRequestOptions): Promise<NotificationStatsResponse> {
    const { data } = await apiClient.get<NotificationStatsResponse>(
      '/api/v1/notifications/stats',
      options,
    );
    return {
      unreadCount: data.unreadCount ?? 0,
      readCount: data.readCount ?? 0,
      archivedCount: data.archivedCount ?? 0,
    };
  },
};
