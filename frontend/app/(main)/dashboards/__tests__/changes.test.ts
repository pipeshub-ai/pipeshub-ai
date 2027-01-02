import { describe, expect, it } from 'vitest';
import { changesOf } from '../changes';
import type { DashboardDefinition, TileDefinition } from '../types';

const NOW: DashboardDefinition = {
  schemaVersion: 1, title: 'Payments', timezone: 'viewer', refreshSeconds: 300,
  queries: { late: { where: [{ field: 'due', to: 'today-1d' }] } },
  tiles: [
    { id: 't1', type: 'number', title: 'Late', width: 'third', query: 'late' },
    { id: 't2', type: 'text', title: 'About', width: 'full', text: 'Words' },
  ],
};
const but = (over: Partial<DashboardDefinition>): DashboardDefinition => ({ ...NOW, ...over });
const tiles = (...list: object[]) => but({ tiles: list as TileDefinition[] });
const [LATE, ABOUT] = NOW.tiles;
const NEW = { type: 'number', title: 'Open', width: 'half', query: 'late' };
/** Of what it was suggested for, unless `now` is a later version. */
const of = (next: DashboardDefinition, now?: DashboardDefinition) => changesOf(now ?? NOW, next, 'Tile', now === undefined);

/** mulberry32: the same numbers for the same seed, so that a pair that fails can be made again. */
const numbers = (seed: number) => () => {
  seed = (seed + 0x6d2b79f5) | 0;
  let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
  t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
  return ((t ^ (t >>> 14)) >>> 0) / 2 ** 32;
};

/** A dashboard, and the same one after up to two changes of any kind. */
function pair(seed: number): [DashboardDefinition, DashboardDefinition] {
  const random = numbers(seed);
  const pick = <T,>(list: T[]): T => list[Math.floor(random() * list.length)]!;
  const query = () => ({ where: [pick<object>([{ field: 'due', to: 'today' }, { person: { role: 'assignee', me: true } }, { status: ['open'] }])] });
  const made = () => ({
    ...pick<object>([
      { type: 'number', query: pick(['a', 'b']) }, { type: 'number', query: 'a', measure: { op: 'sum', field: 'points' } },
      { type: 'bar', query: pick(['a', 'b']), group_by: { field: pick(['status', 'labels']) } },
      { type: 'table', query: 'b', rows: pick([5, 10]) }, { type: 'text', text: pick(['x', 'y']) },
    ]),
    title: pick(['', 'One', 'Two']), width: pick(['third', 'half']),
  });
  const now = {
    ...NOW, title: pick(['A', 'B']), queries: { a: query(), b: query() },
    tiles: Array.from({ length: 1 + Math.floor(random() * 4) }, (_, n) => ({ id: `t${n + 1}`, ...made() })),
  };
  const next = structuredClone(now) as Omit<typeof now, 'tiles'> & { tiles: (object & { id?: string })[] };
  for (let left = Math.floor(random() * 3); left > 0; left -= 1) {
    const at = Math.floor(random() * next.tiles.length);
    pick<() => void>([
      () => { next.tiles[at] = { ...(next.tiles[at]!.id ? { id: next.tiles[at]!.id } : {}), ...made() }; },
      () => { if (next.tiles.length > 1) next.tiles.splice(at, 1); },
      () => { next.tiles.splice(at, 0, made()); },
      () => { next.tiles.reverse(); },
      () => { delete next.tiles[at]!.id; },
      () => { next.queries.a = query(); },
      () => { next.queries = { a: next.queries.b, b: next.queries.a }; },
      () => { next.title = pick(['A', 'B']); },
      () => { next.refreshSeconds = pick([300, null]); },
    ])();
  }
  return [now, next] as unknown as [DashboardDefinition, DashboardDefinition];
}
/** What a person sees of it. The name of a query is not that. */
const asSeen = ({ queries, tiles: list, ...rest }: DashboardDefinition): unknown =>
  ({ ...rest, tiles: list.map(({ id: _id, query, ...tile }) => ({ ...tile, counted: query === undefined ? null : queries?.[query] })) });

