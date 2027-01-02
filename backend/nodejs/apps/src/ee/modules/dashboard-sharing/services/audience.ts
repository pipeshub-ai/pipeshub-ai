// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import { leaveTimeOutOfLogs } from '../../../../libs/context/request-context';
import { ConflictError } from '../../../../libs/errors/http.errors';
import type { AuthenticatedUserRequest } from '../../../../libs/middlewares/types';
import type { Unconfirmed } from '../../../../libs/repositories/dashboard';
import { Logger } from '../../../../libs/services/logger.service';
import { sentenceForm } from '../../../../modules/dashboards/owner-form';
import { forTheClientOnly } from '../../../../modules/dashboards/refusals';
import type { TileService } from '../../../../modules/dashboards/services/tile-service';

const logger = Logger.getInstance({ service: 'Dashboards' });

type Json = Record<string, unknown>;
type Requester = Pick<AuthenticatedUserRequest, 'headers'>;

/** A tile of the definition that was sent: its id or, for a new one, its place in the list. */
type TileRef = string | number;

/** What of the dashboard itself is said with its new value. */
const TOLD = ['title', 'timezone', 'weekStartsOn'];

/**
 * The refusal of a save that would change what readers read: how many they are, and the new words. The sentences are the query
 * service's, for this person; when it cannot answer they are left out, and the owner is asked all the same.
 */
export async function readersSeeChanges(
  tiles: TileService,
  from: Requester,
  sent: { definition: unknown; shareRevision: number },
  { unconfirmed, readers }: Unconfirmed,
): Promise<ConflictError> {
  // `checkStored` took it, so it is one; only the tiles that are new have no id yet.
  const definition = sent.definition as Json & { tiles: Json[] };
  const places = new Map<TileRef, Json>(
    definition.tiles.map((tile, place) => [
      (tile.id as string | undefined) ?? place,
      tile,
    ]),
  );
  const sentences = await sentencesOf(tiles, from, definition);
  // A new tile has its number only once it is saved. Until then it is known by its place, and they come in that order.
  const unnumbered = [...places.keys()].filter((r) => typeof r === 'number');
  const changes = unconfirmed.map(({ tile, parts }) => {
    if (tile === null)
      return {
        tile,
        parts,
        ...Object.fromEntries(
          TOLD.filter((p) => parts.includes(p)).map((p) => [p, definition[p]]),
        ),
      };
    const ref: TileRef =
      places.has(tile) || parts.includes('removed')
        ? tile
        : (unnumbered.shift() ?? tile);
    const { title, text } = places.get(ref) ?? {};
    return { tile: ref, parts, title, text, sentence: sentences.get(ref) };
  });
  return forTheClientOnly(
    new ConflictError(
      'Other people read this dashboard, and this change is new to them.',
      {
        reasonCode: 'readers_see_changes',
        relayedDetails: {
          readers,
          shareRevision: sent.shareRevision,
          changes,
        },
      },
    ),
    'Dashboard not saved: a change that its readers see was not confirmed',
  );
}

async function sentencesOf(
  tiles: TileService,
  from: Requester,
  definition: Json,
): Promise<Map<TileRef, unknown>> {
  // It may hold keys, and nobody has looked.
  leaveTimeOutOfLogs();
  try {
    // The words do not depend on the zone.
    const said = await tiles.describe(from, {
      definition,
      draft: true,
      timezone: 'UTC',
    });
    return new Map(said.tiles.map((t) => [t.tile, sentenceForm(t.sentence)]));
  } catch (error) {
    logger.warn('dashboard.words_unread', {
      error_type: error instanceof Error ? error.name : typeof error,
    });
    return new Map();
  }
}
