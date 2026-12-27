/**
 * Governed memory (P7.3, REPORT 6.10). Pure rules.
 *
 * A memory is a fact or a preference a run proposed (or its owner edited),
 * with an owner, a scope, the run and session it came from, and the
 * confidentiality label of the turn that proposed it (P2.5a). Reads pass the
 * label with the viewer's own credential; writes settle at the run's end by
 * the org's policy; erasure removes every memory a session, a user or an org
 * leaves behind.
 */
import { canonicalSha256 } from '../contracts/canonical-json';
import { RELEASE_DEFAULTS } from '../contracts/generated/core/policy-data';
import { rankForRequest } from './memory-ranking';
import type { TurnLabel } from './turn-labels';

export const MEMORY_SCOPES = ['user', 'session', 'agent'] as const;
export type MemoryScope = (typeof MEMORY_SCOPES)[number];

export const MEMORY_KINDS = ['fact', 'preference'] as const;
export type MemoryKind = (typeof MEMORY_KINDS)[number];

/**
 * `pending`: proposed by a run that has not ended (no label yet);
 * `proposed`: waiting for review; `accepted`: recalled where its label passes.
 * A rejected memory is deleted, never kept.
 */
export const MEMORY_STATUSES = ['pending', 'proposed', 'accepted'] as const;
export type MemoryStatus = (typeof MEMORY_STATUSES)[number];
/** What a review still decides. */
export const UNACCEPTED_STATUSES = [
  'pending',
  'proposed',
] as const satisfies readonly MemoryStatus[];

export type MemoryOrigin = 'model' | 'user';

export const MEMORY_MODES = ['off', 'user', 'agent'] as const;
export type MemoryMode = (typeof MEMORY_MODES)[number];
export const MEMORY_REVIEWS = ['auto', 'always'] as const;
export type MemoryReview = (typeof MEMORY_REVIEWS)[number];

/** The worker feature a run whose spec pins memory needs (not a session feature). */
export const GOVERNED_MEMORY_FEATURE = 'governed_memory';

export const MAX_MEMORY_CHARS = RELEASE_DEFAULTS.memory.maxChars;
/** Memories one admission pins; the renderer bounds the text again. */
export const MAX_RECALLED_MEMORIES = 20;
/** Candidates one admission checks, in recall order (ADR-MEM-03 D1); the rest are not recalled. */
export const MAX_RECALL_CANDIDATES = 50;
/** Matches one memory search checks the labels of (ADR-MEM-03 D3), best first. */
export const MAX_SEARCH_CANDIDATES = 20;
/** Memories one search answers. */
export const MAX_SEARCHED_MEMORIES = 10;
/** Proposals one run may make; more are refused. */
export const MAX_PROPOSALS_PER_RUN = 10;
/** A user's list answers at most this many. */
export const MAX_MEMORY_LIST = 200;

/**
 * A citation a memory rests on: the same object an answer's citation is (the shared citation schema, design 3.12),
 * embedded in the memory row. Memory finds its citations of a record through its own index (`MemoryStore.citing`);
 * whether each still holds is its verification row, never a field here.
 */
export interface MemoryCitation {
  citationId: string;
  recordId: string;
  [field: string]: unknown;
}

/** Memories one `citing` read answers at most. */
export const MAX_CITING_MEMORIES = 500;

/** How many memories a `citing` page answers: none below 1, at most `MAX_CITING_MEMORIES`. */
export const citingLimit = (limit: number): number =>
  Number.isNaN(limit)
    ? 0
    : Math.max(0, Math.min(Math.floor(limit), MAX_CITING_MEMORIES));

