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

export const SCOPE_KINDS = [
  'person',
  'conversation',
  'agent',
  'project',
  'team',
  'product',
  'org',
] as const;
export type ScopeKind = (typeof SCOPE_KINDS)[number];

/** Bound in an edition that keeps shared scopes; this edition serves none of them. */
export const SHARED_SCOPE_KINDS: readonly ScopeKind[] = [
  'team',
  'product',
  'org',
];

export interface ScopeRef {
  kind: ScopeKind;
  id: string;
}

/** Hook: pushed into a run. Tool: a call the model made. Export: the person's own data, fed to no model. */
export type ServePath = 'hook' | 'tool' | 'export';

/** The one status enum over claims and kept memories (design 3.3). */
export const MEMORY_ITEM_STATUSES = [
  'proposed',
  'kept',
  'hidden',
  'superseded',
  'stale',
  'unverified',
  'suspended',
  'erased',
] as const;
export type MemoryItemStatus = (typeof MEMORY_ITEM_STATUSES)[number];

export type MemoryItemOrigin =
  'typed' | 'pasted' | 'attached' | 'imported' | 'derived' | 'unknown';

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
}

/** What the gate knows about the run's conversation and the run's agent, read for this call. */
export interface RunPlace {
  /** The run's conversation's audience now; absent on the export path. */
  audience?: AudienceDescriptor;
  /** The org's policy lets agent-wide memories be served. */
  agentMemoryOn: boolean;
  /** The person's memory may reach this run's agent: the built-in assistant, or an agent the person opted in for. */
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
      return subject.path !== 'export' &&
        place.agentMemoryOn &&
        subject.agentKey !== null &&
        item.scope.id === subject.agentKey
        ? null
        : 'scope';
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
      return place.audience !== undefined &&
        audienceContains(place.audience, item.holderAudience, item.authorId)
        ? null
        : 'audience';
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
  return (
    !TOOL_ONLY.includes(nature.status) &&
    nature.origin === 'typed' &&
    nature.speaker === 'person' &&
    nature.integrity === 'first_party'
  );
}
