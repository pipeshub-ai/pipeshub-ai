import type { ConversationRepository } from '../../../../libs/repositories/conversation/types';
import type { ChatNode, ChatNodes } from '../../ports/chat-nodes';
import { chatRecordIdOf } from '../../domain/chat-records';
import {
  ChatRecords,
  type ChatMemoryAllowance,
  type ChatRecordStore,
} from '../chat-records';

const PAGE = 100;
/** Nodes per call to the graph: the connectors route takes at most 500 of each. */
const BATCH = 500;
const NODE_PAGE = 1000;

export type ChatNodeStore = ChatRecordStore &
  Pick<ConversationRepository, 'listSessionIdsAfter'>;

export interface ChatNodeReport {
  put: number;
  removed: number;
}

const chunks = <T>(items: readonly T[]): T[][] =>
  Array.from({ length: Math.ceil(items.length / BATCH) }, (_, i) =>
    items.slice(i * BATCH, (i + 1) * BATCH),
  );

/**
 * Memory's chat nodes (design 3.13, 3.9; slices CHAT-3, CHAT-4), reconciled from the conversation store: one pass of
 * an org writes a node, id and dates, for every chat record (memory on for the conversation, its owner and the org;
 * not temporary, not classic) and removes every node whose chat is no record any more (memory switched off, the chat
 * deleted). So a removal lands within one reconciliation period at most; the tombstone (`removeIfGone`, run on the
 * conversation's own delete, memory or owner change) removes it at once. A store, switch, policy or graph that cannot
 * be read fails the pass before anything is removed: an outage is never "no record". Removals go first and do not
 * wait on the writes: a write the graph keeps refusing never holds a deleted chat's node.
 */
export class ChatNodeReconciler {
  constructor(
    private readonly deps: {
      conversations: ChatNodeStore;
      allowance: ChatMemoryAllowance;
      nodes: ChatNodes;
    },
  ) {}

  /** `stopped` is asked before each read and each write: a pass told to stop writes nothing more and answers null. */
  async reconcileOrg(
    orgId: string,
    stopped: () => boolean = () => false,
  ): Promise<ChatNodeReport | null> {
    const records = this.records(true);
    // shortcut: the org's wanted node ids are held in memory for the pass (a few MB at 100k chats); page by key
    // against the graph listing if an org outgrows that.
    const wanted = new Map<string, ChatNode>();
    for (let after: string | null = null; ;) {
      if (stopped()) return null;
      const page = await this.deps.conversations.listSessionIdsAfter(
        orgId,
        after,
        PAGE,
      );
      for (const id of page) {
        const head = await records.head(orgId, id);
        if (head !== null) wanted.set(head.recordId, head);
      }
      const last = page.at(-1);
      if (page.length < PAGE || last === undefined) break;
      after = last;
    }
    const stale: string[] = [];
    for (let after: string | null = null; ;) {
      if (stopped()) return null;
      const page = await this.deps.nodes.idsAfter(orgId, after, NODE_PAGE);
      stale.push(...page.filter((id) => !wanted.has(id)));
      const last = page.at(-1);
      if (page.length < NODE_PAGE || last === undefined) break;
      after = last;
    }
    // Each call stands alone: one the graph refuses does not stop the others; the first failure is raised at the end.
    const failures: Error[] = [];
    const each = async (call: () => Promise<void>): Promise<void> => {
      try {
        await call();
      } catch (error) {
        failures.push(
          error instanceof Error ? error : new Error(String(error)),
        );
      }
    };
    for (const remove of chunks(stale)) {
      if (stopped()) break;
      await each(() => this.deps.nodes.sync(orgId, [], remove));
    }
    for (const put of chunks([...wanted.values()])) {
      if (stopped()) break;
      await each(() => this.deps.nodes.sync(orgId, put, []));
    }
    const [first] = failures;
    if (first !== undefined) throw first;
    return stopped() ? null : { put: wanted.size, removed: stale.length };
  }

  /** Removes every node of the org, a page at a time: an org deleted while a pass wrote its nodes. How many. */
  async eraseOrg(orgId: string): Promise<number> {
    let removed = 0;
    for (;;) {
      const page = await this.deps.nodes.idsAfter(orgId, null, NODE_PAGE);
      for (const remove of chunks(page))
        await this.deps.nodes.sync(orgId, [], remove);
      removed += page.length;
      if (page.length < NODE_PAGE) return removed;
    }
  }

  /**
   * The tombstone: removes the conversation's node at once when it is no chat record any more (deleted, memory
   * switched off, handed to an owner whose memory is off). Whether it is gone is read again from the store, so a change
   * seen late or twice removes nothing that should stay. Throws when the store or the graph cannot be read or written;
   * the next reconciliation repairs what a failed tombstone left.
   */
  async removeIfGone(orgId: string, sessionId: string): Promise<boolean> {
    if ((await this.records(false).head(orgId, sessionId)) !== null) {
      return false;
    }
    await this.deps.nodes.sync(orgId, [], [chatRecordIdOf(sessionId)]);
    return true;
  }

  /** Chat records whose policy and owner switches are read once per pass (`memo`), or on every call. */
  private records(memo: boolean): ChatRecords {
    if (!memo)
      return new ChatRecords(this.deps.conversations, this.deps.allowance);
    const allowed = new Map<string, Promise<boolean>>();
    return new ChatRecords(this.deps.conversations, {
      allows: (org, owner) => {
        let decided = allowed.get(owner);
        if (decided === undefined) {
          decided = this.deps.allowance.allows(org, owner);
          allowed.set(owner, decided);
        }
        return decided;
      },
    });
  }
}
