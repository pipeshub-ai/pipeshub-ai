import type { MemoryTombstone } from '../domain/memory-tombstones';
import type {
  CorrectionPrecondition,
  MemoryCitation,
  MemoryEntry,
  MemoryKind,
  MemoryOrigin,
  MemoryPolicy,
  MemoryPrecondition,
  MemoryScope,
  MemorySettleReason,
  MemoryStatus,
} from '../domain/memory';
import type { TurnLabel } from '../domain/turn-labels';

export interface MemoryFilter {
  ownerId?: string;
  agentKey?: string;
  scopes?: readonly MemoryScope[];
  statuses?: readonly MemoryStatus[];
  runId?: string;
  /** Only memories no accepted correction replaced (`supersededBy` null), so replaced ones never use up `limit`. */
  current?: true;
  /** Only memories learned from no source (`learnedFromNothing`), so ones a run is never given unasked never use up `limit`. */
  fromNothing?: true;
  /**
   * `session` memories only of this conversation; null keeps none of them, while omitting it keeps every
   * conversation's. Pass null, never undefined, for a run with no conversation. Other scopes are unaffected.
   */
  sessionOf?: string | null;
  /** Only memories after this one in the list's order (newest first, ties by id): the next page. */
  after?: { createdAt: number; memoryId: string };
  limit: number;
}

/** A page of `citing`. */
export interface CitingPage {
  limit: number;
  after?: string;
}

export interface MemoryChange {
  content?: string;
  origin?: MemoryOrigin;
  kind?: MemoryKind;
  status?: MemoryStatus;
  label?: TurnLabel | null;
  unnamedReads?: boolean;
  reviewedBy?: string | null;
  reviewedAt?: number | null;
  supersededBy?: string | null;
  replaces?: string | null;
  settleReason?: MemorySettleReason | null;
  currentHead?: string | null;
  updatedAt: number;
}

/** The memory a correction replaces, and whether the correction now retires it or gives it back. */
export interface ReplacedMemory {
  memoryId: string;
  retire: boolean;
  /** The status it is retired from; `accepted` unless said. */
  status?: MemoryStatus;
}

/** What `MemoryStore.delete` requires of the stored memory; nothing is deleted otherwise. */
export interface MemoryDeletePrecondition {
  content?: string;
  statuses?: readonly MemoryStatus[];
}

/** A run whose proposals still wait for its ending to settle them. */
export interface PendingRun {
  orgId: string;
  runId: string;
}

/** How the sweeper shares one batch between orgs (`pendingRuns`). */
export interface PendingRunsOptions {
  /** At most this many runs of any one org, its oldest first, so one org's backlog cannot fill the batch. */
  perOrg?: number;
  /** Orgs left out (the sweeper is backing off them). */
  skipOrgs?: readonly string[];
  /** Runs left out (the sweeper already looked at them in this tick). */
  skipRuns?: readonly PendingRun[];
  /** People whose runs are left out, each in their org (the sweeper is backing off them). */
  skipOwners?: readonly { orgId: string; ownerId: string }[];
}

/**
 * Governed memories, one document per memory. Every method but
 * `pendingRuns` (the sweeper's, across orgs) is scoped by org; none reads
 * another org's memories.
 */
