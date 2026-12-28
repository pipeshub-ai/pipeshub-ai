/**
 * The parts layer's registry rows (memory v2, design 3.2 and 3.3; slice V1.1 PR 3). A part is a person's message or an
 * answer in a conversation; its text stays in the conversation store. The registry keeps one row per content
 * (`contentKey`) and, on it, the part versions that carry that content (`holders`). Scope and audience are never part of
 * any id: they belong to the holder and are read live from the conversation store, so a move between projects, a link
 * or an unlink changes no key, and a fork of the same words adds a holder to the same row.
 */
import { canonicalSha256 } from '../../../libs/utils/canonical-json';

/**
 * The one failure the parts layer parks instead of retrying: content its own code cannot turn into a registration
 * (a value canonical JSON refuses). Every other failure (a store, the broker, a race) is retried; the reconciliation
 * reads a parked conversation again.
 */
export class PartPoisonError extends Error {
  override readonly name = 'PartPoisonError';
}

export type PartKind = 'user' | 'answer';
export type PartSpeaker = 'user' | 'assistant';
/** How a range of a person's message came to be there; `unknown` where the entry point sends no paste marks. */
export type PartOrigin = 'typed' | 'pasted' | 'attached' | 'unknown';

export interface PartOriginRange {
  start: number;
  end: number;
  origin: PartOrigin;
}

/** What a content row holds besides its holders: who said it, when, and where its ranges came from. */
export interface PartContent {
  contentKey: string;
  authorId: string;
  /** The store partition the author's memory lives in: `person:<authorId>`. */
  partitionKey: string;
  speaker: PartSpeaker;
  /** When it was originally said (ms); a fork keeps it, so its copy has the same key. */
  saidAt: number;
  /** The person's zone then; null where nothing records it. */
  zone: string | null;
  origins: PartOriginRange[];
}

/** One part version carrying a content: a message of a conversation at a content revision. */
export interface PartHolder {
  sessionId: string;
  messageId: string;
  partVersionId: string;
  partKind: PartKind;
  contentRev: number;
  /** sha256 of the message's text as stored: what the reconciler compares, never (id, revision). */
  contentHash: string;
  /** Whose words: kept on the holder so a later registration keeps the author it was first given. */
  authorId: string;
  /** Memory is off for its conversation (set by memory-off only; sharing never suspends). */
  suspended: boolean;
  /** A cached copy of the holder's container, for filtering only; never trusted for serving. */
  projectId: string | null;
  agentKey: string | null;
}

export interface PartRow extends PartContent {
  orgId: string;
  /** The part version that first registered this content. */
  partVersionId: string;
  registeredAt: number;
  holders: PartHolder[];
  /** Every holder is suspended. */
  suspended: boolean;
}

export interface PartRegistration {
  part: PartContent;
  holder: PartHolder;
}

/**
 * The one hash of the parts layer (content keys, content hashes, and the block hashes CHAT's records cite): RFC 8785
 * canonical JSON, then SHA-256 (C-35). Canonical, so a value read back from MongoDB and from PostgreSQL (whose jsonb
 * reorders object keys) hashes the same.
 */
export const partHashOf = (value: unknown): string => {
  try {
    return canonicalSha256(wellFormed(value));
  } catch (error) {
    throw new PartPoisonError('a part holds a value canonical JSON refuses', {
      cause: error,
    });
  }
};

const LONE_SURROGATE =
  /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/g;

/**
 * Every string (and key) of `value` with each lone surrogate replaced by U+FFFD, as both stores' UTF-8 encoders write
 * it, and U+0000 removed, as the stores compare text (PostgreSQL cannot keep it): canonical JSON refuses a lone
 * surrogate, and one message must never stop its conversation's registration. Values that are not plain (a date, an
 * id with `toJSON`) pass as they are.
 */
const textOf = (text: string): string =>
  text.replace(LONE_SURROGATE, '\uFFFD').replaceAll('\u0000', '');

function wellFormed(value: unknown): unknown {
  if (typeof value === 'string') return textOf(value);
  if (Array.isArray(value)) return value.map(wellFormed);
  if (value === null || typeof value !== 'object') return value;
  const proto: unknown = Object.getPrototypeOf(value);
  if (proto !== Object.prototype && proto !== null) return value;
  return Object.fromEntries(
    Object.entries(value).map(([k, v]) => [textOf(k), wellFormed(v)]),
  );
}

