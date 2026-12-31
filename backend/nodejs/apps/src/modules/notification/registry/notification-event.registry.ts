export type NotificationSeverity =
  'info' | 'warning' | 'error' | 'critical' | 'success';

/**
 * One kind of notification. Everything that decides who is told, how and with what words lives here, so adding,
 * removing or moving a kind between the inbox and email is a change to this entry and to no caller.
 */
export interface NotificationEventDefinition<D = Record<string, unknown>> {
  /** The notification `type` that is stored and sent, a short dotted token such as `report.ready`. */
  readonly type: string;
  readonly severity: NotificationSeverity;
  readonly title: (data: D) => string;
  readonly message: (data: D) => string;
  /** App-relative path the notification opens. */
  readonly link?: (data: D) => string | undefined;
  /** What is stored with the notification, such as the id of the source it is about. */
  readonly payload?: (data: D) => Record<string, unknown>;
  /** One notification per recipient and key; without it every emit is stored. */
  readonly dedupeKey?: (data: D) => string | undefined;
  /** An email goes with the notification, built from this template by the email dispatcher. */
  readonly mail?: { readonly template: string };
  /**
   * `false`: only the email goes, with no inbox notification. The email then travels through the emitter's mail-only
   * sender; where none is wired the event is not sent at all.
   */
  readonly inbox?: boolean;
  /**
   * `true`: a kind still being proven is decided and logged but nothing is sent, until it is switched live with
   * `NOTIFICATION_EVENTS_LIVE=<type>` (no code change). Kinds are live by default: leave this unset.
   */
  readonly shadow?: boolean;
  /** `false` turns the kind off without removing it. */
  readonly enabled?: boolean;
}

export class NotificationEventRegistry {
  private readonly entries = new Map<string, NotificationEventDefinition>();

  register<D>(definition: NotificationEventDefinition<D>): this {
    if (this.entries.has(definition.type)) {
      throw new Error(
        `Notification event already registered: ${definition.type}`,
      );
    }
    this.entries.set(
      definition.type,
      definition as unknown as NotificationEventDefinition,
    );
    return this;
  }

  get(type: string): NotificationEventDefinition | undefined {
    return this.entries.get(type);
  }

  list(): NotificationEventDefinition[] {
    return [...this.entries.values()];
  }
}
