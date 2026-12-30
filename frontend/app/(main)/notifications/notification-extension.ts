import type { ReactNode } from 'react';
import type { NotificationListItem } from './api';

/** How a row shows one notification; absent fields keep the defaults. */
export interface NotificationRowDecoration {
  title?: string;
  message?: string;
  /** `null`: the row has nothing to open. Absent: the notification's own link. */
  href?: string | null;
  icon?: string;
  iconColor?: string;
  /** A second line under the title. */
  subtitle?: string;
}

/** One more action button on a row. */
export interface NotificationRowExtraAction {
  label: string;
  icon: string;
  onClick(): void;
}

export interface NotificationPanelRowsOptions {
  isPanelOpen: boolean;
  /** `false` when the row already has an action running. */
  beginRowAction(id: string): boolean;
  endRowAction(id: string): void;
  setError(message: string | null): void;
}

export interface NotificationPanelRows {
  decorate(n: NotificationListItem): NotificationRowDecoration | null;
  extraAction(n: NotificationListItem): NotificationRowExtraAction | null;
  /** Shown above the list, outside Archived: what waits on the reader (Needs you). */
  top?: ReactNode;
  /** A row `top` already stands for: left out of the list, so it shows once. */
  hidden?(n: NotificationListItem): boolean;
}

/** What else waits on the reader, for the Tasks page's Needs you tab: shown above its asks, and how many it holds. */
export interface NeedsYouExtra {
  section: ReactNode;
  count: number;
}

export interface NotificationSocketOptions {
  isHydrated: boolean;
  isAuthenticated: boolean;
  accessToken: string | null | undefined;
}

export interface NotificationExtension {
  usePanelRows(opts: NotificationPanelRowsOptions): NotificationPanelRows;
  useSocketEffects(opts: NotificationSocketOptions): void;
  /** The notification socket (re)connected. */
  onSocketConnect(): void;
  /** The server ended this session, just before the page signs out; `message` says why, in words for the person. */
  onForceLogout(message: string | undefined): void;
  /**
   * Unread notices that arrived while the socket was down, oldest first, found when it reconnected: what a live
   * push would have done for them (a pop-up, a refreshed list) is done now instead.
   */
  onMissedNotifications(rows: readonly NotificationListItem[]): void;
  /**
   * The first connect after a load or a sign-in, with the newest unread page (newest first): notices from before
   * this load, which no push reached. The extension may surface some of them; the inbox keeps all of them.
   */
  onUnreadAtStart(rows: readonly NotificationListItem[]): void;
  /**
   * The chat whose opening reads this notice, beside a plain share's: the id of the chat it is about when it only tells
   * of something there, null when it waits on the reader or is about no chat.
   */
  chatReadBy(n: NotificationListItem): string | null;
  /** The Tasks page's share of the Inbox's Needs you (`top`), so both list the same; read while the page shows. */
  useNeedsYouExtra(): NeedsYouExtra;
}

const NO_PANEL_ROWS: NotificationPanelRows = { decorate: () => null, extraAction: () => null };
const NO_NEEDS_YOU_EXTRA: NeedsYouExtra = { section: null, count: 0 };

export const defaultNotificationExtension: NotificationExtension = {
  usePanelRows: () => NO_PANEL_ROWS,
  useSocketEffects: () => {},
  onSocketConnect: () => {},
  onForceLogout: () => {},
  onMissedNotifications: () => {},
  onUnreadAtStart: () => {},
  chatReadBy: () => null,
  useNeedsYouExtra: () => NO_NEEDS_YOU_EXTRA,
};
