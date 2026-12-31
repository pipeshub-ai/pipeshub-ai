import type { SharedDashboard } from '../../libs/repositories/dashboard';
import type { DefinitionData, StoredTile } from './contract/reader';
import {
  withheldFrom,
  type KeySight,
  type Withheld,
} from './services/key-sight';
import type { TileDescription } from './services/tile-service';

/** What a reader gets of a tile: how to draw it, never what it asks for. That is in the words, which name what this reader may see. */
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
const definitionForm = (data: DefinitionData): Record<string, unknown> => ({
  schemaVersion: data.schemaVersion,
  title: data.title,
  layout: data.layout,
  timezone: data.timezone,
  weekStartsOn: data.weekStartsOn,
  refreshSeconds: data.refreshSeconds,
  tiles: data.tiles.map(tileForm),
});

/** The parts of an object that are named here, and no other. */
const picked = (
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

const withSentence = (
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
const wordsForm = ({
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

/** What of an answer with numbers a reader gets. */
export const RESULT_PARTS: readonly string[] = [
  'tiles',
  'now',
  'today',
  'timezone',
  'timezoneOf',
  'narrowed',
  'note',
  'sources',
  'moreSources',
];
export const RESULT_TILE_PARTS: readonly string[] = [
  'tile',
  'type',
  'status',
  'reason',
  'value',
  'total',
  'lowerBound',
  'undecided',
  'withoutNumber',
  'lacking',
  'neverCarried',
  'archivedNotCounted',
  'checkAgainAfterSeconds',
  'groups',
  'otherGroups',
  'groupsCapped',
  'ungrouped',
  'olderRecords',
  'rows',
  'nextPageMark',
  'sentence',
];

/** The numbers as a reader is given them: a part the query service adds stays out until it is named here. */
export const resultsForm = (
  answer: Record<string, unknown>,
): Record<string, unknown> => ({
  ...picked(answer, RESULT_PARTS),
  tiles: Array.isArray(answer.tiles)
    ? answer.tiles.map((t) => withSentence(t, RESULT_TILE_PARTS))
    : [],
});

/**
 * The definition as its owner is given it: whole when they can see all that it names, as this answer knows it (`sight`), and
 * otherwise in the reader's form, which holds no key.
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

/** A dashboard as somebody it is shared with is given it. The queries, their names and every key stay out. */
export const readerForm = (
  d: SharedDashboard,
  description: TileDescription | null,
  ownerName: string | null,
): Record<string, unknown> => ({
  id: d._id,
  relation: 'reader',
  version: d.version,
  owner: { name: ownerName, since: d.ownedSince },
  definition: d.definition ? definitionForm(d.definition.data) : null,
  description: description && wordsForm(description),
  savedAt: d.savedAt,
});
