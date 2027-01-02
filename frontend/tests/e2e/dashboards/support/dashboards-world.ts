/**
 * The signed-in app with dashboards on and every answer of their API served by the spec (page.route): no stack, no store.
 * The shapes are those of app/(main)/dashboards/types.ts.
 */
import type { Page } from '@playwright/test';
import type { Dashboard, ResultsRequest, TileDefinition, TileResult, TileRow } from '../../../../app/(main)/dashboards/types';
import { ME, json, serveChatShell } from '../../author-filters/support/chat-shell';

export interface ServedTile {
  definition: Omit<TileDefinition, 'id'>;
  /** What it answers; null: the page never asks. `slow` never answers. */
  result: Partial<TileResult> | 'slow' | null;
  /** The pages after the first one of a table, which then ends; its result names them with the mark `next`. */
  later?: TileRow[][];
  description?: Record<string, unknown>;
}

export interface World {
  /** Bodies of the requests for results, in order. */
  asked: ResultsRequest[];
  /** From now on every request for results gets this status instead of an answer; null puts the answers back. */
  failWith: (status: number | null) => void;
  /** From now on no request for results is answered, until what this gives back is called. */
  hold: () => () => void;
  /** The same for saves. */
  holdSaves: () => () => void;
  deleted: string[];
  /** Bodies of the saves and of the restores, in order. */
  saved: { version: number; shareRevision: number; confirmAudience?: number; definition: Dashboard['definition'] }[];
  restored: { version: number; shareRevision: number; restore: number; confirmAudience?: number }[];
  /** Somebody else saves it now. */
  saveElsewhere: () => void;
}

export const THEME = process.env.AF_THEME === 'dark' ? 'dark' : 'light';
export const TITLE = 'My overdue tickets';