export interface MemoryEntry {
  memoryId: string;
  orgId: string;
  scope: MemoryScope;
  /** The user who wrote it: the proposing run's actor. */
  ownerId: string;
  /** The agent an agent memory belongs to; the proposing run's agent otherwise, or null. */
  agentKey: string | null;
  /** The conversation it was derived from; null once nothing ties it to one. */
  sessionId: string | null;
  runId: string | null;
  origin: MemoryOrigin;
  kind: MemoryKind;
  content: string;
  status: MemoryStatus;
  /** The proposing turn's label (P2.5a); null while the run has not ended. */
  label: TurnLabel | null;
  /**
   * Whether what the proposing turn was told may rest on reads `label` does not name, worked out once when it
   * settles. Absent: not known (stored before memories said it, or accepted by its owner with an unknown origin).
   */
  unnamedReads?: boolean;
  createdAt: number;
  updatedAt: number;
  reviewedBy: string | null;
  reviewedAt: number | null;
  /**
   * The memory this one corrects (FIX-R2 C2): one the proposing run was
   * given, or proposed itself, in the same scope. Absent on memories stored
   * before corrections existed.
   */
  replaces?: string | null;
  /**
   * The accepted correction that replaced this memory. A superseded memory is
   * kept for audit and erasure (it goes with its correction) but is never
   * recalled or listed as current.
   */
  supersededBy?: string | null;
  /**
   * Why a correction that would have been kept waits for review instead. `target_changed`: the memory it
   * corrects was replaced or deleted meanwhile, so it replaces nothing until its owner decides.
   */
  settleReason?: MemorySettleReason | null;
  /** With `target_changed`: the version current when it settled; null when the memory it corrected is gone. */
  currentHead?: string | null;
  /** What the memory rests on; absent on memories stored before citations existed. */
  citations?: MemoryCitation[];
}

export type MemorySettleReason = 'target_changed';

/** What `MemoryStore.update` requires of the stored memory; nothing is written otherwise. */
export interface MemoryPrecondition {
  status?: MemoryStatus;
  /** Only while no accepted correction replaced it (`supersededBy` null). */
  current?: true;
  /**
   * Its review state as read: null, not held; otherwise held (`target_changed`) naming this version, null for none.
   * An edit checked against one card must not land once the memory is held again, accepted or names another version.
   */
  held?: { currentHead: string | null } | null;
}

/** What `MemoryStore.updateCorrection` requires of the correction: its status and, when given, its review state. */
export type CorrectionPrecondition = Pick<MemoryPrecondition, 'held'> & {
  status: MemoryStatus;
};

/** `updateCorrection`'s `expected` as one shape: a bare status is `{ status }`. */
export const correctionPreconditionOf = (
  expected: MemoryStatus | CorrectionPrecondition,
): CorrectionPrecondition =>
  typeof expected === 'string' ? { status: expected } : expected;

/** The `held` precondition that `entry` meets now. */
export const heldOf = (entry: MemoryEntry): MemoryPrecondition['held'] =>
  entry.settleReason === 'target_changed'
    ? { currentHead: entry.currentHead ?? null }
    : null;

/** Whether `entry` meets the `held` precondition: absent, any review state does. */
export const meetsHeld = (
  entry: MemoryEntry,
  held: MemoryPrecondition['held'],
): boolean => {
  if (held === undefined) return true;
  const now = heldOf(entry);
  return now === null || held === null
    ? now === held
    : now?.currentHead === held.currentHead;
};

/** `MemoryStore.update`'s `expected` as one shape: a bare status is `{ status }`. */
export const preconditionOf = (
  expected: MemoryStatus | MemoryPrecondition | undefined,
): MemoryPrecondition =>
  typeof expected === 'string' ? { status: expected } : (expected ?? {});

/** The fields a `MemoryStore` write sets: an undefined one is left as stored. */
export const definedOf = <T extends object>(change: T): Partial<T> =>
  Object.fromEntries(
    Object.entries(change).filter(([, value]) => value !== undefined),
  ) as Partial<T>;

/** Whether `entry` is the current version of what it says: not replaced by an accepted correction. */
export const isCurrent = (entry: MemoryEntry): boolean =>
  (entry.supersededBy ?? null) === null;

/** An org's policy; `off` recalls nothing and grants no write. */
export interface MemoryPolicy {
  mode: MemoryMode;
  review: MemoryReview;
}

export const MEMORY_OFF: Readonly<MemoryPolicy> = Object.freeze({
  mode: 'off',
  review: 'auto',
});

/**
 * The policy every org runs under unless an edition binds its own: each person's own and per-conversation memories,
 * a first-party turn's kept at once and anything else waiting for its owner on their Memories page. Agent-wide
 * memories are not kept: what one person's run proposes for everyone would wait for a reviewer nobody is.
 */
export const PERSONAL_MEMORY: Readonly<MemoryPolicy> = Object.freeze({
  mode: 'user',
  review: 'auto',
});

/** `/services/agentHarness/memory`. */
export interface MemoryPolicyDocument {
  orgs: Record<string, MemoryPolicy & { updatedAt: number; updatedBy: string }>;
}

const isMode = (value: unknown): value is MemoryMode =>
  typeof value === 'string' &&
  (MEMORY_MODES as readonly string[]).includes(value);
