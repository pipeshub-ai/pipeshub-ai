import type { DashboardDefinition, OwnDashboard, TileDefinition } from './types';

/** The most letters of a title (contracts/dashboards, `Text`). */
export const TITLE_MOST = 200;

/**
 * Whether this page may save the dashboard: it has the whole of it, and can say what its tiles count. Of a tile that only a newer
 * version knows it holds the id alone, and a `withheld` one came without its queries: a save would lose the rest.
 */
export const canChange = ({ definition, description }: OwnDashboard): boolean =>
  Boolean(definition?.queries && description) && definition!.tiles.every((tile) => tile.type !== undefined);

/** A dashboard shows records: its last tile that does stays. */
export const canRemove = (tiles: TileDefinition[], id: string): boolean =>
  tiles.some((tile) => tile.id !== id && tile.type !== 'text');

/** With this tile at this place; places outside the list are its ends. */
export function moveTile(tiles: TileDefinition[], id: string, to: number): TileDefinition[] {
  const from = tiles.findIndex((tile) => tile.id === id);
  if (from < 0) return tiles;
  const next = [...tiles];
  const [moved] = next.splice(from, 1);
  next.splice(Math.max(0, Math.min(to, next.length)), 0, moved);
  return next;
}

/** Everything else stays as it was opened; a query that no tile uses any more goes, or the server would refuse the whole. */
export function changed(definition: DashboardDefinition, title: string, tiles: TileDefinition[]): DashboardDefinition {
  const used = new Set(tiles.map((tile) => tile.query));
  return {
    ...definition,
    title: title.trim(),
    tiles: tiles.map((tile) => ({ ...tile, title: tile.title?.trim() })),
    queries: Object.fromEntries(Object.entries(definition.queries ?? {}).filter(([name]) => used.has(name))),
  };
}