/**
 * hash(author, speaker, original timestamp, text): no scope, no container, no conversation, so a move keeps the key and
 * a fork has the same one. Computed in Node only (design 3.13 B4).
 */
export const contentKeyOf = (input: {
  authorId: string;
  speaker: PartSpeaker;
  saidAt: number;
  text: string;
}): string =>
  partHashOf(['ck1', input.authorId, input.speaker, input.saidAt, input.text]);

/** The hash of a message's stored text: its `content` and any `parts`, which a content revision covers together. */
export const contentHashOf = (message: {
  content: string;
  parts?: unknown;
}): string =>
  partHashOf([
    'ch1',
    message.content,
    // A store reads "no parts" back as [] or as nothing: both are the same text.
    Array.isArray(message.parts) && message.parts.length > 0
      ? message.parts
      : null,
  ]);

/**
 * A part version: the message, its kind, its content revision and a prefix of its content hash. The hash is in it
 * because code rolled back to before content revisions rewrites a message without its revision, so (id, revision)
 * alone can name two texts; with the hash, a version id never names other words.
 */
export const partVersionIdOf = (
  sessionId: string,
  messageId: string,
  kind: PartKind,
  contentRev: number,
  contentHash: string,
): string =>
  `${sessionId}:${messageId}:${kind}:${contentRev}:${contentHash.slice(0, 16)}`;

export const partitionKeyOf = (authorId: string): string =>
  `person:${authorId}`;

/** The author of a `person:<authorId>` partition; null for any other key (no other kind holds parts). */
export const authorOfPartition = (partitionKey: string): string | null =>
  partitionKey.startsWith('person:') && partitionKey.length > 'person:'.length
    ? partitionKey.slice('person:'.length)
    : null;

/** What a conversation must be for its parts to be registered (design 3.2, "What is ingested"). */
export interface IngestibleSession {
  live: boolean;
  /** A durable harness conversation; classic chat ingests nothing. */
  durable: boolean;
  temporary: boolean;
  /** Started by a schedule or an event, not by a person. */
  fired: boolean;
}

export const ingestsParts = (session: IngestibleSession): boolean =>
  session.live && session.durable && !session.temporary && !session.fired;

/** The stored message fields a part is built from. */
export interface PartSource {
  messageId: string;
  messageType: string;
  content: string;
  parts?: unknown;
  createdAt?: Date | number | string;
  /** A harness row's sender. */
  senderId?: string;
  authorUserId?: string;
  requestedBy?: string;
  /** Copied from another conversation: a copy that names nobody was made before copies kept who said them. */
  copied?: boolean;
  /** Another member's turn copied into a fork: their words never enter the fork owner's memory. */
  foreignTurn?: boolean;
  /** `[PART_AUTHOR_FIELD]`: who said a turn copied into another member's fork (session-forks.ts `withPartAuthor`), or who
   * wrote a question's edited text. */
  metadata?: unknown;
}

/** The metadata key a copied turn, or a question edited by another person, keeps its author under, for the registry alone. */
export const PART_AUTHOR_FIELD = 'partAuthorId';

/**
 * The same on a row made ready for a response, which names its author to nobody: JSON leaves it out, and the reader's
 * check, which comes after, still finds it.
 */
export const PART_AUTHOR = Symbol('partAuthor');

/** Who a stored message's note names as having said it (`PART_AUTHOR_FIELD`); undefined: it names nobody. */
export const notedAuthorOf = (message: object): string | undefined => {
  const { [PART_AUTHOR]: carried } = message as { [PART_AUTHOR]?: unknown };
  if (typeof carried === 'string' && carried !== '') return carried;
  const { metadata } = message as { metadata?: unknown };
  if (typeof metadata !== 'object' || metadata === null) return undefined;
  const value: unknown =
    metadata instanceof Map
      ? metadata.get(PART_AUTHOR_FIELD)
      : (metadata as Record<string, unknown>)[PART_AUTHOR_FIELD];
  return typeof value === 'string' && value !== '' ? value : undefined;
};