const isReview = (value: unknown): value is MemoryReview =>
  typeof value === 'string' &&
  (MEMORY_REVIEWS as readonly string[]).includes(value);

/** An org's policy from the stored document; anything unreadable is off (fail closed). */
export function memoryPolicyOf(document: unknown, orgId: string): MemoryPolicy {
  if (typeof document !== 'object' || document === null) return MEMORY_OFF;
  const orgs = (document as { orgs?: unknown }).orgs;
  if (typeof orgs !== 'object' || orgs === null) return MEMORY_OFF;
  if (!Object.prototype.hasOwnProperty.call(orgs, orgId)) return MEMORY_OFF;
  const entry = (orgs as Record<string, unknown>)[orgId];
  if (typeof entry !== 'object' || entry === null) return MEMORY_OFF;
  const { mode, review } = entry as { mode?: unknown; review?: unknown };
  if (!isMode(mode) || !isReview(review)) return MEMORY_OFF;
  return { mode, review };
}

// eslint-disable-next-line no-control-regex -- control characters are what it refuses
const CONTROL = /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/;

/** Content as stored, or null when it may not be stored. */
export function memoryContent(value: unknown): string | null {
  if (typeof value !== 'string') return null;
  const content = value.trim();
  if (content.length === 0 || content.length > MAX_MEMORY_CHARS) return null;
  return CONTROL.test(content) ? null : content;
}

export const isMemoryScope = (value: unknown): value is MemoryScope =>
  typeof value === 'string' &&
  (MEMORY_SCOPES as readonly string[]).includes(value);
export const isMemoryKind = (value: unknown): value is MemoryKind =>
  typeof value === 'string' &&
  (MEMORY_KINDS as readonly string[]).includes(value);

/** The same proposal from the same run is the same memory (a re-driven call writes it once). */
export const proposedMemoryId = (proposal: {
  orgId: string;
  runId: string;
  scope: MemoryScope;
  kind: MemoryKind;
  content: string;
}): string =>
  `mem_${canonicalSha256({
    orgId: proposal.orgId,
    runId: proposal.runId,
    scope: proposal.scope,
    kind: proposal.kind,
    content: proposal.content,
  }).slice(0, 40)}`;

export type Settlement = 'accepted' | 'proposed' | 'discarded';

/**
 * What a run's pending memory becomes when its turn label is known. Unknown
 * content never reaches a shared scope; anything of unknown provenance, and
 * anything shared, waits for a person. So does anything a turn proposed after
 * content an outsider could write reached it (SEC-B-05, ADR-MEM-01): a page
 * that says "remember this" would otherwise become a standing instruction.
 * Only a label that says `first_party` is kept at once; an unsaid integrity
 * (an older worker) waits too.
 */
export function settlement(
  scope: MemoryScope,
  label: TurnLabel | null,
  policy: MemoryPolicy,
): Settlement {
  const complete = label?.complete === true;
  if (scope === 'agent') return complete ? 'proposed' : 'discarded';
  if (
    !complete ||
    policy.review === 'always' ||
    label.integrity !== 'first_party'
  ) {
    return 'proposed';
  }
  return 'accepted';
}

/** Who a recall is for. */
export interface RecallSubject {
  actorId: string;
  agentKey: string | null;
  sessionId: string | null;
}

/**
 * The memories a run may be given: accepted, learned from no source (`learnedFromNothing`), not superseded by a
 * correction, and the actor's own (user; session in this conversation) or this agent's when the policy allows agent
 * memory. Ranked for the request (ADR-MEM-03 D1: standing preferences, then
 * what `query` matches, then newest first) over every eligible memory, then bounded to the first
 * MAX_RECALL_CANDIDATES and the first MAX_RECALLED_MEMORIES a shared pin keeps.
 */
export function recallCandidates(
  entries: readonly MemoryEntry[],
  subject: RecallSubject,
  policy: MemoryPolicy,
  query = '',
): MemoryEntry[] {
  const ranked = rankForRequest(
    currentRecallable(entries, subject, policy).filter(learnedFromNothing),
    query,
  );
  // The admission store decides whether the audience is shared, and the shared pin drops every `user` memory: the
  // window also keeps the best that a shared pin can hold, or personal memories crowd the conversation's out.
  let shareable = 0;
  return ranked.filter((entry, rank) => {
    const kept =
      rank < MAX_RECALL_CANDIDATES ||
      (entry.scope !== 'user' && shareable < MAX_RECALLED_MEMORIES);
    if (entry.scope !== 'user') shareable += 1;
    return kept;
  });
}

