// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import type { SharedDashboard } from '../../../libs/repositories/dashboard';
import {
  definitionForm,
  picked,
  withSentence,
  wordsForm,
} from '../../../modules/dashboards/owner-form';
import type { TileDescription } from '../../../modules/dashboards/services/tile-service';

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