/** A row read as saying that whose words it holds is not known (`asOfItsOwner`), whoever its other fields name. */
export const saysNobody = (message: object): boolean =>
  (message as { metadata?: Record<string, unknown> | null }).metadata?.[
    PART_AUTHOR_FIELD
  ] === null;

const PART_KINDS: Record<string, PartKind> = {
  user_query: 'user',
  bot_response: 'answer',
};

/** The message types that are parts; tool rows, notes, errors and digests never are. */
export const PART_MESSAGE_TYPES: readonly string[] = Object.keys(PART_KINDS);

const timeOf = (value: PartSource['createdAt']): number | null => {
  if (value === undefined) return null;
  const at =
    value instanceof Date ? value.getTime() : new Date(value).getTime();
  return Number.isFinite(at) ? at : null;
};

/**
 * The registration of one stored message, or null when it is not a part (another type, another member's copied turn,
 * no timestamp, a copy that does not say whose it is). The author is the one the row's note names (`PART_AUTHOR_FIELD`),
 * else the speaker (a harness row's sender, a question's author, an answer's requester); a row that names none keeps the
 * author it was first registered with (`state.registeredAuthor`), and only at its first registration is it the
 * conversation's owner, so an owner hand-over re-keys nothing.
 */
export function registrationOf(
  sessionId: string,
  ownerId: string,
  message: PartSource,
  state: {
    contentRev: number;
    suspended: boolean;
    projectId: string | null;
    agentKey: string | null;
    /** The author this message's holder was registered with, if it has one. */
    registeredAuthor?: string;
  },
): PartRegistration | null {
  // Own keys only: a type named like an inherited property (`constructor`) is no part.
  const kind = Object.hasOwn(PART_KINDS, message.messageType)
    ? PART_KINDS[message.messageType]
    : undefined;
  if (kind === undefined || message.foreignTurn === true) return null;
  const saidAt = timeOf(message.createdAt);
  if (saidAt === null) return null;
  const speaker: PartSpeaker = kind === 'user' ? 'user' : 'assistant';
  // A copied question's own fields can name who copied it (a card's answer does), so only its note says who spoke.
  const byFields =
    kind === 'user' && message.copied === true
      ? undefined
      : (message.senderId ??
        (kind === 'user' ? message.authorUserId : message.requestedBy));
  // The note says it first: an edited question's other fields name who asked it before the edit.
  const named = notedAuthorOf(message) ?? byFields;
  // Whose words it holds is not known, and a wrong author is worse than none: also what it was registered with goes.
  if (message.copied === true && (named === undefined || saysNobody(message)))
    return null;
  const authorId = named ?? state.registeredAuthor ?? ownerId;
  const text = message.content;
  const contentHash = contentHashOf(message);
  return {
    part: {
      contentKey: contentKeyOf({ authorId, speaker, saidAt, text }),
      authorId,
      partitionKey: partitionKeyOf(authorId),
      speaker,
      saidAt,
      zone: null,
      // No entry point sends paste marks yet: a person's ranges are `unknown`, never a claim about them.
      origins:
        kind === 'user' && text.length > 0
          ? [{ start: 0, end: text.length, origin: 'unknown' }]
          : [],
    },
    holder: {
      sessionId,
      messageId: message.messageId,
      partVersionId: partVersionIdOf(
        sessionId,
        message.messageId,
        kind,
        state.contentRev,
        contentHash,
      ),
      partKind: kind,
      contentRev: state.contentRev,
      contentHash,
      authorId,
      suspended: state.suspended,
      projectId: state.projectId,
      agentKey: state.agentKey,
    },
  };
}

/** Whether a stored holder already says what a registration says: by content hash and key, never by revision alone. */
export const holderCurrent = (
  stored: PartHolder & { contentKey: string },
  next: PartRegistration,
): boolean =>
  stored.contentKey === next.part.contentKey &&
  stored.contentHash === next.holder.contentHash &&
  stored.contentRev === next.holder.contentRev &&
  stored.suspended === next.holder.suspended &&
  stored.projectId === next.holder.projectId &&
  stored.agentKey === next.holder.agentKey;
