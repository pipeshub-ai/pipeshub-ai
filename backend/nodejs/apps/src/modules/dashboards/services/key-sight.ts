import { leaveTimeOutOfLogs } from '../../../libs/context/request-context';
import type { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import {
  queryKeys,
  type DefinitionData,
  type StoredCondition,
  type StoredQuery,
} from '../contract/reader';
import { KEY_CONDITIONS } from '../contract/generated/enums';
import type { TileDescription, TileService } from './tile-service';

/** What the person who asks can see now: for each key the query service was asked about, whether it gave them a name. */
export type KeySight = ReadonlyMap<string, boolean>;

/** For an answer that did not ask: nothing is known, so no key is sent. */
export const NOT_ASKED: KeySight = new Map();

/**
 * Why an owner is not sent the keys of their own dashboard. `not_visible`: it names something they cannot see. `unknown`: this
 * answer did not ask, or nobody could say.
 */
export type Withheld = 'not_visible' | 'unknown';

type Json = Record<string, unknown>;

const isObject = (value: unknown): value is Json =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

const textOf = (kind: unknown, id: unknown): string =>
  JSON.stringify([kind, id]);

/** Read from the names that stand beside the words. A name that is neither a text nor null says nothing. */
export function sightOf(description: TileDescription | null): KeySight {
  const names: unknown = description?.names;
  if (!Array.isArray(names)) return NOT_ASKED;
  return new Map(
    (names as unknown[]).flatMap((entry) =>
      isObject(entry) && (entry.name === null || typeof entry.name === 'string')
        ? [[textOf(entry.kind, entry.id), entry.name !== null] as const]
        : [],
    ),
  );
}

export const namesByKey = (query: StoredQuery | undefined): boolean =>
  query !== undefined && queryKeys(query).length > 0;

/** Whether it names a person, a container or a parent anywhere, also for a tile that only a newer version knows. */
export const holdsKeys = ({ queries }: DefinitionData): boolean =>
  Object.values(queries).some(namesByKey);

/** Asks the query service, as this person, what of `data` they can see. How long it takes tells something, so no log says it. */
export async function askSight(
  tiles: Pick<TileService, 'describe'>,
  req: Pick<AuthenticatedUserRequest, 'headers'>,
  data: DefinitionData,
): Promise<KeySight> {
  leaveTimeOutOfLogs();
  // The names do not depend on the zone.
  return sightOf(
    await tiles.describe(req, { definition: data, timezone: 'UTC' }),
  );
}

/** Null when they can see everything the definition names, or it names nothing. All or nothing for one dashboard. */
export function withheldFrom(
  data: DefinitionData,
  sight: KeySight,
): Withheld | null {
  const seen = Object.values(data.queries)
    .flatMap(queryKeys)
    .map(({ kind, id }) => sight.get(textOf(kind, id)));
  if (seen.includes(undefined)) return 'unknown';
  return seen.includes(false) ? 'not_visible' : null;
}

/**
 * The definition with the contract's mark where a key was that they cannot see: such a tile counts nothing until it is
 * repaired, for without the filter it would count more. Null when it is not known what they can see.
 */
export function withoutUnseen(
  data: DefinitionData,
  sight: KeySight,
): DefinitionData | null {
  if (withheldFrom(data, sight) === 'unknown') return null;
  const cut = (condition: StoredCondition): StoredCondition =>
    Object.fromEntries(
      Object.entries(condition).map(([part, value]) => {
        if (part === 'all_of' || part === 'any_of')
          return [part, (value as StoredCondition[]).map(cut)];
        if (part === 'not') return [part, cut(value as StoredCondition)];
        return [
          part,
          (KEY_CONDITIONS as readonly string[]).includes(part)
            ? cutKeys(part, value as Json, sight)
            : value,
        ];
      }),
    );
  const queries = Object.entries(data.queries).map(
    ([name, query]): [string, StoredQuery] => [
      name,
      { ...query, where: query.where.map(cut) },
    ],
  );
  return { ...data, queries: Object.fromEntries(queries) };
}

function cutKeys(kind: string, named: Json, sight: KeySight): Json {
  const { ids, ...rest } = named as { ids?: string[] };
  if (ids === undefined) return named;
  const kept = ids.filter((id) => sight.get(textOf(kind, id)) === true);
  if (kept.length === ids.length) return named;
  return { ...rest, ...(kept.length > 0 && { ids: kept }), removed: true };
}
