import type { FilePutBy } from '../../../modules/enterprise_search/types/conversation.interfaces';
import type { ChatFileRef, ChatHoldingFiles, QuestionFiles } from './types';
import {
  notedAuthorOf,
  PART_AUTHOR_FIELD,
} from '../../../modules/agent-harness/domain/memory-parts';

export type { QuestionFiles } from './types';

/** The session metadata key that says whom a chat was taken over from (`transferOwners`). */
export const HANDED_OVER = 'handedOver';

/** One hand-over of a chat: whose it was, up to and including its row `seq`. */
interface HandOver {
  from: string;
  seq: number;
  /** Filled in later, not kept when it happened: it says whose a row is, and gives nobody a file. Any value counts. */
  filled?: unknown;
}

/** A file on a row (`author`: who put it there, where the row says so). */
export interface FileRow {
  sessionId: string;
  recordId: string;
  seq: number;
  author?: string | null;
  /** An answer there cites it; set, the row attaches nothing. */
  cited?: true;
  /** `author` was noted when this very file was put there (`filesPutBy`), neither assumed nor only the row's writer. */
  noted?: boolean;
  /** What is noted of it was filled in later, from whose the row was. */
  assumed?: boolean;
  copied?: boolean | null;
}

export interface FileChat {
  sessionId: string;
  agentKey?: string | null;
  ownerId: string;
  handedOver: unknown;
  /** Its session's metadata, which says how much of it was copied from another chat (`copiedWithChat`). */
  metadata?: unknown;
}

/** What tells whose a chat was at each of its rows. */
export type HandedChat = Pick<FileChat, 'ownerId' | 'handedOver'>;

const handOversOf = (stored: unknown): HandOver[] =>
  Array.isArray(stored) ? (stored as HandOver[]) : [];

/** The hand-overs by which files are given: those kept when they happened. */
const givingFiles = (stored: unknown): HandOver[] =>
  handOversOf(stored).filter((h) => !('filled' in h));

/** Whose chat it was when its row `seq` was written. */
const ownerAt = (chat: HandedChat, seq: number): string =>
  handOversOf(chat.handedOver).find((h) => seq <= h.seq)?.from ?? chat.ownerId;

/** The earlier owners of sessions read with their hand-overs taken out: beside the session, so no answer carries them. */
const earlierOwners = new WeakMap<
  object,
  { all: readonly string[]; givingFiles: readonly string[] }
>();

/** Whose chat a session just read was before its owner's; none for a copy of it (`keepEarlierOwners`). */
export const earlierOwnersOf = (session: object): readonly string[] =>
  earlierOwners.get(session)?.all ?? [];

/** Those of `earlierOwnersOf` whose files in the chat are given to its readers. */
export const earlierFileOwnersOf = (session: object): readonly string[] =>
  earlierOwners.get(session)?.givingFiles ?? [];

/** `to`, made from `from`, still knows its earlier owners. */
export function keepEarlierOwners<T extends object>(from: object, to: T): T {
  const known = earlierOwners.get(from);
  if (known) earlierOwners.set(to, known);
  return to;
}

/**
 * A session's metadata without its hand-overs, which name earlier owners: only `chatsHolding`, `asOfItsOwner` and
 * `earlierOwnersOf` read them.
 */
export function stripHandOvers<T extends object>(session: T): T {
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
  const owners = (of: HandOver[]): string[] => [
    ...new Set(of.map((h) => h.from)),
  ];
  earlierOwners.set(shown as T, {
    all: owners(handOversOf(handedOver)),
    givingFiles: owners(givingFiles(handedOver)),
  });
  return shown as T;
}

/**
 * Why runs failed, as a chat that was handed over keeps it for its owner: the errors of their own runs, and the reason
 * while the newest error is theirs and says the same. Any other error stays on its message.
 */
