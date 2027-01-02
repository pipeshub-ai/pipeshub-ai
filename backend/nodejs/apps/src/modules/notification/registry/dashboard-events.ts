import { minuteBucket } from './audiences';
import type { NotificationEventDefinition } from './notification-event.registry';
import { notify } from './notifier';

export const DASHBOARD_SHARED = 'dashboard.shared';
export const DASHBOARD_SHARING_STOPPED = 'dashboard.sharingStopped';

export interface DashboardEventData {
  dashboardId: string;
  /** Minute of the change, so a repeated request is one notice. */
  bucket: number;
}

const event = (
  type: string,
  title: string,
  message: string,
): NotificationEventDefinition<DashboardEventData> => ({
  type,
  severity: 'info',
  title: () => title,
  message: () => message,
  link: (d) => `/dashboards/?dashboardId=${d.dashboardId}`,
  dedupeKey: (d) => `${type}:${d.dashboardId}:${String(d.bucket)}`,
});

/**
 * No title and no name: a notice stays when the sharing has ended or the person is erased. Whoever may open the dashboard
 * reads both there.
 */
export const DASHBOARD_EVENTS: readonly NotificationEventDefinition<DashboardEventData>[] =
  [
    event(
      DASHBOARD_SHARED,
      'Dashboard shared with you',
      'You can open a dashboard that somebody shared with you. Its numbers are your own.',
    ),
    event(
      DASHBOARD_SHARING_STOPPED,
      'Sharing stopped',
      'An administrator stopped the sharing of one of your dashboards. Only you can open it now.',
    ),
  ];

/** Tells these people about one dashboard. Never throws. */
export async function notifyAboutDashboard(
  type: string,
  orgId: string,
  dashboardId: string,
  userIds: readonly string[],
): Promise<void> {
  if (userIds.length === 0) return;
  await notify(type, {
    orgId,
    recipientUserIds: [...userIds],
    data: { dashboardId, bucket: minuteBucket() },
  });
}
