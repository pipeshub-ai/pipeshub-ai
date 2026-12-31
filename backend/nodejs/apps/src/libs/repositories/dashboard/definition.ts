/** What both stores do with a definition before it is written and after it is read. */
import {
  checkStored,
  DefinitionRefused,
  readStored,
  type DashboardDefinition,
  type DefinitionData,
} from '../../../modules/dashboards/contract/reader';

const isObject = (v: unknown): v is Record<string, unknown> =>
  v !== null && typeof v === 'object' && !Array.isArray(v);

/**
 * The definition to store: a tile without an id gets the next free one, and one that names an id at or past `nextTile` is
 * refused, for this dashboard never gave it out.
 */
export function numbered(
  raw: unknown,
  nextTile: number,
): { data: DefinitionData; nextTile: number } {
  let next = nextTile;
  const tile = (value: unknown, place: number): unknown => {
    if (!isObject(value)) return value;
    if (value.id === undefined) return { ...value, id: `t${String(next++)}` };
    const number =
      typeof value.id === 'string'
        ? /^t([1-9][0-9]*)$/.exec(value.id)?.[1]
        : undefined;
    if (number !== undefined && Number(number) >= nextTile)
      throw new DefinitionRefused({
        code: 'unknown_tile_id',
        path: `tiles[${String(place)}].id`,
      });
    return value;
  };
  const whole =
    isObject(raw) && Array.isArray(raw.tiles)
      ? { ...raw, tiles: raw.tiles.map(tile) }
      : raw;
  return { data: checkStored(whole).data, nextTile: next };
}

/** Null when this version of the application refuses the stored definition as a whole; any other failure is thrown. */
export function readable(stored: unknown): DashboardDefinition | null {
  try {
    return readStored(stored);
  } catch (error) {
    if (error instanceof DefinitionRefused) return null;
    throw error;
  }
}

export const titleOf = (stored: unknown): string =>
  typeof stored === 'string' ? stored : '';