describe('what a suggestion changes', () => {
  it('nothing, when only the order of keys or the name of a query is another', () => {
    const { query: _query, ...rest } = LATE;
    expect(of(but({ queries: { overdue: { where: [{ to: 'today-1d', field: 'due' }] } }, tiles: [{ query: 'overdue', ...rest }, ABOUT] }))).toEqual([]);
  });

  it.each([
    ['its title', but({ title: 'Bills' }), [{ kind: 'renamed', from: 'Payments', to: 'Bills' }]],
    ['the title of a tile', tiles({ ...LATE, title: 'Overdue' }, ABOUT), [{ kind: 'renamed', from: 'Late', to: 'Overdue' }]],
    ['what is asked, under the same name', but({ queries: { late: { where: [{ field: 'due', to: 'today' }] } } }), [{ kind: 'counts', title: 'Late' }]],
    ['what is counted of it', tiles({ ...LATE, measure: { op: 'sum', field: 'points' } }, ABOUT), [{ kind: 'counts', title: 'Late' }]],
    ['how it is shown', tiles({ ...LATE, type: 'bar', group_by: { field: 'status' } }, ABOUT), [{ kind: 'shown', title: 'Late' }]],
    ['the words of a text', tiles(LATE, { ...ABOUT, text: 'Others' }), [{ kind: 'shown', title: 'About' }]],
    ['the order of its rows, or anything this page has no word for', tiles({ ...LATE, sort: 'due asc' }, ABOUT), [{ kind: 'shown', title: 'Late' }]],
    ['a width', tiles({ ...LATE, width: 'half' }, ABOUT), [{ kind: 'width', title: 'Late' }]],
    ['the order', tiles(ABOUT, LATE), [{ kind: 'order' }]],
    ['a new tile in front, which is no other order', tiles(NEW, LATE, ABOUT), [{ kind: 'added', title: 'Open' }]],
    ['a tile that goes', tiles(ABOUT), [{ kind: 'removed', title: 'Late' }]],
    ['a tile with no title', tiles(LATE, ABOUT, { ...NEW, title: '' }), [{ kind: 'added', title: 'Tile' }]],
    ['how often it refreshes', but({ refreshSeconds: null }), [{ kind: 'settings' }]],
  ])('%s', (_what, next, expected) => {
    expect(of(next as DashboardDefinition)).toEqual(expected);
  });

  it('a tile that lost its id is a new one, and the old one goes, however alike they are', () => {
    const { id: _id, ...late } = LATE;
    expect(of(tiles(late, ABOUT))).toEqual([{ kind: 'added', title: 'Late' }, { kind: 'removed', title: 'Late' }]);
  });

  it.each([true, false])('never nothing when the dashboard would be another one (suggested for this version: %s)', (isBase) => {
    let nothing = 0;
    for (let seed = 1; seed <= 400; seed += 1) {
      const [now, next] = pair(seed);
      if (changesOf(now, next, 'Tile', isBase).length > 0) continue;
      nothing += 1;
      expect(asSeen(next), `seed ${seed}`).toEqual(asSeen(now));
    }
    expect(nothing, 'pairs that are the same').toBeGreaterThan(20);
  });

  it('nothing any more once it is saved, though its new tiles have their numbers since', () => {
    const suggested = tiles(NEW, LATE, ABOUT, NEW);
    const saved = tiles({ ...NEW, id: 't3' }, LATE, ABOUT, { ...NEW, id: 't4' });
    expect(of(suggested, saved)).toEqual([]);
    expect(of(tiles(NEW, NEW, NEW, LATE, ABOUT), saved)).toEqual([{ kind: 'added', title: 'Open' }, { kind: 'order' }]);
  });
});
