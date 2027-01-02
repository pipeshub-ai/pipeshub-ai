'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { onSessionEnd } from '@/lib/api/session-cache';
import { DashboardsApi } from './api';
import { TileRefresher } from './refresh';
import { allDescribed } from './tile-words';
import type { DashboardDefinition, DashboardDescription, DraftDescription, DraftTile, TileDefinition } from './types';
import { viewerTimezone } from './use-open-dashboard';

export type Draft =
  | { phase: 'loading' | 'failed' | 'refused' }
  | {
      phase: 'open'; definition: DashboardDefinition; description: DashboardDescription; refresher: TileRefresher;
      /** Every tile says what it counts: only then may it be saved. */
      described: boolean;
    };

const LOADING: Draft = { phase: 'loading' };

/** A new tile has no id. Its place in the list stands for it with the server, and here as text. */
function named(raw: unknown): { definition: DashboardDefinition; refOf: (id: string) => DraftTile } | null {
  const draft = raw as Partial<DashboardDefinition> | null;
  if (typeof draft?.title !== 'string' || typeof draft.queries !== 'object' || !Array.isArray(draft.tiles)) return null;
  const refs = new Map<string, DraftTile>();
  const tiles = draft.tiles.map((tile: TileDefinition, place) => {
    const id = typeof tile.id === 'string' ? tile.id : String(place);
    refs.set(id, typeof tile.id === 'string' ? tile.id : place);
    return { ...tile, id };
  });
  // Counted when it is shown and when the person asks, never by itself.
  return { definition: { ...(draft as DashboardDefinition), tiles, refreshSeconds: null }, refOf: (id) => refs.get(id) ?? id };
}

const describedBy = (said: DraftDescription): DashboardDescription => ({
  tiles: said.tiles.map((t) => ({ ...t, tile: String(t.tile) })),
  requests: said.requests.map((r) => ({ ...r, tiles: r.tiles.map(String) })),
});

/**
 * What a definition nobody has saved shows to the person looking, held here only. Nothing is asked before `wanted`, and nothing is
 * left once it is not wanted any more or its words are others: whatever is open can be saved.
 */
export function useDraft(raw: unknown, wanted: boolean): { draft: Draft; again: () => void } {
  const [attempt, setAttempt] = useState(0);
  const again = useCallback(() => setAttempt((n) => n + 1), []);
  // The saved answer takes the place of the streamed one with the same words in another object: nothing to ask anew.
  const words = JSON.stringify(raw);
  const [held, setHeld] = useState<{ draft: Draft; of: string | undefined }>({ draft: LOADING, of: words });
  const latest = useRef(raw);
  latest.current = raw;

  useEffect(() => {
    const setDraft = (draft: Draft) => setHeld({ draft, of: words });
    setDraft(LOADING);
    if (!wanted) return undefined;
    const raw = latest.current;
    const aborter = new AbortController();
    const timezone = viewerTimezone();
    let refresher: TileRefresher | null = null;
    const close = () => {
      aborter.abort();
      refresher?.stop();
    };
    const end = (phase: 'failed' | 'refused') => {
      close();
      setDraft({ phase });
    };
    const own = named(raw);
    if (!own) end('refused');
    else {
      DashboardsApi.preview(raw, timezone, aborter.signal).then(
        (said) => {
          if (aborter.signal.aborted) return;
          const description = describedBy(said);
          const made = new TileRefresher({
            definition: own.definition,
            description,
            send: async ({ tiles, pageMarks, ...how }, signal) => {
              const answer = await DashboardsApi.previewResults(
                {
                  definition: raw, timezone, ...how, tiles: tiles.map(own.refOf),
                  ...(pageMarks ? { pageMarks: pageMarks.map(({ tile, mark }) => ({ tile: own.refOf(tile), mark })) } : {}),
                },
                signal,
              );
              return { ...answer, tiles: answer.tiles.map((t) => ({ ...t, tile: String(t.tile) })) };
            },
          });
          made.subscribe(() => {
            if (made.state.phase !== 'live') end('failed');
          });
          refresher = made;
          setDraft({ phase: 'open', definition: own.definition, description, refresher: made, described: allDescribed(own.definition.tiles, description.tiles) });
          made.start();
        },
        (error: { statusCode?: number } | undefined) => {
          if (!aborter.signal.aborted) end(error?.statusCode === 400 ? 'refused' : 'failed');
        },
      );
    }
    const forget = onSessionEnd(() => {
      close();
      setDraft({ phase: 'failed' });
    });
    return () => {
      forget();
      close();
    };
  }, [words, wanted, attempt]);

  return { draft: wanted && held.of === words ? held.draft : LOADING, again };
}
