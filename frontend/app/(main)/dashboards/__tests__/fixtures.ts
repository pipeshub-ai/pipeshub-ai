import type { OwnDashboard, DashboardDefinition, ResultsAnswer, TileDefinition, TileResult } from '../types';

/** Words nobody but the author, a source or the server could have written: they must never reach a log. */
export const SECRET = {
  dashboardTitle: 'Zanzibar launch',
  tileTitle: 'Late in Zanzibar',
  filterValue: 'zanzibar-label',
  rowTitle: 'Pay the Zanzibar supplier',
};

export const PERSON_IDS = { person: { role: 'assignee', ids: ['p-9'] } };

export function tile(over: Partial<TileDefinition> & { id: string }): TileDefinition {
  return { type: 'number', title: `Tile ${over.id}`, width: 'third', query: 'plain', ...over };
}

export function definition(tiles: TileDefinition[], over: Partial<DashboardDefinition> = {}): DashboardDefinition {
  return {
    schemaVersion: 1,
    title: SECRET.dashboardTitle,
    timezone: 'viewer',
    refreshSeconds: 300,
    queries: {
      plain: { where: [{ field: 'labels', in: [SECRET.filterValue] }] },
      keyed: { where: [PERSON_IDS] },
      keyed_b: { where: [{ container: { ids: ['c-1'] } }] },
      keyed_c: { where: [{ parent: { ids: ['r-1'] } }] },
    },
    tiles,
    ...over,
  };
}

const SENTENCE = [
  { text: 'The number of records where labels is ', kind: 'plain' as const },
  { text: SECRET.filterValue, kind: 'value' as const },
];

/** `requests`: the groups of the server, which marks those of a query called `keyed…`. */
export function dashboard(tiles: TileDefinition[], over: Partial<OwnDashboard> & { requests?: string[][]; refreshSeconds?: number | null } = {}): OwnDashboard {
  const { requests, refreshSeconds = 300, ...rest } = over;
  return {
    id: 'd-1',
    relation: 'owner',
    version: 3,
    shareRevision: 0,
    sharingAvailable: true,
    definition: definition(tiles, { refreshSeconds }),
    description: {
      tiles: tiles.map((t) => ({ tile: t.id, status: 'ok' as const, namesNothingYouCanOpen: false, sentence: t.type === 'text' ? [] : SENTENCE })),
      requests: (requests ?? [tiles.map((t) => t.id)]).map((ids) => ({
        tiles: ids, keyed: ids.some((id) => tiles.find((t) => t.id === id)?.query?.startsWith('keyed') ?? false),
      })),
    },
    ...rest,
  };
}

export function result(id: string, over: Partial<TileResult> = {}): TileResult {
  return { tile: id, type: 'number', status: 'ok', reason: null, value: 7, total: 7, ...over };
}

export function answer(tiles: TileResult[], over: Partial<ResultsAnswer> = {}): ResultsAnswer {
  return { tiles, timezone: 'Europe/Berlin', timezoneOf: 'viewer', narrowed: false, ...over };
}

export const failure = (statusCode?: number, more: Record<string, unknown> = {}) => ({ type: 'SERVER_ERROR', message: 'boom', statusCode, ...more });

/** A promise settled from outside. */
export function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}