export function ownersFailures<E extends object, R>(
  ownerId: unknown,
  errors: readonly E[],
  failReason: R,
): { errors: E[]; failReason: R | undefined } {
  const theirs = (entry: E | undefined): boolean => {
    const by = (entry as { requestedBy?: unknown } | undefined)?.requestedBy;
    return by != null && ownerId != null && idText(by) === idText(ownerId);
  };
  const newest = errors.at(-1);
  return {
    errors: errors.filter(theirs),
    failReason:
      theirs(newest) && (newest as { message?: unknown }).message === failReason
        ? failReason
        : undefined,
  };
}

/** `stripHandOvers`, and of a chat that was handed over only its owner's own failures (`ownersFailures`). */
export function withoutHandOvers<T extends object>(session: T): T {
  const shown = stripHandOvers(session);
  if (shown === session) return session;
  const { conversationErrors, failReason, ...rest } = shown as T & {
    userId?: unknown;
    initiator?: unknown;
    conversationErrors?: object[];
    failReason?: unknown;
  };
  const kept = ownersFailures(
    // A hand-over changes both; a read may leave out the first.
    rest.userId ?? rest.initiator,
    conversationErrors ?? [],
    failReason,
  );
  return keepEarlierOwners(shown, {
    ...rest,
    ...(conversationErrors !== undefined && {
      conversationErrors: kept.errors,
    }),
    ...(kept.failReason !== undefined && { failReason: kept.failReason }),
  } as unknown as T);
}

/** Whether a chat just read was ever anyone else's than `ownerId`'s: some of its turns may be theirs. */
export const wasEverAnothers = (session: object, ownerId: string): boolean =>
  earlierOwnersOf(session).some((owner) => owner !== ownerId);

/** Whether a chat just read was somebody else's before it was `ownerId`'s: what it kept from then is not `ownerId`'s. */
export const wasFirstAnothers = (session: object, ownerId: string): boolean => {
  const [first] = earlierOwnersOf(session);
  return first !== undefined && first !== ownerId;
};

const idText = (id: unknown): string =>
  (id as { toString(): string }).toString();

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
  return id === undefined || id === null ? null : idText(id);
}

/** An id as a string: an ObjectId, a string, or undefined. */
export const idOf = (value: unknown): string | undefined => {
  if (value === null || value === undefined) return undefined;
  if (typeof value === 'string') return value === '' ? undefined : value;
  if (typeof value === 'object' && 'toString' in value) {
    const text = (value as { toString(): string }).toString();
    return text === '' || text === '[object Object]' ? undefined : text;
  }
  return undefined;
};

export const SHARED_ANSWER = 'shared_answer';

/**
 * Who a row is: the person who wrote a question or note, or who asked for an answer, card or error. A row that names
 * neither is its sender's (a collaborator's turn as the harness stores it), else the chat owner's.
 */
export const rowAuthorOf = (
  row: RowAuthorship & { messageType?: unknown },
  ownerId: string | undefined,
): string | undefined => {
  const by =
    row.messageType === 'user_query' ||
    row.messageType === 'note' ||
    row.messageType === SHARED_ANSWER
      ? (idOf(row.authorUserId) ?? idOf(row.requestedBy))
      : idOf(row.requestedBy);
  return by ?? idOf(row.senderId) ?? ownerId;
};

/**
 * `row` of a chat that was handed over, naming who wrote it as the readers of a row ask for it (`requestedBy`, and
 * `authorUserId` of a question or note): a row that names no one is the one's whose chat it was when it was written.
 * What is stored stays as it is. A row of the present owner stays as it is too, and so does every row of a chat that
 * was never handed over. `withSender`: such a row also names its writer as its sender, as a turn's history reads it.
 *
 * A row copied in from another chat that notes nobody as who said it is that person's to read, but whose words it holds
 * is not known: its note reads null, so a copy of it credits nobody (`saysNobody`).
 */
