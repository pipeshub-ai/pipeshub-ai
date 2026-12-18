import type {
  ChatKnowledgeFilters,
  RecordPerson,
  SearchPeopleClause,
  SearchResultItem,
  SearchResultMetadata,
} from '@/chat/types';
import { MAX_PEOPLE_PER_CLAUSE } from '@/chat/stores/composer-filters-store';

/** What a person picked to narrow the results on screen. Values in a key are "any of"; keys combine with AND. */
export interface ResultNarrowing {
  sources: string[];
  authorIds: string[];
  modifierIds: string[];
}

export const EMPTY_NARROWING: ResultNarrowing = Object.freeze({
  sources: [],
  authorIds: [],
  modifierIds: [],
}) as ResultNarrowing;

export type NarrowKey = keyof ResultNarrowing;

/** How many filters are set: one per key, whatever the number of values in it. */
export function narrowingCount(n: ResultNarrowing): number {
  return (
    (n.sources.length ? 1 : 0) +
    (n.authorIds.length ? 1 : 0) +
    (n.modifierIds.length ? 1 : 0)
  );
}

/** The key a Source filter value stands for: the connector type, so two results from one app share one option. */
export const sourceKeyOf = (m: Pick<SearchResultMetadata, 'connector'>): string => m.connector ?? '';

/** Results that pass every set filter except `skip`. */
export function narrowResults<T extends SearchResultItem>(results: T[], n: ResultNarrowing, skip?: NarrowKey): T[] {
  const sources = skip !== 'sources' && n.sources.length ? new Set(n.sources) : null;
  const authors = skip !== 'authorIds' && n.authorIds.length ? new Set(n.authorIds) : null;
  const modifiers = skip !== 'modifierIds' && n.modifierIds.length ? new Set(n.modifierIds) : null;
  return results.filter((r) => {
    const m = r.metadata;
    if (sources && !sources.has(sourceKeyOf(m))) return false;
    // A result whose source records nobody cannot match a people filter: it fails rather than slipping through.
    if (authors && !(m.author && authors.has(m.author.id))) return false;
    if (modifiers && !(m.lastModifiedBy && modifiers.has(m.lastModifiedBy.id))) return false;
    return true;
  });
}

export interface PersonChoice {
  person: RecordPerson;
  /** Results among the others' matches that name this person, for ordering only. */
  count: number;
}

/**
 * The people a people filter offers: only people named on the fetched results, which the reader can already open.
 * The reader first, then by how many results name them, then by name.
 */
export function peopleOn(
  results: SearchResultItem[],
  pick: (m: SearchResultMetadata) => RecordPerson | null | undefined,
  narrowing: ResultNarrowing,
  skip: 'authorIds' | 'modifierIds',
): PersonChoice[] {
  const people = new Map<string, RecordPerson>();
  for (const r of results) {
    const p = pick(r.metadata);
    if (p && p.id && p.name && !people.has(p.id)) people.set(p.id, p);
  }
  const counts = new Map<string, number>();
  for (const r of narrowResults(results, narrowing, skip)) {
    const p = pick(r.metadata);
    if (p) counts.set(p.id, (counts.get(p.id) ?? 0) + 1);
  }
  return [...people.values()]
    .map((person) => ({ person, count: counts.get(person.id) ?? 0 }))
    .sort(
      (a, b) =>
        Number(!!b.person.isCurrentUser) - Number(!!a.person.isCurrentUser) ||
        b.count - a.count ||
        a.person.name.localeCompare(b.person.name),
    );
}

/**
 * Results that pass every other filter but are hidden only because they name no author (or no last modifier) while
 * that filter is set. Without saying so, "3 of 40" reads as a bug.
 */
export function hiddenForNoPerson<T extends SearchResultItem>(results: T[], n: ResultNarrowing): T[] {
  if (!n.authorIds.length && !n.modifierIds.length) return [];
  const rest = narrowResults(results, { ...n, authorIds: [], modifierIds: [] });
  return rest.filter(
    (r) => (n.authorIds.length > 0 && !r.metadata.author) || (n.modifierIds.length > 0 && !r.metadata.lastModifiedBy),
  );
}

