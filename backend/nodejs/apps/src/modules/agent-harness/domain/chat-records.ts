/**
 * A chat as a record of type `CHAT` (memory v2, design 3.13; slice CHAT-2): a harness conversation with memory on,
 * addressed by a record id, with metadata and one block per message part version, so a memory cites a chat exactly as
 * it cites a document. The conversation store is the authority; nothing is written to the shared `records` collection.
 */
import type { AudienceDescriptor } from '../../../libs/repositories/conversation/types';
import type { PartKind } from './memory-parts';

export const CHAT_RECORD_TYPE = 'CHAT';

// One-way door: citations store this id. It names the session only, so a move, share or rename keeps it; the prefix
// keeps it apart from every records key, as `live:` does for live items.
const CHAT_RECORD_ID_PREFIX = 'chat:';

export const chatRecordIdOf = (sessionId: string): string =>
  `${CHAT_RECORD_ID_PREFIX}${sessionId}`;

/** The session a chat record id names; null for anything that is not one. */
export const sessionIdOfChatRecord = (recordId: string): string | null =>
  recordId.startsWith(CHAT_RECORD_ID_PREFIX) &&
  recordId.length > CHAT_RECORD_ID_PREFIX.length
    ? recordId.slice(CHAT_RECORD_ID_PREFIX.length)
    : null;

const PART_KINDS: Record<string, PartKind> = {
  user_query: 'user',
  bot_response: 'answer',
};

/** A message type's part kind, as the part registry reads it (`PART_MESSAGE_TYPES`); null for any other row. */
export const chatPartKindOf = (messageType: string): PartKind | null =>
  PART_KINDS[messageType] ?? null;

export interface ChatRecordBlock {
  /** The part version, as the part registry names it (`memory-parts.ts::partVersionIdOf`). */
  blockId: string;
  messageId: string;
  partKind: PartKind;
  /** The message's content revision: a citation's `externalRevisionId`. */
  contentRev: number;
  /** The part's content hash (`memory-parts.ts::contentHashOf`), the registry holder's. */
  blockHash: string;
}

export interface ChatRecord {
  recordId: string;
  recordType: typeof CHAT_RECORD_TYPE;
  sessionId: string;
  chatKind: 'default' | 'agent';
  agentKey: string | null;
  projectId: string | null;
  projectVisibility: 'private' | 'project' | null;
  ownerId: string;
  /** Read live from the store on every resolve; never cached. */
  audience: AudienceDescriptor;
  createdAt: number | null;
  lastActivityAt: number | null;
  /** The session's change counter: a citation's `recordVersion`. */
  rev: number;
  blocks: ChatRecordBlock[];
  /**
   * Parts left out of `blocks` on this read: still changing after the last re-read, or holding a value canonical JSON
   * refuses. Non-zero means the block list is partial; a citation into a left-out part reads "block gone" this time.
   */
  omitted: { unsettled: number; unreadable: number };
}
