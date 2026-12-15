import { isValidId } from '../../../libs/repositories/ids';
import type { NewNotification } from '../../../libs/repositories/notification';
import type { EmailIntent } from '../service/notification-email.port';
import { orgContextStorage } from '../../../libs/context/orgContext';

/** Fields only present on the Kafka event; not stored on per-user notification docs. */
const BROKER_ONLY_FIELDS = new Set([
  'recipientUserIds',
  'recipientRoles',
  'emailIntent',
  'audience',
  'redelivery',
]);

export interface NotificationBrokerMessage {
  orgId: string;
  type: string;
  /** A supplied id: the stored row keeps it, so the event may name only one recipient. */
  _id?: string;
  severity?: string;
  status?: string;
  originService?: string;
  title?: string;
  message?: string;
  redirectLink?: string;
  payload?: Record<string, unknown>;
  recipientUserIds?: string[];
  recipientRoles?: string[];
  /** Per recipient; the unique index is on `{assignedTo, dedupeKey}`. */
  dedupeKey?: string;
  emailIntent?: EmailIntent;
  /** How many times the consumer has put this event back on the outbox. */
  redelivery?: number;
  isDeleted?: boolean;
  /** @deprecated Legacy single-assignee events */
  assignedTo?: string | string[];
}

/**
 * The notification a consumed message carries. A producer that signs puts the whole notification under
 * `payload.notification` (the part the signature covers) and every top-level field is ignored, so a writer to the
 * broker cannot change what a signed notification says, who gets it or which org it names. A message without it is
 * the older shape (fields at the top level), read as before; `signedLegacy` is true when such a message was signed,
 * since its top-level fields are not covered. An unsigned message with its own top-level `type` is the older shape
 * even when its details happen to hold a `notification` object.
 */
export function notificationOf(raw: unknown): {
  value: unknown;
  signedLegacy: boolean;
  signedBody: boolean;
} {
  if (raw == null || typeof raw !== 'object')
    return { value: raw, signedLegacy: false, signedBody: false };
  const payload = (raw as Record<string, unknown>).payload;
  if (
    payload != null &&
    typeof payload === 'object' &&
    !Array.isArray(payload)
  ) {
    const inner = (payload as Record<string, unknown>).notification;
    const olderShape =
      currentEnvelopeOrg() === null &&
      Object.prototype.hasOwnProperty.call(raw, 'type');
    if (
      !olderShape &&
      inner != null &&
      typeof inner === 'object' &&
      !Array.isArray(inner)
    ) {
      return { value: inner, signedLegacy: false, signedBody: true };
    }
  }
  return {
    value: raw,
    signedLegacy: currentEnvelopeOrg() !== null,
    signedBody: false,
  };
}

/** The org a verified envelope bound for this delivery, or null (unsigned message, or no delivery). */
export function currentEnvelopeOrg(): string | null {
  const ctx = orgContextStorage.getStore();
  return ctx?.source === 'envelope' && ctx.orgId ? ctx.orgId : null;
}

/** The outbox re-sends a notification as JSON text, so Kafka and Redis consumers receive a string. */
function parseJsonObject(raw: string): unknown {
  try {
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

/**
 * The object a message sent as JSON text holds, else undefined. The broker's envelope check opens only an object, so
 * the consumer opens this one through that check before anything reads it: text is never read as a notification by
 * itself (`toBrokerMessage` refuses it).
 */
export function objectInText(
  raw: unknown,
): Record<string, unknown> | undefined {
  if (typeof raw !== 'string') return undefined;
  const value = parseJsonObject(raw);
  return value != null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : undefined;
}

export function toBrokerMessage(
  raw: unknown,
): NotificationBrokerMessage | null {
  if (raw == null || typeof raw !== 'object' || Array.isArray(raw)) {
    return null;
  }
  const msg = raw as Record<string, unknown>;
  const orgId = msg.orgId != null ? String(msg.orgId) : '';
  const type = typeof msg.type === 'string' ? msg.type : '';
  if (!isValidId(orgId) || !type) {
    return null;
  }
  return msg as unknown as NotificationBrokerMessage;
}

/**
 * What may be logged about a broker message that failed: identifiers only. The value itself can
 * carry text a user wrote, so it never goes to a log.
 */
export function brokerMessageLogMeta(raw: unknown): {
  type?: string;
  dedupeKey?: string;
  orgId?: string;
  invalidPaths: string[];
} {
  const value = typeof raw === 'string' ? parseJsonObject(raw) : raw;
  if (value == null || typeof value !== 'object' || Array.isArray(value)) {
    return { invalidPaths: ['value'] };
  }
  const msg = value as Record<string, unknown>;
  const text = (v: unknown): string | undefined =>
    typeof v === 'string' ? v.slice(0, 128) : undefined;
  const invalidPaths: string[] = [];
  if (!isValidId(text(msg.orgId) ?? '')) {
    invalidPaths.push('orgId');
  }
  if (typeof msg.type !== 'string' || msg.type === '') {
    invalidPaths.push('type');
  }
  return {
    type: text(msg.type),
    dedupeKey: text(msg.dedupeKey),
    orgId: text(msg.orgId),
    invalidPaths,
  };
}

/**
 * Extracts user ids from the legacy `assignedTo` field on a broker event.
 * Returns an empty array when the field is absent.
 */
export function getLegacyAssignedToUserIds(
  event: NotificationBrokerMessage,
): string[] {
  if (!event.assignedTo) return [];
  const raw = Array.isArray(event.assignedTo)
    ? event.assignedTo
    : [event.assignedTo];
  return raw.filter((id) => isValidId(id)).map((id) => String(id));
}

export function buildNotificationDocForUser(
  event: NotificationBrokerMessage,
  assignedTo: string,
): NewNotification {
  const doc: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(event)) {
    if (!BROKER_ONLY_FIELDS.has(key)) {
      doc[key] = value;
    }
  }
  doc.orgId = String(event.orgId);
  doc.assignedTo = assignedTo;
  doc.status = doc.status ?? 'unread';
  doc.isDeleted = false;
  return doc as NewNotification;
}
