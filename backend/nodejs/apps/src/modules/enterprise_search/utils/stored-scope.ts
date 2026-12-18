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

/** What a stored scope reads from a turn's `filters`: the lists its caller chose. */
export type ScopeFiltersView = (
  filters: Record<string, unknown>,
) => Record<string, unknown>;

let scopeFiltersView: ScopeFiltersView = (filters) => filters;

/**
 * Lets an edition keep ids it added to `filters` for its own search off the stored scope (a reopened chat
 * replays the stored scope, so an added id would come back as if the caller had chosen it). By default the
 * filters are read as sent. Returns the view it replaces.
 */
export const registerScopeFiltersView = (
  view: ScopeFiltersView,
): ScopeFiltersView => {
  const previous = scopeFiltersView;
  scopeFiltersView = view;
  return previous;
};

/**
 * `filters` as its caller chose them: without the ids a build added for its own search (see `registerScopeFiltersView`).
 * A view claims only ids its build's own search reads and removes before the retrieval scope is built: the ids stay in
 * the outgoing filters, and a project chat then searches the whole project around them.
 */
export const chosenFiltersOf = (
  filters: Record<string, unknown>,
): Record<string, unknown> => scopeFiltersView(filters);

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
  const chosen = scopeFiltersView(filters as Record<string, unknown>);
  const scope: IAppliedFilters = {};
  let narrowed = false;
  for (const key of SCOPE_KEYS) {
    const ids = chosen[key];
    if (!Array.isArray(ids)) continue;
    narrowed = true;
    // Only the id is known here; the UI looks the names up when it shows the selection.
    scope[key] = ids
      .filter((id): id is string => typeof id === 'string' && id !== '')
      .map((id): IAppliedFilterNode => ({ id }));
  }
  return narrowed ? scope : undefined;
};

/** `{ appliedFilters }` for a durable run's question, or nothing when it ran without a scope (see `storedScopeOf`). */
export const appliedScopeOf = (input: {
  appliedFilters?: Record<string, unknown>;
  filters?: unknown;
}): { appliedFilters?: Record<string, unknown> } => {
  const scope = storedScopeOf({
    appliedFilters: input.appliedFilters,
    filters: input.filters,
  });
  return scope === undefined
    ? {}
    : { appliedFilters: scope as Record<string, unknown> };
};
