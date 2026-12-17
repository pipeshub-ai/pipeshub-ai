import type { ConversationRepository } from '../../../../libs/repositories/conversation/types';
import type { ChatNode, ChatNodes } from '../../ports/chat-nodes';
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
 * deleted). So a removal lands within one reconciliation period. A store, switch, policy or graph that cannot be read
 * fails the pass before anything is removed: an outage is never "no record".
 */
export class ChatNodeReconciler {
  constructor(
    private readonly deps: {
      conversations: ChatNodeStore;
      allowance: ChatMemoryAllowance;
      nodes: ChatNodes;
    },
  ) {}

  async reconcileOrg(orgId: string): Promise<ChatNodeReport> {
    // The policy and each owner's switch are read once per pass.
    const allowed = new Map<string, Promise<boolean>>();
    const records = new ChatRecords(this.deps.conversations, {
      allows: (org, owner) => {
        let decided = allowed.get(owner);
        if (decided === undefined) {
          decided = this.deps.allowance.allows(org, owner);
          allowed.set(owner, decided);
        }
        return decided;
      },
    });
    // shortcut: the org's wanted node ids are held in memory for the pass (a few MB at 100k chats); page by key
    // against the graph listing if an org outgrows that.
    const wanted = new Map<string, ChatNode>();
    for (let after: string | null = null; ;) {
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
      const page = await this.deps.nodes.idsAfter(orgId, after, NODE_PAGE);
      stale.push(...page.filter((id) => !wanted.has(id)));
      const last = page.at(-1);
      if (page.length < NODE_PAGE || last === undefined) break;
      after = last;
    }
    for (const put of chunks([...wanted.values()])) {
      await this.deps.nodes.sync(orgId, put, []);
    }
    for (const remove of chunks(stale)) {
      await this.deps.nodes.sync(orgId, [], remove);
    }
    return { put: wanted.size, removed: stale.length };
  }
}
