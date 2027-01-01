import type { DashboardDefinition, TileDefinition } from './types';

/** One thing that a suggestion changes in a saved dashboard. */
export type Change =
  | { kind: 'renamed'; from: string; to: string }
  | { kind: 'added' | 'removed' | 'counts' | 'shown' | 'width'; title: string }
  | { kind: 'order' | 'settings' };

/** The same text for the same content, whatever the order of its keys. */
const contentOf = (value: unknown): string =>
  JSON.stringify(value, (_key, part: unknown) =>
    part !== null && typeof part === 'object' && !Array.isArray(part)
      ? Object.fromEntries(Object.entries(part).sort(([a], [b]) => (a < b ? -1 : 1)))
      : part) ?? '';

const same = (a: unknown, b: unknown): boolean => contentOf(a) === contentOf(b);

/** What is counted; the name of a query says nothing about it. */
const counted = (definition: DashboardDefinition, { query, measure }: TileDefinition): unknown =>
  [query === undefined ? null : definition.queries?.[query], measure];

/** All the rest of a tile, also what this page has no word for: a difference that is not named must not pass for none. */
const shownAs = ({ id: _id, title: _title, width: _width, query: _query, measure: _measure, ...rest }: TileDefinition): unknown => rest;

/**
 * `next` as it was saved, with an id on every tile it can have one for: a new tile is suggested without an id and gets its number
 * when it is saved, so one that stands in `now` word for word is that one.
 */
function withIds(now: DashboardDefinition, next: DashboardDefinition): (TileDefinition & { id: string | undefined })[] {
  const all = (definition: DashboardDefinition, tile: TileDefinition): unknown => [tile.title, tile.width, counted(definition, tile), shownAs(tile)];
  const named = new Set(next.tiles.map(({ id }) => id));
  const free = now.tiles.filter(({ id }) => !named.has(id));
  return next.tiles.map((tile) => {
    if (tile.id !== undefined) return tile;
    const place = free.findIndex((one) => same(all(now, one), all(next, tile)));
    return place < 0 ? tile : { ...tile, id: free.splice(place, 1)[0]!.id };
  });
}

/**
 * Every difference between a dashboard and what is suggested for it, in the order of its tiles. None: they are the same.
 * `isBase`: `now` is what it was suggested for. Then a tile that lost its id is a new one, however alike: the old one goes.
 */
export function changesOf(now: DashboardDefinition, next: DashboardDefinition, untitled: string, isBase: boolean): Change[] {
  const titleOf = (tile: TileDefinition): string => tile.title || untitled;
  const before = new Map(now.tiles.map((tile) => [tile.id, tile]));
  const tiles = isBase ? next.tiles : withIds(now, next);
  const kept = new Set<string>();
  const changes: Change[] = [];
  if (now.title !== next.title) changes.push({ kind: 'renamed', from: now.title, to: next.title });
  for (const tile of tiles) {
    const old = before.get(tile.id);
    const title = titleOf(tile);
    if (!old) {
      changes.push({ kind: 'added', title });
      continue;
    }
    kept.add(old.id);
    if (titleOf(old) !== title) changes.push({ kind: 'renamed', from: titleOf(old), to: title });
    if (!same(counted(now, old), counted(next, tile))) changes.push({ kind: 'counts', title });
    if (!same(shownAs(old), shownAs(tile))) changes.push({ kind: 'shown', title });
    if (old.width !== tile.width) changes.push({ kind: 'width', title });
  }
  for (const tile of now.tiles) if (!kept.has(tile.id)) changes.push({ kind: 'removed', title: titleOf(tile) });
  const orderOf = (list: { id: string | undefined }[]): (string | undefined)[] => list.map(({ id }) => id).filter((id) => id !== undefined && kept.has(id));
  if (!same(orderOf(now.tiles), orderOf(tiles))) changes.push({ kind: 'order' });
  const settingsOf = ({ title: _title, tiles: _tiles, queries: _queries, ...rest }: DashboardDefinition): unknown => rest;
  if (!same(settingsOf(now), settingsOf(next))) changes.push({ kind: 'settings' });
  return changes;
}
