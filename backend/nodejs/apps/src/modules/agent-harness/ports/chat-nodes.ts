/**
 * Memory's graph projection of chat records (design 3.13; slice CHAT-3): one node of kind `chat` per chat record in
 * memory's own graph collection, with its id and dates only. The conversation store is the authority; the
 * reconciliation (`ChatNodeReconciler`) decides which nodes exist. Every call is for one org and is idempotent.
 */
export interface ChatNode {
  recordId: string;
  createdAt: number | null;
  lastActivityAt: number | null;
}

export interface ChatNodes {
  /** The org's node ids in key order, at most `limit`, after `after`. Throws when they cannot be read: never "none". */
  idsAfter(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<string[]>;
  /** Writes `put` and removes `remove` (record ids; one not there is no error). Throws when the graph did not confirm. */
  sync(
    orgId: string,
    put: readonly ChatNode[],
    remove: readonly string[],
  ): Promise<void>;
}
