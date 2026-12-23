import { forEnumeratedOrg } from '../../../libs/context/orgContext';
import type { Logger } from '../../../libs/services/logger.service';
import {
  EventType,
  type NotificationEventPayload,
} from '../service/notification.producer';
import type { NotificationEventRegistry } from './notification-event.registry';

/** Comma-separated event types to switch off at once, with no code change (for example a kind that turned noisy). */
export const DISABLED_EVENTS_ENV = 'NOTIFICATION_EVENTS_DISABLED';
/** Comma-separated event types that go live although their entry is marked `shadow` (a kind still being proven). */
export const LIVE_EVENTS_ENV = 'NOTIFICATION_EVENTS_LIVE';

/** For a send that does not go through the emitter: on, unless `NOTIFICATION_EVENTS_DISABLED` names it. */
export function eventIsLive(
  type: string,
  env: NodeJS.ProcessEnv = process.env,
): boolean {
  const listed = (name: string): boolean =>
    (env[name] ?? '').split(',').some((t) => t.trim() === type);
  return !listed(DISABLED_EVENTS_ENV);
}

export interface EmitInput {
  orgId: string;
  recipientUserIds?: string[];
  recipientRoles?: string[];
  /** What the entry's title, message, link and dedupe key are built from. */
  data?: Record<string, unknown>;
  /** Extra values the email template needs; merged into the email hint. */
  mailData?: Record<string, unknown>;
}

/** Whether the email of an event may go out for this notification. The default always allows it. */
export type MailGate = (
  event: { type: string; template: string },
  input: EmitInput,
) => boolean | Promise<boolean>;

/** Sends the email of an event that has no inbox notification, to each recipient it names. */
export type MailOnlySender = (message: {
  type: string;
  orgId: string;
  recipientUserIds?: string[];
  recipientRoles?: string[];
  dedupeKey?: string;
  redirectLink?: string;
  emailIntent: Record<string, unknown>;
}) => Promise<boolean | undefined>;

export interface NotificationPublisher {
  start(): Promise<void>;
  publishEvent(event: {
    eventType: EventType;
    timestamp: number;
    payload: NotificationEventPayload;
  }): Promise<boolean | undefined>;
}

/**
 * The one call a feature makes to notify: `emit('report.ready', { orgId, recipientUserIds, data })`. It never throws,
 * so a notification can never fail the action that caused it.
 */
export class NotificationEmitter {
  constructor(
    private readonly registry: NotificationEventRegistry,
    private readonly publisher: NotificationPublisher,
    private readonly logger: Logger,
    private readonly mailGate: MailGate = () => true,
    private readonly env: NodeJS.ProcessEnv = process.env,
    private readonly mailOnly?: MailOnlySender,
  ) {}

  /** Whether the event was handed to the broker. */
  async emit(type: string, input: EmitInput): Promise<boolean> {
    try {
      // Signing and org-scoped reads follow the bound org, and the caller may be acting on another org or on none.
      return await forEnumeratedOrg(input.orgId, 'notify', () =>
        this.send(type, input),
      );
    } catch (error) {
      this.logger.error('Failed to emit notification event', { type, error });
      return false;
    }
  }

  private async send(type: string, input: EmitInput): Promise<boolean> {
    const def = this.registry.get(type);
    if (!def) {
      this.logger.warn('Notification event is not registered', { type });
      return false;
    }
    if (def.enabled === false || this.listed(DISABLED_EVENTS_ENV).has(type)) {
      return false;
    }
    if (def.shadow === true && !this.listed(LIVE_EVENTS_ENV).has(type)) {
      this.logger.info('Notification event in shadow mode: not sent', {
        type,
        orgId: input.orgId,
        recipientCount: input.recipientUserIds?.length ?? 0,
        roles: input.recipientRoles ?? [],
        hasMail: def.mail !== undefined,
      });
      return false;
    }

    const data = input.data ?? {};
    const title = def.title(data);
    const message = def.message(data);
    let emailIntent: Record<string, unknown> | undefined;
    if (
      def.mail &&
      (await this.mailGate({ type, template: def.mail.template }, input))
    ) {
      emailIntent = {
        ...input.mailData,
        template: def.mail.template,
        title,
        message,
      };
    }

    if (def.inbox === false) {
      if (!emailIntent || !this.mailOnly) return false;
      const sent = await this.mailOnly({
        type,
        orgId: input.orgId,
        recipientUserIds: input.recipientUserIds,
        recipientRoles: input.recipientRoles,
        dedupeKey: def.dedupeKey?.(data),
        redirectLink: def.link?.(data),
        emailIntent,
      });
      return sent !== false;
    }

    await this.publisher.start();
    const published = await this.publisher.publishEvent({
      eventType: EventType.NewNotificationEvent,
      timestamp: Date.now(),
      payload: {
        orgId: input.orgId,
        type,
        recipientUserIds: input.recipientUserIds,
        recipientRoles: input.recipientRoles,
        title,
        message,
        redirectLink: def.link?.(data),
        dedupeKey: def.dedupeKey?.(data),
        ...(def.payload && { payload: def.payload(data) }),
        severity: def.severity,
        status: 'unread',
        emailIntent,
      } as unknown as NotificationEventPayload,
    });
    return published !== false;
  }

  private listed(name: string): Set<string> {
    return new Set(
      (this.env[name] ?? '')
        .split(',')
        .map((t) => t.trim())
        .filter(Boolean),
    );
  }
}
