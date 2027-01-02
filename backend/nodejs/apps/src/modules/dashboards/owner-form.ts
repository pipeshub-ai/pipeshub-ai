import type { DefinitionData, StoredTile } from './contract/reader';
import {
  withheldFrom,
  type KeySight,
  type Withheld,
} from './services/key-sight';
import type { TileDescription } from './services/tile-service';

/** What somebody gets of a tile whose keys they may not see: how to draw it, never what it asks for. That is in the words, which name what this reader may see. */
const TILE_PARTS = [
  'id',
  'type',
  'title',
  'width',
  'text',
  'columns',
  'sort',
  'rows',
  'group_by',
  'measure',
] as const;

const tileForm = (tile: StoredTile): Record<string, unknown> =>
  Object.fromEntries(
    TILE_PARTS.flatMap((part) =>
      tile[part] === undefined ? [] : [[part, tile[part]]],
    ),
  );

/** Without the queries. Built part by part: a part added to the contract stays out until it is named here. */
export const definitionForm = (
  data: DefinitionData,
): Record<string, unknown> => ({
  schemaVersion: data.schemaVersion,
  title: data.title,
  layout: data.layout,
  timezone: data.timezone,
  weekStartsOn: data.weekStartsOn,
  refreshSeconds: data.refreshSeconds,
  tiles: data.tiles.map(tileForm),
});

/** The parts of an object that are named here, and no other. */
export const picked = (
  value: unknown,
  parts: readonly string[],
): Record<string, unknown> =>
  value !== null && typeof value === 'object'
    ? Object.fromEntries(
        parts.flatMap((part) => {
          const own = (value as Record<string, unknown>)[part];
          return own === undefined ? [] : [[part, own]];
        }),
      )
    : {};
const each = (list: unknown, parts: readonly string[]): unknown =>
  Array.isArray(list) ? list.map((one) => picked(one, parts)) : undefined;

/** A sentence of the query service, in the parts that are ours to show. */
export const sentenceForm = (sentence: unknown): unknown =>
  each(sentence, ['text', 'kind']);

export const withSentence = (
  tile: unknown,
  parts: readonly string[],
): Record<string, unknown> => {
  const said = picked(tile, parts);
  if ('sentence' in said) said.sentence = sentenceForm(said.sentence);
  return said;
};

/**
 * The words of each tile as the query service wrote them for this person, without the list of names: it holds the id of
 * what they may not see, beside no name.
 */
export const wordsForm = ({
  tiles,
  requests,
}: TileDescription): Record<string, unknown> => ({
  tiles: tiles.map((t) => withSentence(t, DESCRIBED_PARTS)),
  requests: each(requests, ['tiles', 'keyed']),
});

const DESCRIBED_PARTS = [
  'tile',
  'type',
  'status',
  'reason',
  'sentence',
  'namesNothingYouCanOpen',
];

/**
 * The definition as its owner is given it: whole when they can see all that it names, as this answer knows it (`sight`), and
 * otherwise in the form that holds no key.
 */
export const ownDefinition = (
  data: DefinitionData | null,
  sight: KeySight,
): { definition: unknown; withheld: Withheld | null } => {
  const withheld = data && withheldFrom(data, sight);
  return {
    definition: data && withheld ? definitionForm(data) : data,
    withheld,
  };
};

/** The words beside it. The list of names goes only with the keys. */
export const ownWords = (
  description: TileDescription | null,
  withheld: Withheld | null,
): unknown => (description && withheld ? wordsForm(description) : description);
