import { KnowledgeLimit } from './oauth.types';

const listOf = (ids: unknown): string[] =>
  Array.isArray(ids) ? [...(ids as string[])] : [];

/** The stored limit as the plain object a token claim carries. A stored list
 * nothing validated may be missing or not a list: it reads as empty here, so
 * showing or copying a malformed limit does not throw. A decision about what
 * the limit allows reads it with `readStoredKnowledgeLimit` instead. */
export const toKnowledgeLimit = (
  stored: KnowledgeLimit | null | undefined,
): KnowledgeLimit | undefined =>
  stored
    ? {
        apps: listOf(stored.apps),
        recordGroups: listOf(stored.recordGroups),
        records: listOf(stored.records),
      }
    : undefined;

const LIMIT_KEYS = ['apps', 'recordGroups', 'records'] as const;

/** How many items a limit names; none (everything) is 0. */
export const knowledgeLimitSize = (
  limit: KnowledgeLimit | null | undefined,
): number =>
  limit
    ? limit.apps.length + limit.recordGroups.length + limit.records.length
    : 0;

/**
 * A limit read back from storage, where nothing has validated it. Absent or
 * null is everything. Anything else must be an object whose lists hold only
 * ids and name at least one between them, or it is `'unreadable'`: a caller
 * must refuse it rather than fall back to everything.
 */
export const readStoredKnowledgeLimit = (
  stored: unknown,
): KnowledgeLimit | undefined | 'unreadable' => {
  if (stored === undefined || stored === null) return undefined;
  if (typeof stored !== 'object' || Array.isArray(stored)) return 'unreadable';
  const raw = stored as Record<string, unknown>;
  const limit: KnowledgeLimit = { apps: [], recordGroups: [], records: [] };
  for (const key of LIMIT_KEYS) {
    const ids = raw[key];
    if (ids === undefined || ids === null) continue;
    if (
      !Array.isArray(ids) ||
      !ids.every((id) => typeof id === 'string' && id !== '')
    ) {
      return 'unreadable';
    }
    limit[key] = [...(ids as string[])];
  }
  return knowledgeLimitSize(limit) > 0 ? limit : 'unreadable';
};

/** Two limits name the same items, in any order; absent equals only absent. */
export const sameKnowledgeLimit = (
  a: KnowledgeLimit | null | undefined,
  b: KnowledgeLimit | null | undefined,
): boolean => {
  const sorted = (
    limit: KnowledgeLimit | null | undefined,
  ): KnowledgeLimit | undefined => {
    const plain = toKnowledgeLimit(limit);
    return (
      plain && {
        apps: plain.apps.sort(),
        recordGroups: plain.recordGroups.sort(),
        records: plain.records.sort(),
      }
    );
  };
  return JSON.stringify(sorted(a)) === JSON.stringify(sorted(b));
};

/** A query filter that matches an app whose stored limit is `limit` as it
 * was read, with each list in the order it was stored; none matches an absent
 * limit. A list the read filled in as empty may be absent from the stored
 * document, so an empty list also matches a missing one. A list that is not
 * a list of ids is matched as stored, so a save over it is not refused. */
export const storedKnowledgeLimitFilter = (
  limit: KnowledgeLimit | null | undefined,
): Record<string, unknown> => {
  if (!limit) return { knowledgeLimit: null };
  const filter: Record<string, unknown> = {};
  for (const key of LIMIT_KEYS) {
    const ids: unknown = limit[key];
    const empty =
      ids === undefined ||
      ids === null ||
      (Array.isArray(ids) && ids.length === 0);
    filter[`knowledgeLimit.${key}`] = empty ? { $in: [null, []] } : ids;
  }
  return filter;
};

/** Whether everything `inner` reaches is still inside `outer`. A limit
 * reaches what any of its lists names, so each list of `inner` must sit in
 * the same list of `outer`. Absent `outer` holds anything; absent `inner`
 * reaches everything, so only an absent `outer` holds it. An item moved from
 * one list to another (a folder dropped once its whole app is named) counts
 * as outside: answering that needs the graph, and refusing is the safe
 * side. */
export const isKnowledgeLimitWithin = (
  inner: KnowledgeLimit | null | undefined,
  outer: KnowledgeLimit | null | undefined,
): boolean => {
  if (!outer) {
    return true;
  }
  if (!inner) {
    return false;
  }
  const contains = (ids: string[], allowed: string[]): boolean => {
    const set = new Set(allowed);
    return ids.every((id) => set.has(id));
  };
  return (
    contains(inner.apps, outer.apps) &&
    contains(inner.recordGroups, outer.recordGroups) &&
    contains(inner.records, outer.records)
  );
};

/**
 * Whether a verified caller's token is limited to certain knowledge: a personal access token's limit as stored now
 * (null: none), or an OAuth app token's signed limit; the auth middleware sets one or the other. A limit that names
 * nothing is still a limit.
 */
export const hasKnowledgeLimit = (
  user: Record<string, unknown> | undefined,
): boolean =>
  [user?.['knowledgeLimit'], user?.['oauthAppKnowledgeLimit']].some(
    (limit) => typeof limit === 'object' && limit !== null,
  );