export function asOfItsOwner<T extends object>(
  row: T,
  chat: HandedChat | undefined,
  withSender = false,
): T {
  const { seq, messageType, ...by } = row as RowAuthorship & {
    seq?: unknown;
    messageType?: unknown;
  };
  if (
    chat === undefined ||
    typeof seq !== 'number' ||
    handOversOf(chat.handedOver).length === 0
  )
    return row;
  const writer = writerOf(by) ?? ownerAt(chat, seq);
  if (writer === chat.ownerId) return row;
  const written = messageType === 'user_query' || messageType === 'note';
  return {
    ...row,
    ...(by.authorUserId == null &&
      by.requestedBy == null && {
        requestedBy: writer,
        ...(written && { authorUserId: writer }),
      }),
    ...(withSender && by.senderId == null && { senderId: writer }),
    ...(by.copied === true &&
      notedAuthorOf(row) === undefined && {
        metadata: {
          ...(row as { metadata?: object | null }).metadata,
          [PART_AUTHOR_FIELD]: null,
        },
      }),
  };
}

/** Each stretch of a chat's rows, after `after` up to `upTo` (the last has no end), with whose chat it was then. */
export const ownerStretches = (
  chat: HandedChat,
): Array<{ ownerId: string; after: number; upTo?: number }> => {
  const handOvers = handOversOf(chat.handedOver);
  return [
    ...handOvers.map((h, i) => ({
      ownerId: h.from,
      after: handOvers[i - 1]?.seq ?? -1,
      upTo: h.seq,
    })),
    { ownerId: chat.ownerId, after: handOvers.at(-1)?.seq ?? -1 },
  ];
};

