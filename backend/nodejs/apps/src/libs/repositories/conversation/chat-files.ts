import type { FilePutBy } from '../../../modules/enterprise_search/types/conversation.interfaces';
import type { ChatFileRef, ChatHoldingFiles } from './types';

export type { QuestionFiles } from './types';

/** The session metadata key that says whom a chat was taken over from (`transferOwners`). */
export const HANDED_OVER = 'handedOver';

/** One hand-over of a chat: whose it was, up to and including its row `seq`. */
interface HandOver {
  from: string;
  seq: number;
}

/** A file on a row (`author`: who put it there, where the row says so). */
export interface FileRow {
  sessionId: string;
  recordId: string;
  seq: number;
  author?: string | null;
  /** An answer there cites it; set, the row attaches nothing. */
  cited?: true;
}

export interface FileChat {
  sessionId: string;
  agentKey?: string | null;
  ownerId: string;
  handedOver: unknown;
}

const handOversOf = (stored: unknown): HandOver[] =>
  Array.isArray(stored) ? (stored as HandOver[]) : [];

/** Whose chat it was when its row `seq` was written. */
const ownerAt = (
  chat: Pick<FileChat, 'ownerId' | 'handedOver'>,
  seq: number,
): string =>
  handOversOf(chat.handedOver).find((h) => seq <= h.seq)?.from ?? chat.ownerId;

/** The earlier owners of sessions read with their hand-overs taken out: beside the session, so no answer carries them. */
const earlierOwners = new WeakMap<object, readonly string[]>();

/** Whose chat a session just read was before its owner's; none for a copy of it (`keepEarlierOwners`). */
export const earlierOwnersOf = (session: object): readonly string[] =>
  earlierOwners.get(session) ?? [];

/** `to`, made from `from`, still knows its earlier owners. */
export function keepEarlierOwners<T extends object>(from: object, to: T): T {
  const known = earlierOwners.get(from);
  if (known) earlierOwners.set(to, known);
  return to;
}

/**
 * A session's metadata without its hand-overs, which name earlier owners: only `chatsHolding` and `earlierOwnersOf`
 * read them.
 */
export function withoutHandOvers<T extends object>(session: T): T {
  const { metadata, ...rest } = session as T & { metadata?: unknown };
  const entries =
    metadata instanceof Map
      ? [...(metadata as Map<string, unknown>)]
      : Object.entries((metadata ?? {}) as Record<string, unknown>);
  if (!entries.some(([key]) => key === HANDED_OVER)) return session;
  const kept = entries.filter(([key]) => key !== HANDED_OVER);
  const shown: unknown = {
    ...rest,
    ...(kept.length > 0 && {
      metadata:
        metadata instanceof Map ? new Map(kept) : Object.fromEntries(kept),
    }),
  };
  const handedOver = entries.find(([key]) => key === HANDED_OVER)?.[1];
  earlierOwners.set(shown as T, [
    ...new Set(handOversOf(handedOver).map((h) => h.from)),
  ]);
  return shown as T;
}

/** What a row says of who wrote it; ids as either store reads them. */
export interface RowAuthorship {
  senderId?: unknown;
  authorUserId?: unknown;
  requestedBy?: unknown;
  /** Copied into a fork: whoever asked in the original did not put its files in this chat. */
  copied?: boolean | null;
}

/** Who a row names as its writer; null when it names no one, which makes it the chat owner's. */
export function writerOf(row: RowAuthorship): string | null {
  const id =
    row.senderId ??
    row.authorUserId ??
    (row.copied === true ? null : row.requestedBy);
  return id === undefined || id === null
    ? null
    : (id as { toString(): string }).toString();
}

/** Stored entries of `filesPutBy`; anything else says nothing. */
export const putByOf = (stored: unknown): FilePutBy[] =>
  Array.isArray(stored) ? (stored as FilePutBy[]) : [];

const recordIdsOf = (attachments: unknown): string[] =>
  Array.isArray(attachments)
    ? (attachments as Array<{ recordId: string }>).map((a) => a.recordId)
    : [];

/** Who put each file on a question there: as noted when it was put, else the question's writer, marked `assumed`. */
export function whoPutFiles(
  question: RowAuthorship & {
    seq: number;
    attachments?: unknown;
    filesPutBy?: unknown;
  },
  chat: Pick<FileChat, 'ownerId' | 'handedOver'>,
): FilePutBy[] {
  const noted = new Map(
    putByOf(question.filesPutBy).map((f) => [f.recordId, f]),
  );
  const writer = writerOf(question) ?? ownerAt(chat, question.seq);
  return [...new Set(recordIdsOf(question.attachments))].map(
    (recordId) =>
      noted.get(recordId) ?? { recordId, userId: writer, assumed: true },
  );
}

/**
 * `filesPutBy` of a question whose files an edit replaces with `next`: a file it already had keeps its entry, or none,
 * and every other is the editor's, whoever wrote the question.
 */
export function filesPutByAfterEdit(
  before: { attachments?: unknown; filesPutBy?: unknown },
  next: readonly { recordId: string }[],
  editorId: string,
): FilePutBy[] {
  const had = new Set(recordIdsOf(before.attachments));
  const noted = new Map(putByOf(before.filesPutBy).map((f) => [f.recordId, f]));
  return [...new Set(recordIdsOf(next))].flatMap((recordId) => {
    const entry = had.has(recordId)
      ? noted.get(recordId)
      : { recordId, userId: editorId };
    return entry === undefined ? [] : [entry];
  });
}