/** Every memory `subject`'s run may find before the label check, newest first and unbounded. */
export function currentRecallable(
  entries: readonly MemoryEntry[],
  subject: RecallSubject,
  policy: MemoryPolicy,
): MemoryEntry[] {
  if (policy.mode === 'off') return [];
  return entries
    .filter(
      (entry) =>
        entry.status === 'accepted' &&
        entry.label?.complete === true &&
        isCurrent(entry) &&
        recallableFor(entry, subject, policy),
    )
    .sort(newestFirst);
}

/** Whether `entry` belongs to what `subject`'s run may be given (owner and scope only). */
export function recallableFor(
  entry: MemoryEntry,
  subject: RecallSubject,
  policy: MemoryPolicy,
): boolean {
  switch (entry.scope) {
    case 'user':
      return entry.ownerId === subject.actorId;
    case 'session':
      return (
        entry.ownerId === subject.actorId &&
        subject.sessionId !== null &&
        entry.sessionId === subject.sessionId
      );
    case 'agent':
      return (
        policy.mode === 'agent' &&
        subject.agentKey !== null &&
        entry.agentKey === subject.agentKey
      );
  }
}

/**
 * The scopes a run's model may propose to under `policy`. A person's own conversation may keep a memory for itself
 * alone (`session`, R49-PLAN, ADR-MEM-01 D7): recall, settlement, the Memories page and erasure with the chat already
 * served it, but only a shared context was ever granted it.
 */
export function writeScopes(
  policy: MemoryPolicy,
  agentKey: string | null,
): MemoryScope[] {
  if (policy.mode === 'off') return [];
  return policy.mode === 'agent' && agentKey !== null
    ? ['user', 'session', 'agent']
    : ['user', 'session'];
}

/** What admission decided, before the store knows whether the context is shared. */
export interface MemoryAdmission {
  recalled: Array<{ memoryId: string; scope: MemoryScope }>;
  writeScopes: MemoryScope[];
}

/** Pinned as `x.pipeshub.memory`. */
export interface MemoryPin {
  recalled: string[];
  writeScopes: MemoryScope[];
  /** The policy or the person's switch could not be read at admission: memory is unavailable for the run. */
  unavailable?: true;
}

/** What a worker must support to take a run whose memory could not be checked (it tells the model, and its tools). */
export const MEMORY_UNAVAILABLE_FEATURE = 'memory_unavailable' as const;

/** Both pins of a run admitted while memory could not be checked: nothing recalled, nothing written, and it says so. */
export const unavailableMemoryPins = (): MemoryPins => ({
  personal: { recalled: [], writeScopes: [], unavailable: true },
  shared: { recalled: [], writeScopes: [], unavailable: true },
});

/**
 * The pin for the run's context. `shared`: a shared context (SS2), or a chat anyone besides its owner reads now (shared
 * with someone, or open to its project), as the history rule decides it. There the actor's personal memories stay out
 * (ARCHITECTURE 4.9) and their writes go to the conversation. Null when there is nothing to pin.
 */
export function memoryPin(
  admission: MemoryAdmission | undefined,
  shared: boolean,
): MemoryPin | null {
  if (admission === undefined) return null;
  const recalled = admission.recalled
    .filter((entry) => !shared || entry.scope !== 'user')
    .map((entry) => entry.memoryId)
    .slice(0, MAX_RECALLED_MEMORIES);
  const scopes = new Set<MemoryScope>(
    admission.writeScopes.map((scope) =>
      shared && scope === 'user' ? 'session' : scope,
    ),
  );
  const write = MEMORY_SCOPES.filter((scope) => scopes.has(scope));
  if (recalled.length === 0 && write.length === 0) return null;
  return { recalled, writeScopes: write };
}

/**
 * The run's pin for each audience its context may turn out to have. Whether a context is shared is read inside the
 * admission store's transaction (it can change up to the commit), so the memory module decides both pins and the
 * store keeps the one for the audience it reads; it never computes one.
 */
export interface MemoryPins {
  personal: MemoryPin | null;
  shared: MemoryPin | null;
}

export function memoryPins(
  admission: MemoryAdmission | undefined,
): MemoryPins | undefined {
  if (admission === undefined) return undefined;
  return {
    personal: memoryPin(admission, false),
    shared: memoryPin(admission, true),
  };
}

