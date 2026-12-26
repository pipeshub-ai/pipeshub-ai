import type {
  IAppliedFilterNode,
  IAppliedFilters,
} from '../types/conversation.interfaces';
import { namedByAsker } from '../../../libs/utils/applied-filters';
import {
  TURN_DATE_KEYS,
  turnDatesOf,
} from '../../../libs/validators/turn-dates';

/** The lists of a scope: the sources a question was asked with, by kind. */
export const SCOPE_KEYS = [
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

/** The filter keys that select below app level: the only keys whose ids a project search can carry. */
export type ProjectSearchSelectionKey =
  'recordGroups' | 'records' | 'recordsExact';

/** Per selection key, the ids a search run inside a project keeps though the project does not list them. */
export type ProjectSearchCarriedIds = (
  filters: Record<string, unknown>,
) => Partial<Record<ProjectSearchSelectionKey, readonly string[]>>;

let projectSearchCarriedIds: ProjectSearchCarriedIds = () => ({});

/**
 * Lets an edition keep, on a search run inside a project, ids it added to `filters` for its own search; every other
 * id the project does not list is dropped. The search route sends no project bound, so name only ids that the search
 * service removes from the selection before retrieval: an id named here that is a record id would reach past the
 * project. By default none are kept. Returns the function it replaces.
 */
export const registerProjectSearchCarriedIds = (
  carried: ProjectSearchCarriedIds,
): ProjectSearchCarriedIds => {
  const previous = projectSearchCarriedIds;
  projectSearchCarriedIds = carried;
  return previous;
};

/** The ids a project search keeps unlisted (see `registerProjectSearchCarriedIds`), read from a copy the function cannot change. */
export const projectSearchCarriedIdsOf = (
  filters: Record<string, unknown>,
): Partial<Record<ProjectSearchSelectionKey, readonly string[]>> =>
  projectSearchCarriedIds(
    Object.fromEntries(
      Object.entries(filters).map(([key, value]) => [
        key,
        Array.isArray(value) ? (value as unknown[]).slice() : value,
      ]),
    ),
  );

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
  createdAfter?: string;
  createdBefore?: string;
  modifiedAfter?: string;
  modifiedBefore?: string;
}): IAppliedFilters | undefined => {
  // The date bounds stored are the ones the turn ran with (its own fields), whatever the chips said: a replay
  // must not show a bound the search never held to, nor lose one it did.
  const dates = turnDatesOf(body);
  const hasDates = Object.keys(dates).length > 0;
  const sent = body.appliedFilters;
  if (sent) {
    if (!hasDates && !TURN_DATE_KEYS.some((key) => sent[key] !== undefined)) {
      return sent;
    }
    const {
      createdAfter: _createdAfter,
      createdBefore: _createdBefore,
      modifiedAfter: _modifiedAfter,
      modifiedBefore: _modifiedBefore,
      ...rest
    } = sent;
    return { ...rest, ...dates };
  }
  const filters = body.filters;
  if (
    filters === null ||
    typeof filters !== 'object' ||
    Array.isArray(filters)
  ) {
    return hasDates ? { ...dates } : undefined;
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
  Object.assign(scope, dates);
  return narrowed || hasDates ? scope : undefined;
};

/** `{ appliedFilters }` for a durable run's question, or nothing when it ran without a scope (see `storedScopeOf`). */
export const appliedScopeOf = (input: {
  appliedFilters?: Record<string, unknown>;
  filters?: unknown;
  createdAfter?: string;
  createdBefore?: string;
  modifiedAfter?: string;
  modifiedBefore?: string;
}): { appliedFilters?: Record<string, unknown> } => {
  const scope = storedScopeOf({
    appliedFilters: input.appliedFilters,
    filters: input.filters,
    createdAfter: input.createdAfter,
    createdBefore: input.createdBefore,
    modifiedAfter: input.modifiedAfter,
    modifiedBefore: input.modifiedBefore,
  });
  return scope === undefined
    ? {}
    : { appliedFilters: scope as Record<string, unknown> };
};

/**
 * What the asker brings to an agent's chat with this question: the sources named with @ (records, folders, collections
 * and apps) and the attached files, as `broughtByAsker` reads them off the stored question. A file the turn makes opens
 * for its asker only with these, whoever the run reads them as.
 */
export const broughtWithQuestion = (
  input: Parameters<typeof appliedScopeOf>[0] & { attachments?: unknown },
): string[] => {
  const { appliedFilters } = appliedScopeOf(input);
  const named = (namedByAsker(appliedFilters) ?? {}) as Record<string, unknown>;
  const lists = [
    ...SCOPE_KEYS.map((key) => [named[key], 'id'] as const),
    [input.attachments, 'recordId'] as const,
  ];
  const ids = lists.flatMap(([nodes, field]) =>
    Array.isArray(nodes)
      ? nodes.map((node) => (node as Record<string, unknown> | null)?.[field])
      : [],
  );
  return [
    ...new Set(
      ids.filter((id): id is string => typeof id === 'string' && id !== ''),
    ),
  ];
};