/** `shared`: one colleague reads it, so a save asks first. `reader`: it is a colleague's, and the person reads it. */
export async function serveDashboards(page: Page, tiles: ServedTile[], { admin = false, shared = false, reader = false } = {}): Promise<World> {
  await serveChatShell(page, THEME);
  // The shell signs an administrator in, whose set-up tour of a new workspace would lie over the page.
  if (!admin) {
    await page.route(/\/api\/v1\/users\/[^/?]+(\?|$)/, (route) =>
      json(route, { _id: ME.userId, userId: ME.userId, orgId: ME.orgId, fullName: 'Mei Lin', firstName: 'Mei', lastName: 'Lin', email: 'mei@example.test', hasLoggedIn: true, role: 'member' }));
  }
  const world: World = { asked: [], deleted: [], saved: [], restored: [], failWith: () => undefined, hold: () => () => undefined, holdSaves: () => () => undefined, saveElsewhere: () => undefined };
  let failing: number | null = null;
  world.failWith = (status) => {
    failing = status;
  };
  let held = Promise.resolve();
  world.hold = () => {
    let release = () => undefined as void;
    held = new Promise((done) => { release = done; });
    return release;
  };
  let heldSaves = Promise.resolve();
  world.holdSaves = () => {
    let release = () => undefined as void;
    heldSaves = new Promise((done) => { release = done; });
    return release;
  };
  await page.route('**/api/v1/configurationManager/platform/feature-flags/effective', (route) =>
    json(route, {
      featureFlags: { ENABLE_DASHBOARDS: true },
      agentHarness: { useHarness: false, harnessMajor: 2, reason: 'disabled', resumeInFlightRuns: false, harnessOn: false },
    }),
  );
  const id = (i: number) => `t${i + 1}`;
  const dashboard: Dashboard = {
    id: 'd-1',
    relation: 'owner',
    version: 3,
    shareRevision: shared ? 1 : 0,
    readers: shared ? [{ id: 'u-9', name: 'Ada Moreno', since: '2026-06-02T08:00:00Z' }] : [],
    sharingAvailable: true,
    definition: {
      schemaVersion: 1,
      title: TITLE,
      timezone: 'viewer',
      refreshSeconds: 300,
      queries: { overdue: { where: [{ field: 'due', to: 'today-1d' }] } },
      tiles: tiles.map((t, i) => ({ query: t.definition.type === 'text' ? undefined : 'overdue', ...t.definition, id: id(i) })),
    },
    description: {
      tiles: tiles.map((t, i) => ({
        tile: id(i),
        status: 'ok',
        namesNothingYouCanOpen: false,
        sentence: t.definition.type === 'text' ? [] : [
          { text: 'The number of records where due is before today and it is inside ', kind: 'plain' },
          { text: 'Payments', kind: 'container' },
        ],
        ...t.description,
      })),
      requests: [{ tiles: tiles.map((_, i) => id(i)), keyed: false }],
    },
  };
  await page.route('**/api/v1/dashboards/capabilities', (route) => json(route, { available: true, reasons: [] }));
  await page.route('**/api/v1/pins', (route) => json(route, { items: [], incomplete: false }));
  await page.route(/\/api\/v1\/dashboards(\?|$)/, (route) => {
    const search = (new URL(route.request().url()).searchParams.get('search') ?? '').toLowerCase();
    const items = [TITLE, 'Releases of this quarter'].filter((title) => title.toLowerCase().includes(search) && !(title === TITLE && world.deleted.length))
      .map((title, i) => ({ id: `d-${i + 1}`, title, savedAt: new Date(Date.now() - 3_600_000).toISOString(), relation: 'owner', readers: 0 }));
    return json(route, { items, pagination: { page: 1, limit: 25, totalCount: items.length, totalPages: 1 } });
  });
  const versions = [{ version: 3, title: TITLE, savedAt: '2026-06-03T08:00:00Z' }, { version: 2, title: 'Overdue tickets', savedAt: '2026-06-02T08:00:00Z' }, { version: 1, title: 'Tickets', savedAt: '2026-06-01T08:00:00Z' }];
  const next = (title: string) => {
    dashboard.version += 1;
    versions.unshift({ version: dashboard.version, title, savedAt: '2026-06-04T08:00:00Z' });
  };
  world.saveElsewhere = () => next(TITLE);
  const lost = { error: { code: 'HTTP_CONFLICT', message: 'It has changed.', reasonCode: 'version_changed' } };
  const othersRead = (changes: object[]) => ({ error: { code: 'HTTP_CONFLICT', message: 'Others read it.', reasonCode: 'readers_see_changes', details: { readers: 1, shareRevision: 1, changes } } });
  await page.route('**/api/v1/dashboards/d-1/versions', (route) => json(route, { items: versions }));
  await page.route('**/api/v1/dashboards/d-1/restore', (route) => {
    const body = route.request().postDataJSON() as World['restored'][number];
    world.restored.push(body);
    if (body.version !== dashboard.version) return json(route, lost, 409);
    const { title } = versions.find((one) => one.version === body.restore)!;
    if (shared && body.confirmAudience !== 1) return json(route, othersRead([{ tile: null, parts: ['title'], title }]), 409);
    dashboard.definition!.title = title;
    next(dashboard.definition!.title);
    return json(route, dashboard);
  });
  await page.route(/\/api\/v1\/dashboards\/d-1(\?|$)/, async (route) => {
    if (route.request().method() === 'PUT') {
      const body = route.request().postDataJSON() as World['saved'][number];
      world.saved.push(body);
      await heldSaves;
      if (body.version !== dashboard.version) return json(route, lost, 409);
      if (shared && body.confirmAudience !== 1) {
        const [first, ...others] = body.definition!.tiles;
        const kept = new Set([first, ...others].map((one) => one.id));
        const changes = [
          { tile: null, parts: ['title'], title: body.definition!.title },
          { tile: first.id, parts: ['title'], title: first.title, sentence: dashboard.description!.tiles.find((one) => one.tile === first.id)!.sentence },
          ...dashboard.definition!.tiles.filter((one) => !kept.has(one.id)).map((one) => ({ tile: one.id, parts: ['removed'] })),
        ];
        return json(route, othersRead(changes), 409);
      }
      dashboard.definition = body.definition;
      const left = new Set(body.definition!.tiles.map((one) => one.id));
      dashboard.description!.tiles = dashboard.description!.tiles.filter((one) => left.has(one.tile));
      dashboard.description!.requests = [{ tiles: [...left], keyed: false }];
      next(body.definition!.title);
      return json(route, dashboard);
    }
    if (route.request().method() !== 'DELETE') {
      const { id: ofIt, version, definition, description } = dashboard;
      return json(route, reader ? { id: ofIt, version, definition: { ...definition!, queries: undefined }, description, relation: 'reader', owner: { name: 'Ada Moreno', since: null } } : dashboard);
    }
    world.deleted.push('d-1');
    return route.fulfill({ status: 204 });
  });
  await page.route('**/api/v1/dashboards/d-1/results', async (route) => {
    const request = route.request().postDataJSON() as ResultsRequest;
    world.asked.push(request);
    await held;
    if (failing !== null) return json(route, { error: { message: 'No' } }, failing);
    const results = request.tiles.map((tile) => ({ tile, served: tiles[Number(tile.slice(1)) - 1] }));
    if (results.some(({ served }) => served.result === 'slow')) return undefined; // left open
    /** What differs on a further page. */
    const further = (tile: string, { later }: ServedTile) => {
      const mark = request.pageMarks?.find((one) => one.tile === tile)?.mark;
      if (!later || !mark) return {};
      const at = Number(mark.slice('next'.length));
      return { rows: later[at], nextPageMark: at + 1 < later.length ? `next${at + 1}` : undefined };
    };
    return json(route, {
      tiles: results.map(({ tile, served }) => ({
        tile, type: served.definition.type, status: 'ok', reason: null, value: 7, total: 7, ...(served.result as object), ...further(tile, served),
      })),
      now: Date.now(), today: '2026-06-14', timezone: 'Europe/Berlin', timezoneOf: 'viewer', narrowed: false,
      sources: [{ name: 'Jira', lastSyncedAt: Date.now() - 40 * 60_000 }, { name: 'GitHub', lastSyncedAt: null }],
    }).catch(() => undefined); // given up by the page meanwhile
  });
  return world;
}

