/**
 * `MemoryIndexFeed` (MEM-V2 V1.3, design 3.9): the memory projector's change sequence per partition. Each partition has
 * a sequence that grows with every change to one of its parts; each changed part keeps the sequence of its last change.
 * The projector reads "what changed after my watermark" from here and reads the parts themselves from the authority,
 * so a mark names contents only, never their text.
 *
 * A mark and the sequence move together (one unit): a reader that sees sequence `n` sees every part marked at `n` or
 * before. A standalone MongoDB server has no transactions, so there a reader can see the sequence before the parts it
 * covers; the projector's full pass, on its period, brings those in.
 *
 * `tx`: the unit of the parts-registry write the mark is for (ADR-MEM-06, As built), so the mark commits or rolls back
 * with it. Without one a mark is a unit of its own; a PostgreSQL store also joins the unit open in its async context.
 */
export interface FeedPage {
  /** The partition's sequence the page is as of. */
  seq: number;
  /** Contents changed after the asked sequence, up to `seq`. */
  contentKeys: string[];
}

export interface MemoryIndexFeed<Tx = unknown> {
  /** Records that these contents of the partition changed; the partition's sequence after the mark. */
  mark(
    orgId: string,
    partitionKey: string,
    contentKeys: readonly string[],
    tx?: Tx,
  ): Promise<number>;
  /**
   * Forgets every change of the partition (its author was erased): the sequence moves on and no earlier watermark can
   * be caught up from the feed, so the projector reconciles the partition whole.
   */
  reset(orgId: string, partitionKey: string, tx?: Tx): Promise<number>;
  /** The partition's sequence now; 0 when nothing was ever marked. */
  seq(orgId: string, partitionKey: string): Promise<number>;
  /**
   * The contents changed after `after`, or null when the feed cannot say: `after` is from before a reset or ahead of the
   * sequence, or more than `limit` contents changed (the projector then reconciles the partition whole).
   */
  since(
    orgId: string,
    partitionKey: string,
    after: number,
    limit: number,
  ): Promise<FeedPage | null>;
  /**
   * Every org a change was ever marked for, an org whose last conversation went included (its marks stay until the org is
   * erased): the orgs whose index may hold points. Across orgs, for the worker's round only.
   */
  orgs(): Promise<string[]>;
  /** The org's erasure: every row of the org. How many rows went. */
  eraseOrg(orgId: string): Promise<number>;
}

/** The partition row: its sequence, and the sequence of its last reset (0 before any). */
export interface FeedHead {
  seq: number;
  floor: number;
}
