/** What both stores do with a definition before it is written and after it is read. */
import { readableChanges } from '../../../modules/dashboards/consent';
import {
  checkStored,
  DefinitionRefused,
  readStored,
  type DashboardDefinition,
  type DefinitionData,
} from '../../../modules/dashboards/contract/reader';

import type {
  DashboardDto,
  OpenDashboard,
  SharePrincipal,
  Unconfirmed,
} from './types';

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

/** Why a save has to wait for its owner's word; null when nobody reads the dashboard, or they read the same after it. */
export function unconfirmed(
  stored: unknown,
  data: DefinitionData,
  readers: number,
): Unconfirmed | null {
  if (readers === 0) return null;
  const changes = readableChanges(readable(stored)?.data ?? null, data);
  return changes.length > 0 ? { unconfirmed: changes, readers } : null;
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

/** What a viewer is given: the whole to its owner; to a reader neither who else reads it nor who saved it. */
export const openDashboard = (
  d: DashboardDto,
  viewerId: string,
): OpenDashboard => {
  if (d.ownerUserId === viewerId.toLowerCase())
    return { relation: 'owner', dashboard: d };
  const { _id, orgId, ownerUserId, version, definition, savedAt, ownedSince } =
    d;
  return {
    relation: 'reader',
    dashboard: {
      _id,
      orgId,
      ownerUserId,
      version,
      definition,
      savedAt,
      ownedSince,
    },
  };
};

const HEX24 = /^[0-9a-f]{24}$/;

/** Principals in the form shares are stored in; an account's id that is no id stands for nobody. */
export const storedPrincipals = (
  principals: readonly SharePrincipal[],
): SharePrincipal[] =>
  principals
    .map(({ type, id }) => ({ type, id: id.toLowerCase() }))
    .filter(({ id }) => HEX24.test(id));

export const titleOf = (stored: unknown): string =>
  typeof stored === 'string' ? stored : '';
