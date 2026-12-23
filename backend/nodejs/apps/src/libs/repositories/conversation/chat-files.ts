import type { ChatFileRef, ChatHoldingFiles } from './types';

/** The session metadata key that says whom a chat was taken over from (`transferOwners`). */
export const HANDED_OVER = 'handedOver';

/** One hand-over of a chat: whose it was, up to and including its row `seq`. */
interface HandOver {
  from: string;
  seq: number;
}

/** A row that attaches a file (`author`: who sent it, where the row says so) or cites one. */
export interface FileRow {
  sessionId: string;
  recordId: string;
  seq: number;
  author?: string | null;
}

export interface FileChat {
  sessionId: string;
  agentKey?: string | null;
  ownerId: string;
  handedOver: unknown;
}

const handOversOf = (stored: unknown): HandOver[] =>
  Array.isArray(stored) ? (stored as HandOver[]) : [];

/**
 * Which of `files` each of `chats` holds for the file's own owner. A row speaks for whoever sent it: the author it
 * names, else the person whose chat it was when it was written. So a chat handed over keeps the files its earlier owner
 * put in it, and an id someone else names, the new owner included, counts for nothing. The chat a file was made in
 * counts while it is, or was, the file owner's.
 */
export function chatsHolding(
  files: readonly ChatFileRef[],
  rows: readonly FileRow[],
  chats: readonly FileChat[],
): ChatHoldingFiles[] {
  const ownerOfFile = new Map(files.map((f) => [f.recordId, f.ownerId]));
  const rowsOf = new Map<string, FileRow[]>();
  for (const row of rows)
    rowsOf.set(row.sessionId, [...(rowsOf.get(row.sessionId) ?? []), row]);
  return chats.flatMap(({ sessionId, agentKey, ownerId, handedOver }) => {
    const handOvers = handOversOf(handedOver);
    const ownerAt = (seq: number): string =>
      handOvers.find((h) => seq <= h.seq)?.from ?? ownerId;
    const owners = new Set([ownerId, ...handOvers.map((h) => h.from)]);
    const recordIds = new Set([
      ...(rowsOf.get(sessionId) ?? [])
        .filter(
          (r) => ownerOfFile.get(r.recordId) === (r.author ?? ownerAt(r.seq)),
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
