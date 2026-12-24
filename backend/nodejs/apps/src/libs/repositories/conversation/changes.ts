/**
 * Change rows: every repository write that changes a conversation's rows or who can read them appends one to the
 * shared outbox in the write's own transaction, so the row exists exactly when the write committed. A standalone
 * MongoDB server has no transactions: there the row follows its write and can be lost (a crash or a failed append),
 * so a reader there relies on reconciliation for a missed notification. A row is a
 * notification, not the change itself: rows of one conversation share an `orderingKey`, but the outbox orders them by
 * when they were appended (a worker's clock), which need not be the order their writes committed in. A reader re-reads
 * the conversation's current state (`currentPartVersions`) for every row and never applies a row's kind as a delta.
 */
import { withRequestIdHeader } from '../../context/request-context';
import { BrokerTopic } from '../../types/messaging.types';
import type { NewOutboxEvent } from '../outbox/types';
import type { AudienceDescriptor, ConversationChange } from './types';

export const CONVERSATION_CHANGES_TOPIC = BrokerTopic.CONVERSATION_CHANGES;

/** The `eventType` of the envelope every PipesHub topic uses (`{eventType, payload}`). */
export const CONVERSATION_CHANGED = 'conversation.changed';

/** A change of many rows is split so that no single event grows past what a broker message comfortably holds. */
export const MAX_IDS_PER_CHANGE = 500;

/** An id as the stores keep it: an ObjectId's hex in lower case, whatever case a caller named it in. */
const storedId = (id: { toString(): string } | string): string => {
  const text = String(id);
  return /^[0-9a-f]{24}$/i.test(text) ? text.toLowerCase() : text;
};

/** The outbox rows of `changes`: one per change, or more when it names more rows than one holds. */
export function changeEvents(
  changes: readonly ConversationChange[],
  now: Date = new Date(),
): NewOutboxEvent[] {
  const events: NewOutboxEvent[] = [];
  for (const named of changes) {
    // One conversation, one stream: the ids that make its ordering key are the stored ones.
    const change = {
      ...named,
      orgId: storedId(named.orgId),
      sessionId: storedId(named.sessionId),
    };
    const ids = [...new Set(named.messageIds.map(storedId))];
    for (let at = 0; at === 0 || at < ids.length; at += MAX_IDS_PER_CHANGE) {
      const payload = {
        orgId: change.orgId,
        sessionId: change.sessionId,
        kind: change.kind,
        messageIds: ids.slice(at, at + MAX_IDS_PER_CHANGE),
      };
      events.push({
        topic: CONVERSATION_CHANGES_TOPIC,
        // One partition per conversation, so its changes keep their order on the broker too.
        key: change.sessionId,
        orderingKey: `conversation:${change.orgId}:${change.sessionId}`,
        value: JSON.stringify({ eventType: CONVERSATION_CHANGED, payload }),
        // Here, not only in the outbox repository: the MongoDB writer queues these rows without going through it.
        headers: withRequestIdHeader({ eventType: CONVERSATION_CHANGED }),
        status: 'pending',
        attempts: 0,
        nextAttemptAt: now,
      });
    }
  }
  return events;
}

/** The changes of rows grouped by their conversation: one change per session. */
export function changesOfRows(
  orgId: string,
  kind: ConversationChange['kind'],
  rows: ReadonlyArray<{ sessionId: string; messageId: string }>,
): ConversationChange[] {
  const bySession = new Map<string, string[]>();
  for (const row of rows) {
    const ids = bySession.get(row.sessionId) ?? [];
    ids.push(row.messageId);
    bySession.set(row.sessionId, ids);
  }
  return [...bySession].map(([sessionId, messageIds]) => ({
    orgId,
    sessionId,
    kind,
    messageIds,
  }));
}

/** One change of each of `sessionIds`, naming no row. */
export const sessionChanges = (
  orgId: string,
  kind: ConversationChange['kind'],
  sessionIds: readonly string[],
): ConversationChange[] =>
  [...new Set(sessionIds)].map((sessionId) => ({
    orgId,
    sessionId,
    kind,
    messageIds: [],
  }));

/** The audience descriptor of a session as the store keeps it. */
export const audienceOf = (session: {
  ownerId: string;
  /** As the read checks have it: share rows count while the chat is shared; archiving an agent chat ends them. */
  isShared: boolean;
  isArchived: boolean;
  /** An agent chat by its kind, or by its agent where an older row has no kind. */
  agentChat: boolean;
  shareUserIds: readonly string[];
  shareTeamIds?: readonly string[];
  projectId: string | null;
  projectVisibility?: string | null;
}): AudienceDescriptor => {
  const shared = session.isShared && !(session.isArchived && session.agentChat);
  return {
    owner: session.ownerId,
    shareUsers: shared ? [...new Set(session.shareUserIds)].sort() : [],
    shareTeams: shared ? [...new Set(session.shareTeamIds ?? [])].sort() : [],
    ...(session.projectId !== null &&
    session.projectVisibility === 'project' &&
    !session.isArchived
      ? { openProject: session.projectId }
      : {}),
  };
};

/** Who a session is shared with and how, in a form two reads of it compare by. */
export const sharingOf = (session: {
  isShared?: boolean;
  shareLink?: string;
  /** An edition may keep team rows (`teamId`) and rows with neither; a stored row may even be null. */
  sharedWith?: ReadonlyArray<{
    userId?: { toString(): string } | null;
    teamId?: string | null;
    accessLevel?: string;
  } | null>;
}): string =>
  JSON.stringify({
    shared: session.isShared === true,
    link: Boolean(session.shareLink),
    members: (session.sharedWith ?? [])
      .map(
        (m) =>
          `${m?.userId?.toString() ?? ''}|${m?.teamId ?? ''}|${m?.accessLevel ?? ''}`,
      )
      .sort(),
  });