/** The same tiles as nobody has saved them yet: without ids, each told apart by its place. */
export async function servePreview(page: Page, tiles: ServedTile[]): Promise<{ saved: { key: string | undefined; body: Record<string, unknown> }[] }> {
  const saved: { key: string | undefined; body: Record<string, unknown> }[] = [];
  await page.route('**/api/v1/configurationManager/platform/feature-flags/effective', (route) =>
    json(route, {
      featureFlags: { ENABLE_DASHBOARDS: true },
      agentHarness: { useHarness: false, harnessMajor: 2, reason: 'disabled', resumeInFlightRuns: false, harnessOn: false },
    }),
  );
  await page.route('**/api/v1/dashboards/preview', (route) => {
    const { tiles: asked } = route.request().postDataJSON() as { tiles?: number[] };
    if (asked === undefined) {
      return json(route, {
        tiles: tiles.map((_, place) => ({
          tile: place, status: 'ok', namesNothingYouCanOpen: false, sentence: [{ text: 'The records where due is before today', kind: 'plain' }],
        })),
        requests: [{ tiles: tiles.map((_, place) => place), keyed: false }],
      });
    }
    return json(route, {
      timezone: 'Europe/Berlin', timezoneOf: 'viewer', narrowed: false,
      tiles: asked.map((place) => ({ tile: place, type: tiles[place].definition.type, status: 'ok', reason: null, value: 7, total: 7, ...(tiles[place].result as object) })),
    });
  });
  await page.route(/\/api\/v1\/dashboards$/, (route) => {
    saved.push({ key: route.request().headers()['idempotency-key'], body: route.request().postDataJSON() as Record<string, unknown> });
    const now = new Date().toISOString();
    return json(route, { id: 'd-9', version: 1, shareRevision: 0, definition: null, savedAt: now, createdAt: now }, 201);
  });
  return { saved };
}

const number = (title: string, over: Partial<TileDefinition> = {}): Omit<TileDefinition, 'id'> => ({ type: 'number', title, width: 'third', ...over });
const none = (status: TileResult['status'], reason: TileResult['reason']): Partial<TileResult> => ({ status, reason, value: null, total: undefined });

const MONTHS = ['2025-11', '2025-12', '2026-01', '2026-02', '2026-03', '2026-04', '2026-05', '2026-06'];
const row = (i: number, title: string, priority: string, due: string | null, status: string) =>
  ({ id: `r${i}`, title, url: `/record/r${i}`, app: 'Jira', cells: { priority, due, status } });

