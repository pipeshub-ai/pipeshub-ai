/**
 * Who may be served a memory item, decided on the item's place and the run's place only (memory v2, design 3.2 and
 * 3.10). Pure: the serve gate reads the descriptors and switches and calls these.
 *
 * The audience rule: an item is served into a run only if the audience of the run's conversation is a subset of the
 * audience of the conversation that holds the item; the author is always in the audience of their own statement.
 * The test is syntactic, on descriptors, never on expanded members, so it never passes where the two sets are not
 * provably nested, and denies some true subsets, which is the safe direction.
 */
import type { AudienceDescriptor } from '../../../libs/repositories/conversation';

import type {
  MemoryItemOrigin,
  MemoryItemStatus,
  MemoryScopeKind,
  MemoryServePath,
} from '../contracts/generated/ext/pipeshub/enums';
import type { PipeshubMemoryScopeRef } from '../contracts/generated/ext/pipeshub';

export { MEMORY_ITEM_STATUSES } from '../contracts/generated/ext/pipeshub/enums';
export type { MemoryItemOrigin, MemoryItemStatus };
export type ScopeKind = MemoryScopeKind;
export type ScopeRef = PipeshubMemoryScopeRef;
export type ServePath = MemoryServePath;

/** The run a memory would be served into. */
export interface ServeSubject {
  orgId: string;
  actorId: string;
  /** Null for the built-in assistant. */
  agentKey: string | null;
  /** The run's conversation; absent on the export path, which serves no run. */
  sessionId?: string;
  path: ServePath;
}

/** One holder of an item as the conversation store says it is now. */
export interface HeldItem {
  scope: ScopeRef;
  authorId: string;
  holderSessionId: string;
  /** The project the holder's conversation is in, open to it or private to its owner. */
  holderProjectId: string | null;
  holderAudience: AudienceDescriptor;
  /** An assistant's answer: its asker is not counted a reader of it, since its words are not their statement. */
  answer?: boolean;
}

/** What the gate knows about the run's conversation and the run's agent, read for this call. */
export interface RunPlace {
  /** The run's conversation's audience now; absent on the export path. */
  audience?: AudienceDescriptor;
  /** The org's policy lets agent-wide memories be served. */
  agentMemoryOn: boolean;
  /**
   * The person's memory may reach this run's agent: the built-in assistant, an agent the person owns and published the
   * running version of, or one they opted in for at that version (`PersonalAgentConsent`).
   */
  agentMayReadPerson: boolean;
}

/** An edition's membership check for shared scopes; unbound, they are never served. */
export type SharedScopeMembership = (scope: ScopeRef) => boolean;

/**
 * Whether the run's audience is provably within the holder's: every person and team that can read the run's
 * conversation can read the holder's, counting the author as a reader of their own statement.
 */
export function audienceContains(
  run: AudienceDescriptor,
  holder: AudienceDescriptor,
  authorId: string,
): boolean {
  const people = new Set([holder.owner, authorId, ...holder.shareUsers]);
  const teams = new Set(holder.shareTeams);
  return (
    people.has(run.owner) &&
    run.shareUsers.every((user) => people.has(user)) &&
    run.shareTeams.every((team) => teams.has(team)) &&
    (run.openProject === undefined || run.openProject === holder.openProject)
  );
}

export type ScopeRefusal = 'scope' | 'audience' | 'agent_consent';

const runWithinHolder = (place: RunPlace, item: HeldItem): boolean =>
  place.audience !== undefined &&
  audienceContains(
    place.audience,
    item.holderAudience,
    item.answer === true ? item.holderAudience.owner : item.authorId,
  );

/**
 * The rule table of design 3.10, for one holder of an item: null when it may be served, else why not. A scope
 * filter a caller adds can only narrow what this allows.
 */
export function mayServe(
  subject: ServeSubject,
  place: RunPlace,
  item: HeldItem,
  shared?: SharedScopeMembership,
): ScopeRefusal | null {
  const own = item.authorId === subject.actorId;
  switch (item.scope.kind) {
    case 'conversation':
      return own &&
        subject.sessionId !== undefined &&
        item.scope.id === subject.sessionId &&
        item.holderSessionId === subject.sessionId
        ? null
        : 'scope';
    case 'agent':
      if (
        subject.path === 'export' ||
        !place.agentMemoryOn ||
        subject.agentKey === null ||
        item.scope.id !== subject.agentKey
      )
        return 'scope';
      return runWithinHolder(place, item) ? null : 'audience';
    case 'person':
    case 'project':
      if (!own) return 'scope';
      if (subject.path === 'export') return null;
      if (!place.agentMayReadPerson) return 'agent_consent';
      // A project-scope item lives in that project's conversations; a holder elsewhere is not its place.
      if (
        item.scope.kind === 'project' &&
        item.holderProjectId !== item.scope.id
      )
        return 'scope';
      return runWithinHolder(place, item) ? null : 'audience';
    case 'team':
    case 'product':
    case 'org':
      return subject.path !== 'export' && shared?.(item.scope) === true
        ? null
        : 'scope';
  }
}

/** An item's own facts that decide which paths may carry it (design 3.6's table). */
export interface ItemNature {
  status: MemoryItemStatus;
  origin: MemoryItemOrigin;
  /** Whose words: the person's own message, or an assistant's answer. */
  speaker: 'person' | 'assistant';
  /** The label's integrity; absent means unknown, which a hook never takes as clean. */
  integrity?: 'first_party' | 'external';
}

const NEVER_SERVED: readonly MemoryItemStatus[] = [
  'proposed',
  'hidden',
  'suspended',
  'erased',
];
const TOOL_ONLY: readonly MemoryItemStatus[] = ['stale', 'superseded'];

/** Whether `path` may carry an item of this nature at all, before any audience check. */
export function pathAllows(path: ServePath, nature: ItemNature): boolean {
  if (nature.status === 'erased') return false;
  if (path === 'export') return true;
  if (NEVER_SERVED.includes(nature.status)) return false;
  if (path === 'tool') return true;
  // A packet passage is quoted evidence of what was said, never a card that counts as the person's claim, so it may be
  // of unknown origin (no entry point sends paste marks yet); the packet marks it so and the reader cites, never infers.
  // An answer may ride it only as the assistant's words, under the serve gate's own rule for answers.
  const origins: readonly MemoryItemOrigin[] =
    path === 'packet' ? ['typed', 'unknown'] : ['typed'];
  return (
    !TOOL_ONLY.includes(nature.status) &&
    origins.includes(nature.origin) &&
    (nature.speaker === 'person' || path === 'packet') &&
    nature.integrity === 'first_party'
  );
}
