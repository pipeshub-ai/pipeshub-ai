import type {
  PartHolder,
  PartRegistration,
  PartRow,
} from '../domain/memory-parts';

/** A holder as stored, with the content it holds. */
export type StoredHolder = PartHolder & { contentKey: string };

/**
 * What a registry write tells the memory index (ADR-MEM-06, As built): the holders it changed, before and after, and a
 * person's erasure. A store calls it inside the write's own unit with that unit's `tx` (none on PostgreSQL, whose stores
 * join the unit open in the async context), so a mark that fails rolls its write back and the retry finds it again.
 */
export interface PartChangeMarks<Tx = unknown> {
  changed(
    orgId: string,
    before: readonly StoredHolder[],
    after: readonly StoredHolder[],
    tx?: Tx,
  ): Promise<void>;
  erased(orgId: string, partitionKey: string, tx?: Tx): Promise<void>;
}

/**
 * `PartRegistry` (design 3.11): the parts layer's authoritative rows, one per content with the part versions that hold
 * it. Every write is idempotent, so a change row seen twice, late or out of order, and the reconciler, write the same
 * rows. A content left with no holder is removed in the same unit as the holder that left it.
 *
 * Before anything reads this registry: in a chat that changed owner before hand-overs noted who said each turn (#8109),
 * a turn that names nobody is registered as the present owner's. The chat's journal says who owned it and until when
 * (`session.owner_changed`); those entries must be repaired from it first.
 *
 * A copy made from such a chat between #8678 and #8685 can also note its earlier owner (`metadata.partAuthorId`) on a
 * turn that was itself copied in and named nobody. That note reads like a correct one, so nothing here finds those rows.
 */
export interface PartRegistry {
  /**
   * Puts each holder on its content's row, registering the content when it is new, and moves a holder that held other
   * content (its text changed) off that row. A holder that already says the same is not written.
   */
  putHolders(
    orgId: string,
    items: readonly PartRegistration[],
    /**
     * The holders the caller has just read of these conversations: a hint for deciding that nothing changed. A store
     * may ignore it, and reads the holders it replaces again inside its write (a snapshot may be stale by then).
     */
    known?: readonly StoredHolder[],
  ): Promise<void>;
  /** Removes the holders of `sessionId` (only `messageIds` when given); how many it removed. */
  removeHolders(
    orgId: string,
    sessionId: string,
    messageIds?: readonly string[],
  ): Promise<number>;
  /**
   * Sets the conversation's state on each of its holders: `suspended` (memory-off) and the cached container. No key
   * changes and nothing is registered: a move, a link or an unlink is a holder update. How many holders it changed.
   */
  setSessionState(
    orgId: string,
    sessionId: string,
    state: {
      suspended: boolean;
      projectId: string | null;
      agentKey: string | null;
    },
  ): Promise<number>;
  /** The holders of a conversation, in message id order. */
  holdersOfSession(orgId: string, sessionId: string): Promise<StoredHolder[]>;
  /** The holders of several conversations in one read, by conversation then message id. */
  holdersOfSessions(
    orgId: string,
    sessionIds: readonly string[],
  ): Promise<StoredHolder[]>;
  /** The rows of these contents, holders included. */
  byContentKeys(
    orgId: string,
    contentKeys: readonly string[],
  ): Promise<PartRow[]>;
  /** The conversations the registry holds parts of, after `after` in id order, for the reconciler. */
  sessionsAfter(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<string[]>;
  /**
   * One partition's content keys after `after`, in key order: the memory index's listing of what it must hold. Every
   * content counts, a suspended one included (the caller decides what is live).
   */
  contentKeysOf(
    orgId: string,
    partitionKey: string,
    after: string | null,
    limit: number,
  ): Promise<string[]>;
  /** The partitions the org holds contents of, after `after` in order (the memory index's reconcile round). */
  partitionsAfter(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<string[]>;
  /** A cheap read of the store, for the consumer's health probe: throws while the store is unreachable. */
  ping(): Promise<void>;
  /** Every org the registry holds rows of: the reconciler removes those of orgs that no longer exist. */
  orgs(): Promise<string[]>;
  /** How many contents and holders the org has (the reconciler's report and tests). */
  counts(orgId: string): Promise<{ parts: number; holders: number }>;
  /**
   * Removes what a write interrupted between its steps leaves (a store without transactions): content rows no holder
   * names, and holders whose content row is gone (the next sync puts them again). How many of each.
   */
  repairOrphans(orgId: string): Promise<{ parts: number; holders: number }>;
  /**
   * Erasure: the person's contents (every holder of them), with their partition's reset in the same unit, and the org's
   * everything. How many contents went.
   */
  eraseAuthor(orgId: string, authorId: string): Promise<number>;
  eraseOrg(orgId: string): Promise<number>;
}
