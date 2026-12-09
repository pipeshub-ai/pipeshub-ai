import type {
  IAppliedFilterNode,
  IAppliedFilters,
} from '../types/conversation.interfaces';

const SCOPE_KEYS = [
  'apps',
  'kb',
  'recordGroups',
  'records',
  'recordsExact',
] as const;

/**
 * The scope a `user_query` is stored with, which is what the chat UI restores when the chat is reopened.
 *
 * The UI sends `appliedFilters` (ids with the names its pills show); that is stored as sent. An API
 * caller sends only `filters`; the ids the turn ran with are stored, so the UI reopens the chat with the
 * same narrowing. A turn with neither (or with `filters: {}`) stores none, which reads back as "the
 * agent's own knowledge". Storing empty lists instead would read back as "every source switched off".
 */
export const storedScopeOf = (body: {
  appliedFilters?: IAppliedFilters;
  filters?: unknown;
}): IAppliedFilters | undefined => {
  if (body.appliedFilters) return body.appliedFilters;
  const filters = body.filters;
  if (
    filters === null ||
    typeof filters !== 'object' ||
    Array.isArray(filters)
  ) {
    return undefined;
  }
  const scope: IAppliedFilters = {};
  let narrowed = false;
  for (const key of SCOPE_KEYS) {
    const ids = (filters as Record<string, unknown>)[key];
    if (!Array.isArray(ids)) continue;
    narrowed = true;
    // Only the id is known here; the UI looks the names up when it shows the selection.
    scope[key] = ids
      .filter((id): id is string => typeof id === 'string' && id !== '')
      .map((id) => {
        const node: Pick<IAppliedFilterNode, 'id'> = { id };
        return node as IAppliedFilterNode;
      });
  }
  return narrowed ? scope : undefined;
};

/** `{ appliedFilters }` for a durable run's question, or nothing when it ran without a scope (see `storedScopeOf`). */
export const appliedScopeOf = (input: {
  appliedFilters?: Record<string, unknown>;
  filters?: unknown;
}): { appliedFilters?: Record<string, unknown> } => {
  const scope = storedScopeOf({
    appliedFilters: input.appliedFilters as IAppliedFilters | undefined,
    filters: input.filters,
  });
  return scope === undefined
    ? {}
    : { appliedFilters: scope as Record<string, unknown> };
};
