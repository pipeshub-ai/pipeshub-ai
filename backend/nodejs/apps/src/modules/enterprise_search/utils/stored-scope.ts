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

/** `recordIds` limits the turn the way `filters.records` does: the AI backend reads only the filter. */
export const filtersWithRecordIds = (
  body: Record<string, unknown>,
): Record<string, unknown> => {
  const filters = (body.filters as Record<string, unknown> | undefined) ?? {};
  const recordIds: unknown[] = Array.isArray(body.recordIds)
    ? body.recordIds
    : [];
  if (recordIds.length === 0) return filters;
  const records: unknown[] = Array.isArray(filters.records)
    ? filters.records
    : [];
  return { ...filters, records: [...new Set([...records, ...recordIds])] };
};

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
 *
 * `recordIds` limited the turn too, so they are stored among `records`. People and entity filters sent without what the
 * page stores for them can't be repeated from here: `limitedFurther` says that there were some.
 *
 * A question in a project also says whether its sources were narrowed (`narrowed`), as the UI's does: empty lists
 * are the whole project there, or none of its sources with `noSources`, and the lists alone can't tell a follow-up.
 */
export const storedScopeOf = (
  body: ScopeBody & { noSources?: unknown },
  inProject = false,
): IAppliedFilters | undefined => {
  const scope = withFurtherLimits(scopeSentWith(body), body.filters);
  if (!inProject || scope?.narrowed !== undefined) return scope;
  if (body.noSources === true)
    return { apps: [], kb: [], ...scope, narrowed: true };
  // The page's own lists are stored as sent: on a row of an older page, empty ones mean every source turned off.
  if (body.appliedFilters || !scope) return scope;
  return {
    // Limited by dates, people or entity filters alone: the whole project, which no lists would not say.
    ...(!SCOPE_KEYS.some((key) => scope[key]) && { apps: [], kb: [] }),
    ...scope,
    narrowed: SCOPE_KEYS.some((key) => (scope[key]?.length ?? 0) > 0),
  };
};

interface PeopleClause {
  roles?: readonly string[];
  ids?: readonly string[];
  emails?: readonly string[];
  self?: boolean;
}

/** One clause as a comparable string; a stored one holds no emails and no `self`, so a clause with either differs. */
const clauseKey = ({ roles, ids, emails, self }: PeopleClause): string =>
  JSON.stringify([
    [...new Set(roles)].sort(),
    [...new Set(ids)].sort(),
    [...new Set(emails)].sort(),
    self === true,
  ]);

const withFurtherLimits = (
  scope: IAppliedFilters | undefined,
  filters: unknown,
): IAppliedFilters | undefined => {
  const { people, entityFilters } = (filters ?? {}) as Record<string, unknown>;
  const stored = new Set(scope?.people?.map(clauseKey));
  const unstoredPeople =
    Array.isArray(people) &&
    (people as PeopleClause[]).some((clause) => !stored.has(clauseKey(clause)));
  return unstoredPeople || entityFilters != null
    ? { ...scope, limitedFurther: true }
    : scope;
};

interface ScopeBody {
  appliedFilters?: IAppliedFilters;
  recordIds?: unknown;
  filters?: unknown;
  createdAfter?: string;
  createdBefore?: string;
  modifiedAfter?: string;
  modifiedBefore?: string;
}

/** Ids as stored lists: only the id is known here; the UI looks the names up when it shows the selection. */
const listsOf = (chosen: Record<string, unknown>): IAppliedFilters =>
  Object.fromEntries(
    SCOPE_KEYS.flatMap((key) => {
      const ids: unknown = chosen[key];
      if (!Array.isArray(ids)) return [];
      return [
        [
          key,
          (ids as unknown[])
            .filter((id): id is string => typeof id === 'string' && id !== '')
            .map((id): IAppliedFilterNode => ({ id })),
        ],
      ];
    }),
  );

/** The page's own scope with the `recordIds` sent beside it; as sent without any. */
const withRecordIds = (
  sent: IAppliedFilters,
  body: ScopeBody,
): IAppliedFilters => {
  const ids = new Set(
    (Array.isArray(body.recordIds) ? (body.recordIds as unknown[]) : []).filter(
      (id): id is string => typeof id === 'string' && id !== '',
    ),
  );
  if (ids.size === 0) return sent;
  // Lists nobody narrowed are only what was shown: the turn ran with the ids it sent.
  if (sent.narrowed === false) {
    const shown = Object.entries(sent).filter(
      ([key]) => !(SCOPE_KEYS as readonly string[]).includes(key),
    );
    return {
      ...(Object.fromEntries(shown) as IAppliedFilters),
      ...listsOf(scopeFiltersView(filtersWithRecordIds({ ...body }))),
      narrowed: true,
    };
  }
  // One that is only named with @ is picked for the chat as well now.
  const records = (sent.records ?? []).map((node) =>
    node.mentioned === true && ids.has(node.id)
      ? { ...node, picked: true }
      : node,
  );
  const listed = new Set(records.map((node) => node.id));
  const added = [...ids].filter((id) => !listed.has(id)).map((id) => ({ id }));
  return {
    ...sent,
    records: [...records, ...added],
    ...(sent.narrowed !== undefined && { narrowed: true }),
  };
};

const scopeSentWith = (body: ScopeBody): IAppliedFilters | undefined => {
  // The date bounds stored are the ones the turn ran with (its own fields), whatever the chips said: a replay
  // must not show a bound the search never held to, nor lose one it did.
  const dates = turnDatesOf(body);
  const hasDates = Object.keys(dates).length > 0;
  const sent = body.appliedFilters && withRecordIds(body.appliedFilters, body);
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
  const chosen = scopeFiltersView(filtersWithRecordIds({ ...body }));
  const scope = listsOf(chosen);
  const narrowed = Object.keys(scope).length > 0;
  Object.assign(scope, dates);
  return narrowed || hasDates ? scope : undefined;
};

/** `{ appliedFilters }` for a durable run's question, or nothing when it ran without a scope (see `storedScopeOf`). */
export const appliedScopeOf = (input: {
  appliedFilters?: Record<string, unknown>;
  recordIds?: unknown;
  filters?: unknown;
  createdAfter?: string;
  createdBefore?: string;
  modifiedAfter?: string;
  modifiedBefore?: string;
}): { appliedFilters?: Record<string, unknown> } => {
  const scope = storedScopeOf({
    appliedFilters: input.appliedFilters,
    recordIds: input.recordIds,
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