/** Two narrowings set the same filters (order of values aside). */
export function sameNarrowing(a: ResultNarrowing, b: ResultNarrowing): boolean {
  const set = (xs: string[]) => [...xs].sort().join('\u0001');
  return (
    set(a.sources) === set(b.sources) &&
    set(a.authorIds) === set(b.authorIds) &&
    set(a.modifierIds) === set(b.modifierIds)
  );
}

export { MAX_PEOPLE_PER_CLAUSE };

const SCOPE_KEYS = ['apps', 'kb', 'recordGroups', 'records', 'recordsExact'] as const;

export interface NarrowedSearchFields {
  filters: Partial<ChatKnowledgeFilters>;
}

export interface NarrowedSearch {
  fields: NarrowedSearchFields;
  /** The Source filter could not be sent within the search's scope, so the page narrows the answer by source. */
  sourcesInBrowser: boolean;
}

/**
 * The request fields that ask the server for the same filters over everything: `filters.people` (Author is the
 * `author` role, Last modified by `editor`, at most 20 each).
 *
 * The search's own scope is never widened and an empty list is never sent. A Source becomes the apps of the
 * results that showed it only where that narrows the scope: inside an app scope it is the intersection, and
 * `null` (nothing can match, ask nothing) when that is empty. Where it cannot be sent (an upload, or a scope by
 * collection or record that apps would add to), the page narrows the answer by source itself.
 *
 * Inside a project, `projectApps` are the apps it lists whole. A source among them is sent as above. One the project
 * reaches only through some of its folders or records is not: a whole app cannot stand for them, so the project's
 * scope is sent as it was. Either way the page narrows by source too, since the server always adds the project's
 * own files.
 */
export function narrowingToSearchFields(
  base: ChatKnowledgeFilters,
  n: ResultNarrowing,
  results: SearchResultItem[],
  projectApps?: readonly string[],
): NarrowedSearch | null {
  const filters: NarrowedSearchFields['filters'] = {};
  for (const key of SCOPE_KEYS) {
    const value = base[key];
    if (Array.isArray(value) && value.length) filters[key] = [...value];
  }
  // The search's own people stay: a clause is ANDed with them, never widened.
  const people: SearchPeopleClause[] = (base.people ?? []).map((c) => ({ roles: [...c.roles], ids: [...c.ids] }));
  const capped = (ids: string[]) => [...new Set(ids)].slice(0, MAX_PEOPLE_PER_CLAUSE);
  if (n.authorIds.length) people.push({ roles: ['author'], ids: capped(n.authorIds) });
  if (n.modifierIds.length) people.push({ roles: ['editor'], ids: capped(n.modifierIds) });
  if (people.length) filters.people = people;

  let sourcesInBrowser = false;
  if (n.sources.length) {
    const picked = results.filter((r) => n.sources.includes(sourceKeyOf(r.metadata)));
    const allHaveApps = picked.length > 0 && picked.every((r) => r.metadata.origin !== 'UPLOAD' && !!r.metadata.connectorId);
    const apps = [...new Set(picked.map((r) => r.metadata.connectorId as string))];
    const scopedOtherwise = Boolean(base.kb?.length || base.recordGroups?.length || base.records?.length || base.recordsExact?.length);
    const partOfProjectApp = projectApps !== undefined && !apps.every((a) => projectApps.includes(a));
    if (!allHaveApps || scopedOtherwise || partOfProjectApp) {
      sourcesInBrowser = true;
    } else if (base.apps?.length) {
      const inScope = apps.filter((a) => base.apps.includes(a));
      if (inScope.length === 0) return null;
      filters.apps = inScope;
    } else {
      filters.apps = apps;
    }
    if (projectApps !== undefined) sourcesInBrowser = true;
  }

  return { fields: { filters }, sourcesInBrowser };
}

/** The first search fetches this many results, so filters can narrow them without searching again. */
export const SEARCH_FETCH_LIMIT = 50;
/** Results shown at first, and how many more each "Show more" adds. */
export const SEARCH_PAGE_SIZE = 10;
