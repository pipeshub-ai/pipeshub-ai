import {
  PartVersionsUnsettledError,
  type ConversationRepository,
  type HarnessSessionRow,
  type MessageDto,
  type PartVersionDto,
  type SessionStateDto,
} from '../../../libs/repositories/conversation/types';
import {
  CHAT_RECORD_TYPE,
  chatPartKindOf,
  chatRecordIdOf,
  sessionIdOfChatRecord,
  type ChatRecord,
  type ChatRecordBlock,
} from '../domain/chat-records';
import {
  contentHashOf,
  PART_MESSAGE_TYPES,
  PartPoisonError,
  partVersionIdOf,
} from '../domain/memory-parts';
import type {
  MemorySettings,
  PersonalMemoryChoice,
} from '../ports/memory-store';

/** The conversation reads a chat record is made of: no write, and nothing past the repository. */
export type ChatRecordStore = Pick<
  ConversationRepository,
  | 'findHarnessSession'
  | 'listMessages'
  | 'currentPartVersions'
  | 'currentSessionStates'
>;

/** A citation as it names a chat: `{sourceKind: chat, recordId, blockId}`. */
export interface ChatCitationRef {
  sourceKind: string;
  recordId: string;
  blockId: string;
}

export interface ResolvedChatCitation {
  record: ChatRecord;
  /** Null when the record stands but that part version is no longer current: the verifier re-locates the quote. */
  block: ChatRecordBlock | null;
}

/**
 * Whether the conversation owner's memory is on, beside the conversation's own switch (CHAT-4): the org's policy and
 * the person's own switch. Throws when either cannot be read, so an outage never reads as "no record".
 */
export interface ChatMemoryAllowance {
  allows(orgId: string, ownerId: string): Promise<boolean>;
}

/** The allowance from the org's policy (an edition binds its own; unbound, every org is personal) and the owner's switch. */
export const chatMemoryAllowance = (
  settings: MemorySettings,
  choices: Pick<PersonalMemoryChoice, 'memoryOff'> | undefined,
): ChatMemoryAllowance => ({
  async allows(orgId, ownerId) {
    if ((await settings.read(orgId)).mode === 'off') return false;
    return choices === undefined || !(await choices.memoryOff(orgId, ownerId));
  },
});

/** A chat record's id and dates: what memory's graph node holds (CHAT-3). */
export type ChatRecordHead = Pick<
  ChatRecord,
  'recordId' | 'createdAt' | 'lastActivityAt'
>;

const PAGE = 200;
/** Reads of a chat's text before giving up on one that keeps changing under them. */
const STABLE_READS = 3;

const firedBy = (metadata: unknown): boolean =>
  metadata instanceof Map
    ? metadata.get('origin') != null
    : metadata !== null &&
      typeof metadata === 'object' &&
      (metadata as Record<string, unknown>)['origin'] != null;

/** As the part registry ingests: a durable harness chat a person started. Live, temporary and memory are re-read below. */
const mayBeChatRecord = (row: HarnessSessionRow): boolean =>
  row.harnessVersion === 'durable-v1' && !firedBy(row.session.metadata);

const msOf = (value: Date | number | string | undefined): number | null => {
  if (value === undefined) return null;
  const at =
    value instanceof Date ? value.getTime() : new Date(value).getTime();
  return Number.isFinite(at) ? at : null;
};

/**
 * Resolves a chat record id to its fields and blocks over the conversation store (design 3.13). Every call reads the
 * store again, so a move, a share or a visibility change shows on the next read. Who may see the record is not
 * decided here: the audience descriptor is returned for the serve gate.
 */
export class ChatRecords {
  constructor(
    private readonly conversations: ChatRecordStore,
    private readonly allowance: ChatMemoryAllowance,
  ) {}

  /**
   * The chat record, or null when the id names none: not a chat id, another org's, deleted, temporary, memory off,
   * classic or fired. A chat whose parts are all retired, or that has none yet, is a record with no block. A store
   * that cannot be read raises: an outage is never "no record".
   */
  async resolve(orgId: string, recordId: string): Promise<ChatRecord | null> {
    const sessionId = sessionIdOfChatRecord(recordId);
    if (sessionId === null) return null;
    const row = await this.conversations.findHarnessSession(sessionId, orgId);
    // One spelling: a store may match the id in another case; the record id is the stored one only.
    if (row?.session._id !== sessionId || !mayBeChatRecord(row)) return null;
    const { blocks, omitted } = await this.readBlocks(orgId, sessionId);
    // Read last, so its state decides.
    const [state] = await this.conversations.currentSessionStates(orgId, [
      sessionId,
    ]);
    if (state === undefined || !(await this.isRecord(orgId, state))) {
      return null;
    }
    const s = row.session;
    return {
      recordId: chatRecordIdOf(sessionId),
      recordType: CHAT_RECORD_TYPE,
      sessionId,
      chatKind:
        state.sessionType === 'agent' || state.agentKey !== null
          ? 'agent'
          : 'default',
      agentKey: state.agentKey,
      projectId: state.projectId,
      projectVisibility: state.projectVisibility,
      ownerId: state.ownerId,
      audience: state.audience,
      createdAt: msOf(s.createdAt),
      lastActivityAt: s.lastActivityAt ?? null,
      rev: state.rev,
      blocks,
      omitted,
    };
  }