export interface MemoryStore {
  /** Inserts `entry` unless its id exists; answers what is stored and whether this call created it. */
  propose(
    entry: MemoryEntry,
  ): Promise<{ memory: MemoryEntry; created: boolean }>;
  get(orgId: string, memoryId: string): Promise<MemoryEntry | null>;
  byIds(orgId: string, memoryIds: readonly string[]): Promise<MemoryEntry[]>;
  /**
   * The org's memories whose citations name `recordId`, by id, after `page.after` when given, at most `page.limit`
   * (clamped to `MAX_CITING_MEMORIES`; none for a limit below 1): memory's own reverse index, so a record's change
   * reaches the memories resting on it without reading any other store. Page on with the last id answered.
   */
  citing(
    orgId: string,
    recordId: string,
    page: CitingPage,
  ): Promise<MemoryEntry[]>;
  /**
   * The org's memory citations among `citationIds`, one per id (MEM-V2-CIT-3b): what the citation sweep re-checks,
   * and, by absence, which verification rows no memory citation holds any more.
   */
  citationsByIds(
    orgId: string,
    citationIds: readonly string[],
  ): Promise<MemoryCitation[]>;
  /** Newest first (ties by id), at most `filter.limit`. */
  list(orgId: string, filter: MemoryFilter): Promise<MemoryEntry[]>;
  /**
   * Applies `change` when the memory still meets `expected` (a bare status, or a status and whether it must still
   * be current), checked in the same write; null when it is gone or moved on, nothing written.
   */
  update(
    orgId: string,
    memoryId: string,
    change: MemoryChange,
    expected?: MemoryStatus | MemoryPrecondition,
  ): Promise<MemoryEntry | null>;
  /**
   * Applies `change` to a correction and moves the memory it replaces with it, both or neither. `retire`: the
   * replaced memory is superseded by the correction, only while it is still current and has `replaced.status`;
   * otherwise `replaced_changed`, nothing written. Not `retire`: it is current again if the correction had retired it.
   * Null, before either, when the correction is gone, was replaced, or no longer has the status (and, when given, the
   * review state) `expected`, nothing written.
   */
  updateCorrection(
    orgId: string,
    memoryId: string,
    change: MemoryChange,
    expected: MemoryStatus | CorrectionPrecondition,
    replaced: ReplacedMemory,
  ): Promise<MemoryEntry | 'replaced_changed' | null>;
  /**
   * Deletes the memory and, transitively, the memories it superseded (FIX-R2 C2): a superseded memory
   * lives only as its correction's history, so it never outlives it or becomes current again.
   * `expected`, checked in the same write: delete only while the memory still holds this content (ADR-MEM-04: a
   * forget buries the words it read, so an edit landing before the delete must not be what is deleted) and has one of
   * these statuses (a reject must not delete a correction accepted meanwhile, and what it replaced with it); false
   * when it changed or is gone.
   */
  delete(
    orgId: string,
    memoryId: string,
    expected?: MemoryDeletePrecondition,
  ): Promise<boolean>;
  /**
   * Every memory derived from the session, whatever its scope (E7 `memories` step), and, transitively,
   * the memories those superseded. Counts every memory removed.
   */
  eraseSession(orgId: string, sessionId: string): Promise<number>;
  /**
   * Runs with proposals still pending that were made before `before`,
   * oldest proposal first, at most `limit`: where a settlement was missed.
   * `options` caps the runs of each org and leaves orgs out.
   */
  pendingRuns(
    before: number,
    limit: number,
    options?: PendingRunsOptions,
  ): Promise<PendingRun[]>;
  /**
   * ADR-MEM-03 D4: remembers that a person deleted a memory, without its words (idempotent). Tombstones are never
   * memories: no list, count or recall reads them. They go with the person's, the session's and the org's erasure.
   * Burying a fact already buried keeps the first tombstone and adds the later memory to its `memoryIds`.
   */
  bury(tombstone: MemoryTombstone): Promise<void>;
  /** Which of `tombstoneIds` the org holds. */
  buried(orgId: string, tombstoneIds: readonly string[]): Promise<Set<string>>;
  /**
   * Lifts a tombstone: the person kept the same fact again. `keep`: never one that deleting that memory buried
   * (ADR-MEM-04: accepting a memory never lifts the tombstone its own delete is writing).
   */
  unbury(
    orgId: string,
    tombstoneId: string,
    keep?: { buriedBy: string },
  ): Promise<void>;
  /**
   * Takes back the mark a delete of `memoryId` left when the delete did not happen: drops it from `memoryIds`, and
   * lifts the tombstone only once it names no memory, so the other deletions of the same fact stay buried.
   */
  withdrawBury(
    orgId: string,
    tombstoneId: string,
    memoryId: string,
  ): Promise<void>;
}

/**
 * Deleting a user or an org erases what they own outside sessions (C-14,
 * PRINCIPAL_DATA_STORES); deleting an agent erases its agent-scope memories
 * (AGENT_DATA_STORES).
 */
export interface MemoryEraser {
  eraseUser(orgId: string, userId: string): Promise<number>;
  eraseOrg(orgId: string): Promise<number>;
  eraseAgent(orgId: string, agentKey: string): Promise<number>;
}

export const MEMORY_ERASER = 'AgentHarnessMemoryEraser';

/** The org's memory policy, read on every use: admission and settlement see a change at once. */
export interface MemorySettings {
  read(orgId: string): Promise<MemoryPolicy>;
}

/** Where an edition binds its own memory policy source; unbound, every org runs under `PERSONAL_MEMORY`. */
export const AGENT_HARNESS_MEMORY_SETTINGS = 'AgentHarnessMemorySettings';

/**
 * A person's own memory switch: off, their runs are given none of their
 * memories and keep none; what they already have stays on their Memories
 * page until they delete it. Self-service, never an org's setting. Kept with
 * the person's other harness choices, so their erasure removes it.
 */
export interface PersonalMemoryChoice {
  /** Throws when it cannot be read. */
  memoryOff(orgId: string, userId: string): Promise<boolean>;
  writeMemoryOff(orgId: string, userId: string, off: boolean): Promise<void>;
}

/** A person's yes to an agent they did not author reading their memory, for the agent as it was then. */
export interface AgentMemoryOptIn {
  /** The agent definition's version the person said yes to: any later edit asks them again. */
  definitionVersion: number;
  /** Epoch milliseconds, UTC. */
  grantedAt: number;
}

/**
 * Which agents a person let read their memory (memory v2, design 3.2 "Agents"). Kept with the person's other harness
 * choices, so their erasure removes it. The built-in assistant and agents they own need none.
 */
export interface PersonalAgentMemoryOptIns {
  /** Throws when it cannot be read; null when the person never said yes, or took it back. */
  agentMemoryOptIn(
    orgId: string,
    userId: string,
    agentKey: string,
  ): Promise<AgentMemoryOptIn | null>;
  /** Null takes it back. Refuses a person who is not live in the org. */
  writeAgentMemoryOptIn(
    orgId: string,
    userId: string,
    agentKey: string,
    optIn: AgentMemoryOptIn | null,
  ): Promise<void>;
}
