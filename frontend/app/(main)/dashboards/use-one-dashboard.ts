'use client';

import { useCallback, useEffect, useState } from 'react';
import { onSessionEnd } from '@/lib/api/session-cache';
import { DashboardsApi } from './api';
import type { OwnDashboard } from './types';
import { viewerTimezone } from './use-open-dashboard';

export type OneDashboard =
  | { phase: 'loading' | 'failed' }
  /** It is not there, or not the person's own any more. */
  | { phase: 'gone' }
  | { phase: 'open'; dashboard: OwnDashboard };

/** The person's own dashboard as it is saved now, without its numbers. Held here only; nothing is asked without an id. */
export function useOneDashboard(id: string | null): { one: OneDashboard; again: () => void } {
  const [one, setOne] = useState<OneDashboard>({ phase: 'loading' });
  const [attempt, setAttempt] = useState(0);
  const again = useCallback(() => setAttempt((n) => n + 1), []);

  useEffect(() => {
    if (!id) return undefined;
    const aborter = new AbortController();
    setOne({ phase: 'loading' });
    DashboardsApi.open(id, viewerTimezone(), aborter.signal).then(
      (dashboard) => {
        if (!aborter.signal.aborted) setOne(dashboard.relation === 'owner' ? { phase: 'open', dashboard } : { phase: 'gone' });
      },
      (error: { statusCode?: number } | undefined) => {
        if (!aborter.signal.aborted) setOne({ phase: error?.statusCode === 404 ? 'gone' : 'failed' });
      },
    );
    const forget = onSessionEnd(() => {
      aborter.abort();
      setOne({ phase: 'failed' });
    });
    return () => {
      forget();
      aborter.abort();
    };
  }, [id, attempt]);

  return { one, again };
}
