import { canonicalJson } from '../../libs/utils/canonical-json';
import type { DefinitionData, StoredTile } from './contract/reader';

/** What of a shared dashboard a save changes for its readers. `tile` is null for what belongs to the whole. */
export interface ReadableChange {
  readonly tile: string | null;
  /** Names of the contract's parts; `added` and `removed` for a whole tile. */
  readonly parts: readonly string[];
}

/** What a reader is not told: when the page asks again, and the names the author gave the queries. */
const UNSEEN_PARTS: ReadonlySet<string> = new Set([
  'refreshSeconds',
  'queries',
  'tiles',
]);
/** How wide a tile is drawn is seen, but says nothing. */
const SILENT_TILE_PARTS: ReadonlySet<string> = new Set(['id', 'width']);

/** The parts of two objects that differ, in alphabetical order; a part on one side only differs. */
function differing(
  before: object,
  after: object,
  silent: ReadonlySet<string>,
): string[] {
  const [a, b] = [before, after] as Array<Record<string, unknown>>;
  return [...new Set([...Object.keys(before), ...Object.keys(after)])]
    .filter((part) => !silent.has(part))
    .filter((part) => textOf(a?.[part]) !== textOf(b?.[part]))
    .sort();
}

const textOf = (value: unknown): string =>
  value === undefined ? '' : canonicalJson(value);

/** A tile with what its query says in place of the query's name. */
const told = (data: DefinitionData, tile: StoredTile): object => ({
  ...tile,
  query: tile.query === undefined ? undefined : data.queries[tile.query],
});

/**
 * What a save changes of what a reader can read: every part counts but the few named above, so that a part added to the
 * contract asks until somebody says that it is silent. The order of the tiles is one of the few. Empty: nobody needs to be
 * asked. `before` is null when this version cannot read what is stored; then everything is new.
 */
export function readableChanges(
  before: DefinitionData | null,
  after: DefinitionData,
): ReadableChange[] {
  const old = new Map((before?.tiles ?? []).map((t) => [t.id, t]));
  const kept = new Set(after.tiles.map((t) => t.id));
  const whole = differing(before ?? {}, after, UNSEEN_PARTS);
  const tiles = after.tiles.map((tile): ReadableChange => {
    const was = old.get(tile.id);
    if (!before || !was) return { tile: tile.id, parts: ['added'] };
    return {
      tile: tile.id,
      parts: differing(told(before, was), told(after, tile), SILENT_TILE_PARTS),
    };
  });
  const gone = [...old.keys()]
    .filter((id) => !kept.has(id))
    .map((id): ReadableChange => ({ tile: id, parts: ['removed'] }));
  return [{ tile: null, parts: whole }, ...tiles, ...gone].filter(
    (change) => change.parts.length > 0,
  );
}
