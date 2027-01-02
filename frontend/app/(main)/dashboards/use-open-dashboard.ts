'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { usePinsStore } from '@/app/components/pins';
import { onSessionEnd } from '@/lib/api/session-cache';
import { DashboardsApi } from './api';
import { TileRefresher, UnreadTiles, type Tiles } from './refresh';
import { accessEnded } from './sharing-words';
import type { Dashboard } from './types';

export type Opening =
  | { phase: 'loading' | 'denied' | 'failed' }
  /** `refresher` is null when nothing can be asked for: the dashboard is of a newer version. */
  | { phase: 'open'; dashboard: Dashboard; refresher: Tiles | null };

/** How long a dashboard whose tiles cannot be described waits before it is opened again by itself: twice as long each time. */
const UNREAD_WAIT_MS = 30_000;
const UNREAD_WAIT_MOST_MS = 5 * 60_000;

export const viewerTimezone = (): string => Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';

/**
 * One dashboard and what its tiles show, held here only: gone when the page is left, at sign-out, and as soon as the
 * server says that it may not be opened.
 */
export function useOpenDashboard(id: string): { opening: Opening; reopen: () => void } {
  const [opening, setOpening] = useState<Opening>({ phase: 'loading' });
  const [attempt, setAttempt] = useState(0);
  const outdated = useRef<string | null>(null);
  const unread = useRef(0);
  const reopen = useCallback(() => {
    outdated.current = null;
    setOpening({ phase: 'loading' });
    setAttempt((n) => n + 1);
  }, []);

  useEffect(() => {
    const aborter = new AbortController();
    const timezone = viewerTimezone();
    let refresher: Tiles | null = null;
    let again: ReturnType<typeof setTimeout> | undefined;
    // Hidden: once the page is looked at.
    const tryAgain = () => {
      if (document.visibilityState === 'hidden') document.addEventListener('visibilitychange', tryAgain, { once: true });
      else refresher?.refresh(false);
    };
    const close = () => {
      aborter.abort();
      clearTimeout(again);
      document.removeEventListener('visibilitychange', tryAgain);
      refresher?.stop();
    };
    const end = (phase: 'denied' | 'failed') => {
      close();
      // Its pin holds the title. A pin that is still good comes back with the next answer of the server.
      if (phase === 'denied') usePinsStore.getState().forget({ kind: 'dashboard', id });
      setOpening({ phase });
    };
    const opened = (dashboard: Dashboard) => {
      const { definition, description, descriptionReason, version } = dashboard;
      if (definition && !description && !descriptionReason) return end('failed');
      // Refused again for the version the server has just given: asking on would never end.
      if (outdated.current === `${id} ${version}`) return end('failed');
      if (definition && description) {
        const made = new TileRefresher({
          definition,
          description,
          send: (request, signal) => DashboardsApi.results(id, { version, timezone, ...request }, signal),
        });
        made.subscribe(() => {
          if (made.state.phase === 'denied') end('denied');
          if (made.state.phase === 'outdated') {
            outdated.current = `${id} ${version}`;
            setAttempt((n) => n + 1);
          }
        });
        refresher = made;
        unread.current = 0;
        setOpening({ phase: 'open', dashboard, refresher });
        made.start();
        return;
      }
      if (definition) {
        refresher = new UnreadTiles(definition.tiles, () => setAttempt((n) => n + 1));
        // Not at the same moment for everybody who waits for the same service.
        again = setTimeout(tryAgain, Math.min(UNREAD_WAIT_MS * 2 ** unread.current, UNREAD_WAIT_MOST_MS) * (0.9 + 0.2 * Math.random()));
        unread.current += 1;
      }
      setOpening({ phase: 'open', dashboard, refresher });
    };

    // Another version of the same dashboard takes the place of the one on screen; anything else starts empty.
    setOpening((now) => (now.phase === 'open' && now.dashboard.id === id ? now : { phase: 'loading' }));
    DashboardsApi.open(id, timezone, aborter.signal).then(
      (dashboard) => {
        if (!aborter.signal.aborted) opened(dashboard);
      },
      (error: unknown) => {
        if (!aborter.signal.aborted) end(accessEnded(error) ? 'denied' : 'failed');
      },
    );
    const forget = onSessionEnd(({ refetch }) => {
      close();
      setOpening({ phase: 'loading' });
      if (refetch) setAttempt((n) => n + 1);
    });
    return () => {
      forget();
      close();
    };
  }, [id, attempt]);

  return { opening, reopen };
}