/**
 * Which of `files` each of `chats` holds for the file's own owner. A file on a row counts for whoever put it there: the
 * person the row names, else the one whose chat it was when the row was written. So a chat handed over keeps the files
 * its earlier owner put in it, and an id someone else names, the new owner included, counts for nothing. A citation
 * counts only in a chat where no message attaches the file: a copy may keep just the citation. The chat a file was made in
 * counts while it is, or was, the file owner's.
 */
export function chatsHolding(
  files: readonly ChatFileRef[],
  rows: readonly FileRow[],
  chats: readonly FileChat[],
): ChatHoldingFiles[] {
  const ownerOfFile = new Map(files.map((f) => [f.recordId, f.ownerId]));
  const rowsOf = new Map<string, FileRow[]>();
  for (const row of rows) {
    const known = rowsOf.get(row.sessionId);
    if (known) known.push(row);
    else rowsOf.set(row.sessionId, [row]);
  }
  return chats.flatMap(({ sessionId, agentKey, ownerId, handedOver }) => {
    const owners = new Set([
      ownerId,
      ...handOversOf(handedOver).map((h) => h.from),
    ]);
    const rowsHere = rowsOf.get(sessionId) ?? [];
    const attached = new Set(
      rowsHere.filter((r) => !r.cited).map((r) => r.recordId),
    );
    const recordIds = new Set([
      ...rowsHere
        .filter(
          (r) =>
            !(r.cited && attached.has(r.recordId)) &&
            ownerOfFile.get(r.recordId) ===
              (r.author ?? ownerAt({ ownerId, handedOver }, r.seq)),
        )
        .map((r) => r.recordId),
      ...files
        .filter((f) => f.conversationId === sessionId && owners.has(f.ownerId))
        .map((f) => f.recordId),
    ]);
    return recordIds.size === 0
      ? []
      : [
          {
            sessionId,
            ...(agentKey ? { agentKey } : {}),
            recordIds: [...recordIds],
          },
        ];
  });
}

/** A row that attaches a file, and its chat (none once it is gone), as read to tell whether the file is still needed. */
export interface CarryingRow extends FileRow {
  /** `author` was noted when this very file was put there (`filesPutBy`), neither assumed nor only the row's writer. */
  noted?: boolean;
  copied?: boolean | null;
  chat?: {
    ownerId: string;
    metadata?: unknown;
    /** The people it is shared with who may write in it. */
    writers: readonly string[];
  } | null;
}

/** What the rows alone do not say, read only when it decides. */
export interface CarryingLookups {
  /** Which of `userIds` a row of each of `sessionIds` names: `<session>/<user>`. */
  wroteIn(
    sessionIds: string[],
    userIds: string[],
  ): Promise<ReadonlySet<string>>;
  /** Which of `userIds` still have an account. */
  accounts(userIds: string[]): Promise<ReadonlySet<string>>;
}

/** Whether the chat's row `seq` was copied into it from another chat. */
function copiedWithChat(
  metadata: Record<string, unknown>,
  seq: number,
): boolean {
  const { forkedFromConversationId, forkedMessageCount, compareFromSeq } =
    metadata;
  if (typeof compareFromSeq === 'number') return seq < compareFromSeq;
  if (forkedFromConversationId === undefined) return false;
  return typeof forkedMessageCount !== 'number' || seq <= forkedMessageCount;
}

/** Whether a row carries a file of `ownerId`'s, as far as the row and its chat say. */
function carriesFor(
  row: CarryingRow,
  ownerId: string,
): boolean | 'names someone else' | 'names no one' {
  const { author, noted, copied, chat, seq } = row;
  if (!chat || copied === true || author === ownerId) return true;
  const metadata = (chat.metadata ?? {}) as Record<string, unknown>;
  if (copiedWithChat(metadata, seq)) return true;
  if (noted === true) return false;
  if (
    chat.ownerId === ownerId ||
    chat.writers.includes(ownerId) ||
    handOversOf(metadata[HANDED_OVER]).some((h) => h.from === ownerId)
  )
    return true;
  return author ? 'names someone else' : 'names no one';
}

/**
 * The rows that carry the file they attach: the file's owner put it there, or the row is a copy. Every doubt counts:
 * - a file whose owner `ownerOf` leaves out, and a row of a chat that is gone;
 * - a row without a note of who put the file there, or with an assumed one, in a chat its owner has written in, owned or may write in: asked
 *   again by someone else, a question of theirs reads as that person's;
 * - a row that names no one when the file's owner has no account any more: a chat taken over from them may not say so.
 */
export async function rowsCarrying(
  rows: readonly CarryingRow[],
  ownerOf: ReadonlyMap<string, string>,
  lookups: CarryingLookups,
): Promise<CarryingRow[]> {
  const judged = rows.map((row) => {
    const ownerId = ownerOf.get(row.recordId);
    return {
      row,
      ownerId: ownerId ?? '',
      carries: ownerId === undefined ? true : carriesFor(row, ownerId),
    };
  });
  const open = judged.filter((j) => typeof j.carries === 'string');
  if (open.length === 0)
    return judged.filter((j) => j.carries).map((j) => j.row);
  const wrote = await lookups.wroteIn(
    [...new Set(open.map((j) => j.row.sessionId))],
    [...new Set(open.map((j) => j.ownerId))],
  );
  const nameless = open.filter((j) => j.carries === 'names no one');
  const accounts =
    nameless.length === 0
      ? new Set<string>()
      : await lookups.accounts([...new Set(nameless.map((j) => j.ownerId))]);
  return judged
    .filter(({ row, ownerId, carries }) =>
      typeof carries === 'boolean'
        ? carries
        : wrote.has(`${row.sessionId}/${ownerId}`) ||
          (carries === 'names no one' && !accounts.has(ownerId)),
    )
    .map((j) => j.row);
}