export const newestFirst = (a: MemoryEntry, b: MemoryEntry): number => {
  if (a.createdAt !== b.createdAt) return b.createdAt - a.createdAt;
  return a.memoryId < b.memoryId ? -1 : a.memoryId > b.memoryId ? 1 : 0;
};

/** What a list or a recall shows of a memory: never the run that wrote it. */
export interface MemoryView {
  memoryId: string;
  scope: MemoryScope;
  kind: MemoryKind;
  content: string;
  status: MemoryStatus;
  origin: MemoryOrigin;
  agentKey: string | null;
  sessionId: string | null;
  labelComplete: boolean;
  /** Content an outsider could write reached the turn that proposed it (SEC-B-05): its review says so. */
  followedOutsideContent: boolean;
  createdAt: number;
  updatedAt: number;
  reviewedAt: number | null;
  /** Present when a correction waits because what it corrected changed; `currentMemoryId` null: deleted. */
  targetChanged?: { currentMemoryId: string | null };
}

export const memoryView = (entry: MemoryEntry): MemoryView => ({
  memoryId: entry.memoryId,
  scope: entry.scope,
  kind: entry.kind,
  content: entry.content,
  status: entry.status,
  origin: entry.origin,
  agentKey: entry.agentKey,
  sessionId: entry.sessionId,
  labelComplete: entry.label?.complete === true,
  followedOutsideContent: entry.label?.integrity === 'external',
  createdAt: entry.createdAt,
  updatedAt: entry.updatedAt,
  reviewedAt: entry.reviewedAt,
  ...(entry.settleReason === 'target_changed'
    ? { targetChanged: { currentMemoryId: entry.currentHead ?? null } }
    : {}),
});

/** A label accepted by a person for content whose provenance is unknown (REPORT 6.5.1: an approval declassifies). */
export const DECLASSIFIED_LABEL: Readonly<TurnLabel> = Object.freeze({
  complete: true,
  sources: [],
});

/**
 * Whether `entry` was learned in a turn that is known to have read nothing: its label names no source, and it says that
 * the label leaves none out (`unnamedReads`; one that does not say it is not known to). Only such a memory is given to a run
 * unasked: one with sources would make every answer readable only by who can open them all, whatever it is about. It
 * is found by `recall_memories`, where its sources count for the answer that used it.
 */
export const learnedFromNothing = (
  entry: Pick<MemoryEntry, 'label' | 'unnamedReads'>,
): boolean =>
  entry.label?.complete === true &&
  entry.label.sources.length === 0 &&
  entry.unnamedReads === false;

/** A label that leaves out a read, or doesn't say, can be checked for nobody but the memory's owner. */
export const namesAllTo = (
  entry: Pick<MemoryEntry, 'ownerId' | 'unnamedReads'>,
  userId: string,
): boolean => entry.unnamedReads === false || entry.ownerId === userId;

/** What a run's timeline shows of what memory gave it (P7.3): ids, scopes and kinds, never content or sources. */
export interface RecalledMemoryView {
  entries: Array<{ memoryId: string; scope: MemoryScope; kind: MemoryKind }>;
  chars: number;
  truncated: boolean;
}

export const MEMORY_RECALLED_EVENT = 'x.pipeshub.memory.recalled';

/** The run's last `x.pipeshub.memory.recalled`, as its timeline shows it; null when it was given none. */
export function recalledMemoryView(
  events: ReadonlyArray<{
    type: string;
    runId?: string | null;
    data?: Record<string, unknown>;
  }>,
  runId: string,
): RecalledMemoryView | null {
  const event = events
    .filter((e) => e.type === MEMORY_RECALLED_EVENT && e.runId === runId)
    .pop();
  const entries = event?.data?.['entries'];
  if (event === undefined || !Array.isArray(entries)) return null;
  const chars = event.data?.['chars'];
  return {
    entries: entries.flatMap((entry: unknown) => {
      const { memoryId, scope, kind } = (entry ?? {}) as Record<
        string,
        unknown
      >;
      return typeof memoryId === 'string' &&
        isMemoryScope(scope) &&
        isMemoryKind(kind)
        ? [{ memoryId, scope, kind }]
        : [];
    }),
    chars: typeof chars === 'number' ? chars : 0,
    truncated: event.data?.['truncated'] === true,
  };
}