/** Each stretch of a chat's rows, after `after` up to `upTo`, that was written while it was not its present owner's. */
export const placesOfOthers = (
  chat: HandedChat,
): Array<{ after: number; upTo: number }> =>
  handOversOf(chat.handedOver).flatMap((h, i, all) =>
    h.from === chat.ownerId
      ? []
      : [{ after: all[i - 1]?.seq ?? -1, upTo: h.seq }],
  );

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
  chat: HandedChat,
): FilePutBy[] {
  const noted = new Map(
    putByOf(question.filesPutBy).map((f) => [f.recordId, f]),
  );
  const writer =
    writerOf(question) ??
    ownerAt(
      { ...chat, handedOver: givingFiles(chat.handedOver) },
      question.seq,
    );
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

/** A stored question as an edit of it finds it. */
export type EditedQuestion = RowAuthorship & {
  seq: number;
  attachments?: unknown;
  filesPutBy?: unknown;
};

/**
 * What an edit changes beside a question's text. `becomes`: `writerId` wrote the new words, so somebody else's question
 * in a chat that was handed over is theirs from now on; what it already had keeps who put it there. `filesPutBy`:
 * undefined when the edit leaves it as it is stored.
 */
export function questionAfterEdit(
  before: EditedQuestion,
  chat: HandedChat | undefined,
  files: QuestionFiles | undefined,
  writerId: string | undefined,
): { becomes: boolean; filesPutBy?: readonly FilePutBy[] } {
  const becomes =
    chat !== undefined &&
    writerId !== undefined &&
    handOversOf(chat.handedOver).length > 0 &&
    (writerOf(before) ?? ownerAt(chat, before.seq)) !== writerId;
  const putBefore = becomes ? whoPutFiles(before, chat) : undefined;
  if (files === undefined)
    return { becomes, ...(putBefore && { filesPutBy: putBefore }) };
  return {
    becomes,
    filesPutBy:
      typeof files.putBy === 'string'
        ? filesPutByAfterEdit(
            { ...before, ...(putBefore && { filesPutBy: putBefore }) },
            files.attachments,
            files.putBy,
          )
        : files.putBy,
  };
}

/**
 * Which of `files` each of `chats` holds for the file's own owner. A file on a row counts for whoever put it there: the
 * person the row names, else the one whose chat it was when the row was written. So a chat handed over keeps the files
 * its earlier owner put in it, and an id someone else names, the new owner included, counts for nothing. A citation
 * counts only in a chat where no message attaches the file: a copy may keep just the citation. The chat a file was made in
 * counts while it is, or was, the file owner's. A hand-over filled in later is not looked at.
 *
 * `attached`: those its owner attached to this very chat, as a note made then or the row's own writer says. A row that
 * names nobody, one copied into the chat and a note filled in later do not say who put a file there, so none counts.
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
  return chats.flatMap(({ sessionId, agentKey, ownerId, ...chat }) => {
    const metadata = (chat.metadata ?? {}) as Record<string, unknown>;
    const handedOver = givingFiles(chat.handedOver);
    const owners = new Set([ownerId, ...handedOver.map((h) => h.from)]);
    const rowsHere = rowsOf.get(sessionId) ?? [];
    const attached = new Set(
      rowsHere.filter((r) => !r.cited).map((r) => r.recordId),
    );
    const ofTheirOwners = rowsHere.filter(
      (r) =>
        !(r.cited && attached.has(r.recordId)) &&
        ownerOfFile.get(r.recordId) ===
          (r.author ?? ownerAt({ ownerId, handedOver }, r.seq)),
    );
    const byOwner = new Set(
      ofTheirOwners
        .filter(
          (r) =>
            !r.cited &&
            (r.noted === true ||
              (r.author != null &&
                r.assumed !== true &&
                r.copied !== true &&
                !copiedWithChat(metadata, r.seq))),
        )
        .map((r) => r.recordId),
    );
    const recordIds = new Set([
      ...ofTheirOwners.map((r) => r.recordId),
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
            attached: [...recordIds].filter((id) => byOwner.has(id)),
          },
        ];
  });
}

/** A row that attaches a file, and its chat (none once it is gone), as read to tell whether the file is still needed. */
export interface CarryingRow extends FileRow {
  chat?: { metadata?: unknown } | null;
}

/** `recordId` on a stored row that attaches it, with who put it there and whether that was noted. */
export function attachingRow(
  row: RowAuthorship & { seq: number; filesPutBy?: unknown },
  sessionId: string,
  recordId: string,
): FileRow {
  const putBy = putByOf(row.filesPutBy).find((f) => f.recordId === recordId);
  return {
    sessionId,
    recordId,
    seq: row.seq,
    author: putBy?.userId ?? writerOf(row),
    noted: putBy !== undefined && putBy.assumed !== true,
    assumed: putBy?.assumed === true,
    copied: row.copied,
  };
}

/** `attachingRow` with its chat. */
export const carryingRow = (
  row: Parameters<typeof attachingRow>[0],
  sessionId: string,
  recordId: string,
  chat: CarryingRow['chat'],
): CarryingRow => ({ ...attachingRow(row, sessionId, recordId), chat });

/** Whether the chat's row `seq` was copied into it from another chat. */
export function copiedWithChat(
  metadata: Record<string, unknown>,
  seq: number,
): boolean {
  const { forkedFromConversationId, forkedMessageCount, compareFromSeq } =
    metadata;
  if (typeof compareFromSeq === 'number') return seq < compareFromSeq;
  if (forkedFromConversationId === undefined) return false;
  return typeof forkedMessageCount !== 'number' || seq <= forkedMessageCount;
}

/**
 * The rows that carry the file they attach. Every one does, unless a note made when the file was put there says it was
 * someone other than the file's owner (`ownerOf`), and the row is no copy. The row's own writer decides nothing: an
 * older row can name the wrong person or no one, after an edit, a question asked again or a chat that changed hands.
 */
export const rowsCarrying = (
  rows: readonly CarryingRow[],
  ownerOf: ReadonlyMap<string, string>,
): CarryingRow[] =>
  rows.filter(({ recordId, author, noted, copied, chat, seq }) => {
    const ownerId = ownerOf.get(recordId);
    return (
      ownerId === undefined ||
      noted !== true ||
      author === ownerId ||
      copied === true ||
      !chat ||
      copiedWithChat((chat.metadata ?? {}) as Record<string, unknown>, seq)
    );
  });
