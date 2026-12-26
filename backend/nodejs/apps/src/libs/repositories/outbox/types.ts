/**
 * Outbox repository: domain events that were decided with a change and are
 * delivered to the broker afterwards, retried until they go out.
 *
 * Rows leave as plain objects with ids as strings. How a row is found and
 * claimed (due, abandoned, not held back by an older event about the same
 * entity) is decided here, atomically, so several instances can run the
 * dispatcher at once.
 */
import type { Tx } from '../uow';

/** What the dispatcher needs of a store's stream of new outbox rows (a MongoDB change stream). */
export interface OutboxInsertStream {
  on(event: 'change' | 'close', listener: () => void): unknown;
  on(event: 'error', listener: (error: unknown) => void): unknown;
  close(): Promise<void>;
}

export type OutboxStatus = 'pending' | 'publishing' | 'published' | 'failed';

export interface OutboxEventRow {
  _id: string;
  topic: string;
  key: string;
  orderingKey: string;
  value: string;
  headers?: Record<string, string>;
  status: OutboxStatus;
  attempts: number;
  nextAttemptAt: Date;
  claimedAt?: Date;
  lastError?: string;
  publishedAt?: Date;
  createdAt: Date;
  updatedAt?: Date;
}

export interface NewOutboxEvent {
  topic: string;
  key: string;
  orderingKey: string;
  value: string;
  headers?: Record<string, string>;
  status: 'pending';
  attempts: number;
  nextAttemptAt: Date;
}

export interface ClaimOptions {
  /** A `publishing` claim older than this is treated as abandoned. */
  leaseMs: number;
  /** How many due rows are read at a time while looking for an unblocked one. */
  candidateBatch: number;
  /** How far to walk before giving up for this pass. */
  maxScan: number;
  /**
   * The topics this claimer serves (a dispatch lane): only rows of `only`, and none of `except`. Absent: every topic.
   * The hold-back rule is the same: an older undelivered row of the same `orderingKey` blocks, whatever its topic.
   */
  topics?: OutboxTopics;
}

export interface OutboxTopics {
  only?: readonly string[];
  except?: readonly string[];
}

export interface OutboxRepository {
  /** Stores an event, in the caller's transaction when it has one. */
  append(event: NewOutboxEvent, tx?: Tx): Promise<void>;
  /** Stores events in one write, in the caller's transaction when it has one; in the order given. */
  appendMany(events: readonly NewOutboxEvent[], tx?: Tx): Promise<void>;
  /**
   * Takes the oldest due event that is free to go (nothing older about the same
   * entity is still undelivered) and marks it as taken. Null when none is.
   */
  claimNext(opts: ClaimOptions): Promise<OutboxEventRow | null>;
  /**
   * Takes up to `limit` due events at once, each free to go as `claimNext` decides, so at most one per `orderingKey`:
   * they may be published in parallel. For a lane whose rows come faster than one claim per row can take them.
   */
  claimBatch(opts: ClaimOptions, limit: number): Promise<OutboxEventRow[]>;
  markPublished(id: string): Promise<void>;
  /** `markPublished` of several, in one write. */
  markPublishedMany(ids: readonly string[]): Promise<void>;
  /** Back to `pending` with a later retry time. */
  markFailed(
    id: string,
    failure: { attempts: number; nextAttemptAt: Date; lastError: string },
  ): Promise<void>;
  statusCounts(): Promise<Record<OutboxStatus, number>>;
  /**
   * An org's erasure: removes up to `limit` of the org's delivered events and answers how many. An event still on
   * its way (pending or being published) stays, so the org's own deletion event still goes out; the TTL sweep
   * removes it once delivered.
   */
  eraseDeliveredForOrg(orgId: string, limit: number): Promise<number>;
  /**
   * Removes every event of the org, delivered or not, and answers how many: for an org whose data is wiped with nothing
   * left to deliver. MongoDB keeps no org on the row, so there an event is the org's when its own top-level
   * `payload.orgId` names it, else its ordering key is about the org or one of its people (`org:<id>`, `user:<id>:...`):
   * `eventOrgOf`, the rule the PostgreSQL copy assigns `org_id` by. PostgreSQL removes every event of the org.
   */
  deleteAllForOrg(orgId: string): Promise<number>;
  /**
   * An org's erasure of one topic's events: removes up to `limit` of them, delivered or not, and answers how many.
   * For events that only name the org's own data (conversation change rows), which nobody may receive once it is gone.
   */
  eraseTopicForOrg(
    orgId: string,
    topic: string,
    limit: number,
  ): Promise<number>;
  /** How many events `deleteAllForOrg` would remove. */
  countForOrg(orgId: string): Promise<number>;
}