  /**
   * The chat record's id and dates, or null when the session is none (as `resolve`), without reading its messages: what
   * memory's graph node of it holds. A store, policy or switch that cannot be read raises.
   */
  async head(orgId: string, sessionId: string): Promise<ChatRecordHead | null> {
    const row = await this.conversations.findHarnessSession(sessionId, orgId);
    if (row?.session._id !== sessionId || !mayBeChatRecord(row)) return null;
    const [state] = await this.conversations.currentSessionStates(orgId, [
      sessionId,
    ]);
    if (state === undefined || !(await this.isRecord(orgId, state))) {
      return null;
    }
    return {
      recordId: chatRecordIdOf(sessionId),
      createdAt: msOf(row.session.createdAt),
      lastActivityAt: row.session.lastActivityAt ?? null,
    };
  }

  /** Live, not temporary, and memory on for the conversation, its owner and the org (CHAT-4). */
  private async isRecord(
    orgId: string,
    state: SessionStateDto,
  ): Promise<boolean> {
    if (!state.live || state.temporary || !state.memoryOn) {
      return false;
    }
    return this.allowance.allows(orgId, state.ownerId);
  }

  /**
   * A chat citation's record and block. The block is null when the record stands but that part version is no longer
   * current (edited, regenerated, retired): the verifier then re-locates the quote.
   */
  async resolveCitation(
    orgId: string,
    citation: ChatCitationRef,
  ): Promise<ResolvedChatCitation | null> {
    return (await this.resolveCitations(orgId, [citation]))[0] ?? null;
  }

  /** `resolveCitation` for many, in their order: each chat is read once per call, however many of its parts are cited. */
  async resolveCitations(
    orgId: string,
    citations: readonly ChatCitationRef[],
  ): Promise<Array<ResolvedChatCitation | null>> {
    const records = new Map<string, Promise<ChatRecord | null>>();
    for (const c of citations) {
      if (c.sourceKind === 'chat' && !records.has(c.recordId)) {
        records.set(c.recordId, this.resolve(orgId, c.recordId));
      }
    }
    return Promise.all(
      citations.map(async (c) => {
        const record =
          c.sourceKind === 'chat' ? await records.get(c.recordId) : null;
        if (record == null) return null;
        return {
          record,
          block: record.blocks.find((b) => b.blockId === c.blockId) ?? null,
        };
      }),
    );
  }

  /**
   * One block per current part, each id and hash from the same version: the text is read between two revision reads.
   * A part whose revision moved meanwhile, or that appeared meanwhile, is not settled: the parts are read again, and
   * one still unsettled after the last read is left out (counted), never failing the record. So is a part whose text
   * canonical JSON refuses (PR 3 parks it the same way). A part whose revision the store itself could not pin
   * (`PartVersionsUnsettledError`) is unsettled the same way; any other failed read raises.
   */
  private async readBlocks(
    orgId: string,
    sessionId: string,
  ): Promise<Pick<ChatRecord, 'blocks' | 'omitted'>> {
    // null: the store could not pin this part's revision.
    const revisionsOf = async (
      messages: readonly MessageDto[],
    ): Promise<Map<string, number | null>> => {
      let versions: PartVersionDto[];
      let unpinned: string[] = [];
      try {
        versions = await this.conversations.currentPartVersions(
          orgId,
          messages.map((m) => m._id),
        );
      } catch (error) {
        if (!(error instanceof PartVersionsUnsettledError)) throw error;
        versions = error.settled;
        unpinned = error.unsettledIds;
      }
      return new Map<string, number | null>([
        ...versions
          .filter((v) => v.sessionId === sessionId && !v.removed)
          .map((v): [string, number] => [v.messageId, v.contentRev]),
        ...unpinned.map((id): [string, null] => [id, null]),
      ]);
    };
    let before = await revisionsOf(await this.readParts(orgId, sessionId));
    for (let attempt = 1; ; attempt += 1) {
      const parts = await this.readParts(orgId, sessionId);
      const after = await revisionsOf(parts);
      // A part gone from the second read (retired, deleted) is simply no block.
      const settled = (m: MessageDto): boolean =>
        !after.has(m._id) ||
        (after.get(m._id) !== null && before.get(m._id) === after.get(m._id));
      const unsettled = parts.filter((m) => !settled(m)).length;
      if (unsettled > 0 && attempt < STABLE_READS) {
        before = after;
        continue;
      }
      const blocks: ChatRecordBlock[] = [];
      let unreadable = 0;
      for (const m of parts) {
        const kind = chatPartKindOf(m.messageType);
        const contentRev = after.get(m._id);
        if (
          !settled(m) ||
          kind === null ||
          contentRev == null ||
          m.foreignTurn === true
        ) {
          continue;
        }
        let hash: string;
        try {
          hash = contentHashOf(m);
        } catch (error) {
          if (!(error instanceof PartPoisonError)) throw error;
          unreadable += 1;
          continue;
        }
        blocks.push({
          blockId: partVersionIdOf(sessionId, m._id, kind, contentRev, hash),
          messageId: m._id,
          partKind: kind,
          contentRev,
          blockHash: hash,
        });
      }
      return { blocks, omitted: { unsettled, unreadable } };
    }
  }

  private async readParts(
    orgId: string,
    sessionId: string,
  ): Promise<MessageDto[]> {
    const all: MessageDto[] = [];
    let afterSeq: number | undefined;
    for (;;) {
      const page = await this.conversations.listMessages(sessionId, {
        orgId,
        limit: PAGE,
        messageTypes: PART_MESSAGE_TYPES,
        ...(afterSeq !== undefined ? { afterSeq } : {}),
      });
      all.push(...page.map((r) => r.dto));
      const last = page.at(-1);
      if (page.length < PAGE || last === undefined) return all;
      afterSeq = last.dto.seq;
    }
  }
}
