import type { NotificationEventDefinition } from './notification-event.registry';
import { minuteBucket } from './audiences';
import { notify } from './notifier';
import { CHAT_NOTICES, chatNotice } from '../../../libs/utils/shown-notice';

export const COLLECTION_SHARED = 'collection.shared';
export const COLLECTION_ACCESS_CHANGED = 'collection.accessChanged';
export const COLLECTION_ACCESS_REMOVED = 'collection.accessRemoved';
export const COLLECTION_DELETED = 'collection.deleted';
export const AGENT_DELETED = 'agent.deleted';
export const TEAM_MEMBER_ADDED = 'team.memberAdded';
export const TEAM_MEMBER_REMOVED = 'team.memberRemoved';
export const TEAM_ROLE_CHANGED = 'team.roleChanged';
export const TEAM_DELETED = 'team.deleted';
export const SHARED_CHAT_EMAIL = 'sharedChat.email';
export const SHARED_CHAT_ACCESS_REMOVED = 'sharedChat.accessRemoved';
export const SHARED_CHAT_ARCHIVED = 'sharedChat.archived';
export const SHARED_CHAT_UNARCHIVED = 'sharedChat.unarchived';
export const SHARED_CHAT_DELETED = 'sharedChat.deleted';
export const SEARCH_SHARED = 'search.shared';
export const SEARCH_UNSHARED = 'search.unshared';

export interface AccessEventData {
  /** The collection, team or saved search the access is to. */
  subjectId: string;
  /** Empty where the request does not carry the name. */
  name?: string;
  /** Where the row, or an email's button, opens. */
  link?: string;
  bucket: number;
}

const key = (type: string) => (d: AccessEventData) =>
  `${type}:${d.subjectId}:${d.bucket}`;
const named = (d: AccessEventData, kind: string): string =>
  d.name ? `the ${kind} "${d.name}"` : `a ${kind}`;

/** A sentence that names a chat, or `unnamed` where the request does not carry the name. */
const chatSentence =
  (sentence: readonly [string, string], unnamed: string) =>
  (d: AccessEventData): string =>
    d.name ? chatNotice(sentence, d.name) : unnamed;

const event = (
  type: string,
  title: string,
  message: (d: AccessEventData) => string,
  mail = false,
): NotificationEventDefinition<AccessEventData> => ({
  type,
  severity: 'info',
  title: () => title,
  message,
  link: (d) => d.link,
  dedupeKey: key(type),
  // By it, a token with a knowledge limit is given only the notices of the collections it names.
  ...(type.startsWith('collection.') && {
    payload: (d: AccessEventData) => ({ connectorId: d.subjectId }),
  }),
  ...(mail ? { mail: { template: type } } : {}),
});

export const ACCESS_EVENTS: readonly NotificationEventDefinition<AccessEventData>[] =
  [
    event(
      COLLECTION_SHARED,
      'A collection was shared with you',
      (d) => `You were given access to ${named(d, 'collection')}.`,
      true,
    ),
    event(
      COLLECTION_ACCESS_CHANGED,
      'Your collection access changed',
      (d) => `Your role on ${named(d, 'collection')} changed.`,
    ),
    event(
      COLLECTION_ACCESS_REMOVED,
      'Collection access removed',
      (d) =>
        `Access to ${named(d, 'collection')} was removed for you or a team you are in.`,
    ),
    event(
      COLLECTION_DELETED,
      'A collection was deleted',
      (d) =>
        `${d.name ? `The collection "${d.name}"` : 'A collection'} you could open was deleted.`,
      true,
    ),
    event(
      AGENT_DELETED,
      'An agent was deleted',
      (d) =>
        `${d.name ? `The agent "${d.name}"` : 'An agent'} shared with you was deleted.`,
      true,
    ),
    event(
      TEAM_MEMBER_ADDED,
      'You were added to a team',
      (d) => `You were added to ${named(d, 'team')}.`,
    ),
    event(
      TEAM_MEMBER_REMOVED,
      'You were removed from a team',
      (d) => `You were removed from ${named(d, 'team')}.`,
    ),
    event(
      TEAM_ROLE_CHANGED,
      'Your team role changed',
      (d) => `Your role in ${named(d, 'team')} changed.`,
    ),
    event(
      TEAM_DELETED,
      'A team was deleted',
      (d) =>
        `${d.name ? `The team "${d.name}"` : 'A team'} you were in was deleted.`,
    ),
    // The inbox row of a chat share is written where the share is; this adds only the email.
    {
      ...event(
        SHARED_CHAT_EMAIL,
        'A chat was shared with you',
        chatSentence(CHAT_NOTICES.openedShared, 'You can now open a chat.'),
        true,
      ),
      inbox: false,
    },
    event(
      SHARED_CHAT_ACCESS_REMOVED,
      'Chat access removed',
      chatSentence(CHAT_NOTICES.removed, 'Your access to a chat was removed.'),
    ),
    event(
      SHARED_CHAT_ARCHIVED,
      'A shared chat was archived',
      chatSentence(CHAT_NOTICES.archived, 'The owner archived a chat.'),
    ),
    event(
      SHARED_CHAT_UNARCHIVED,
      'A shared chat was restored',
      chatSentence(CHAT_NOTICES.restored, 'The owner restored a chat.'),
    ),
    event(
      SHARED_CHAT_DELETED,
      'A shared chat was deleted',
      chatSentence(CHAT_NOTICES.deleted, 'A shared chat was deleted.'),
    ),
    event(
      SEARCH_SHARED,
      'A saved search was shared with you',
      () => 'A colleague shared a saved search with you.',
    ),
    event(
      SEARCH_UNSHARED,
      'Saved search access removed',
      () => 'Your access to a saved search was removed.',
    ),
  ];

/**
 * Tells these users about a change in what they can reach, except the person who made it. Ids come from request
 * bodies, so anything that is not a string is dropped. Never throws.
 */
export function notifyAccess(
  type: string,
  orgId: unknown,
  userIds: unknown,
  actorId: unknown,
  // One bucket for every call about the same change, so a person told twice gets one notice.
  data: Omit<AccessEventData, 'bucket'> & { bucket?: number },
): void {
  if (!orgId || !Array.isArray(userIds)) return;
  const recipients = [...new Set(userIds)].filter(
    (id): id is string =>
      typeof id === 'string' && id !== '' && id !== String(actorId),
  );
  if (recipients.length === 0) return;
  void notify(type, {
    orgId: orgId as string,
    recipientUserIds: recipients,
    data: { ...data, bucket: data.bucket ?? minuteBucket() },
  });
}
