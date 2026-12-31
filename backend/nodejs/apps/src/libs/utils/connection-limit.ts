/** What a connected app (an OAuth app or a personal access token) may see. */
export interface ConnectionLimit {
  apps: string[];
  recordGroups: string[];
  records: string[];
}

const idList = (v: unknown): string[] =>
  Array.isArray(v)
    ? v.filter((i): i is string => typeof i === 'string' && i !== '')
    : [];

/**
 * The connected-app limit of an authenticated request's user: a personal access token's or an OAuth app's, `null`
 * when there is none. A limit of the wrong shape limits to nothing, never to everything.
 */
export const connectionLimitOf = (user: unknown): ConnectionLimit | null => {
  const u = user as
    { knowledgeLimit?: unknown; oauthAppKnowledgeLimit?: unknown } | undefined;
  const limit = u?.knowledgeLimit ?? u?.oauthAppKnowledgeLimit;
  if (limit === undefined || limit === null) return null;
  const l = (typeof limit === 'object' ? limit : {}) as Record<string, unknown>;
  return {
    apps: idList(l.apps),
    recordGroups: idList(l.recordGroups),
    records: idList(l.records),
  };
};

/** The reason Python gives for the same refusal (`selection_scope.CONNECTION_OUTSIDE_MESSAGE`). */
export const CONNECTION_OUTSIDE_MESSAGE =
  'This item is not shared with this connected app. To change what the app can see, ' +
  'connect it again or create a new token.';

/** The reason Python gives for the same refusal (`connection_limit.CANNOT_ADD_SOURCE_MESSAGE`). */
export const CANNOT_ADD_SOURCE_MESSAGE =
  'This connected app is limited to some of your sources, so it cannot add a new one. ' +
  'Add it in PipesHub, or use a token without a limit.';