/** A dashboard as somebody would make it. */
export const EVERYDAY: ServedTile[] = [
  { definition: number('Past due'), result: { value: 7, total: 7 } },
  { definition: number('Due this week'), result: { value: 0, total: 0 } },
  { definition: number('Points left', { measure: { op: 'sum', field: 'points' } }), result: { value: 148.5, total: 100, withoutNumber: 60 } },
  {
    definition: { type: 'bar', title: 'By priority', width: 'half', group_by: { field: 'priority' } },
    result: { value: 41, total: 41, otherGroups: 0, ungrouped: 2, groups: [['HIGHEST', 18], ['HIGH', 12], ['MEDIUM', 7], ['LOW', 4]].map(([key, count]) => ({ key: String(key), label: String(key), count: Number(count) })) },
  },
  {
    definition: { type: 'line', title: 'Created by month', width: 'half', group_by: { month: 'created' } },
    result: { value: 211, total: 223, olderRecords: 12, groups: MONTHS.map((key, i) => ({ key, label: key, count: [12, 31, 24, 40, 28, 35, 19, 22][i] })) },
  },
  {
    definition: { type: 'table', title: 'The tickets', width: 'full', columns: ['title', 'priority', 'due', 'status'], rows: 3 },
    result: {
      value: 7, total: 7, nextPageMark: 'next',
      rows: [
        row(1, 'Payment retries fail in Safari', 'HIGHEST', '2026-06-01', 'IN_PROGRESS'),
        row(2, 'Refund is sent twice when the page is reloaded', 'HIGH', '2026-06-03', 'OPEN'),
        row(3, 'Invoice total ignores the discount', 'HIGH', null, 'BLOCKED'),
      ],
    },
    later: [
      [
        row(4, 'Receipt has no address', 'MEDIUM', '2026-06-04', 'OPEN'),
        row(5, 'Card is asked for twice', 'MEDIUM', '2026-06-05', 'OPEN'),
        row(6, 'Currency is missing in the export', 'LOW', '2026-06-08', 'OPEN'),
      ],
      [row(7, 'Old invoices cannot be searched', 'LOW', '2026-06-09', 'OPEN')],
    ],
  },
  { definition: { type: 'text', title: 'About', width: 'full', text: 'What the payments team still has to do.\n\nAsk in the channel of the team.' }, result: null },
];

/** Every other state a tile can be in, with the words that must be read there. */
export const STATES: (ServedTile & { words: string[] })[] = [
  { definition: number('At least'), result: { status: 'partial', reason: 'at_least', value: 20000, total: 20000, undecided: 40 }, words: ['At least 20,000', 'Narrow the filter for an exact number.', 'Could not be judged: 40'] },
  { definition: number('Unsettled'), result: { status: 'partial', reason: 'source_unsettled', value: 6, total: 6 }, words: ['A source is being read again, so this can still change.'] },
  { definition: number('Unfinished'), result: none('partial', 'unfinished'), words: ['Not finished checking. Try again.'] },
  { definition: number('Too many'), result: { ...none('partial', 'unfinished'), lowerBound: 6 }, words: ['Too many records to finish checking. Narrow the filter.', 'Found so far: 6'] },
  { definition: number('Undecided'), result: none('partial', 'undecided'), words: ['Some records could not be judged, so there is no number to show.'] },
  { definition: number('Nothing visible'), result: none('partial', 'nothing_visible'), words: ['Nothing here that you can open.'] },
  { definition: number('No account'), result: none('partial', 'no_account_matched'), words: ['We could not match you to an account in your connected apps, so nothing can be counted for you.'] },
  { definition: number('Too slow'), result: none('failed', 'too_slow'), words: ['This took too long. Try again.'] },
  { definition: number('Not read'), result: none('failed', 'unavailable'), words: ['This could not be read. Try again.'] },
  { definition: number('No field'), result: { value: 7, total: 7, lacking: { due: 3 }, neverCarried: { due: 12 } }, words: ['Not counted, without a value for Due: 3', 'Not counted, as Due is not kept for them: 12'] },
  { definition: number('Names something hidden'), result: none('partial', 'nothing_visible'), description: { namesNothingYouCanOpen: true }, words: ['Nothing here that you can open.', "This tile uses something you can't open."] },
  { definition: number('Two kinds of place'), result: null, description: { status: 'unsupported', reason: 'collection_and_folder' }, words: ["This combines a collection with a folder, project or space. They can't be counted together."] },
  { definition: number('To repair'), result: none('unsupported', 'needs_repair'), words: ['A person or place this counted by was taken out. It counts nothing until its filter is repaired.'] },
  { definition: { type: undefined, title: undefined, width: 'third' }, result: null, description: { status: 'unsupported', reason: 'newer_version' }, words: ['This tile needs a newer version of PipesHub.'] },
];
