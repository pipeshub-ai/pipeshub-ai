'use client';

import { useCallback, useEffect, useRef, useState } from 'react';

// Small files are indexed within seconds, a long queue takes hours: read often at first, then every 20 seconds.
const FIRST_POLL_MS = 3_000;
const MAX_POLL_MS = 20_000;
const BACKOFF = 1.5;

/** A request is taken up by a worker first, so for a moment after it nothing reads as queued yet. */
const REQUESTED_FOR_MS = 20_000;

/**
 * Calls `refresh` again and again while `active`, one call at a time, and not while the page is hidden; a page shown
 * again is refreshed at once. The returned function keeps it reading for a moment after a request that will make
 * `active` true only once a worker has taken it up.
 */
export function usePollWhile(active: boolean, refresh: () => Promise<unknown>): () => void {
  const [requested, setRequested] = useState(0);
  const latest = useRef(refresh);
  useEffect(() => {
    latest.current = refresh;
  });

  useEffect(() => {
    if (!requested) return;
    const timer = setTimeout(() => setRequested(0), REQUESTED_FOR_MS);
    return () => clearTimeout(timer);
  }, [requested]);

  const polling = active || requested > 0;
  useEffect(() => {
    if (!polling) return;
    let delay = FIRST_POLL_MS;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let running = false;
    let stopped = false;

    const schedule = () => {
      clearTimeout(timer);
      if (!stopped && !document.hidden) timer = setTimeout(() => void run(), delay);
    };
    const run = async () => {
      if (running) return;
      running = true;
      // A failed read is tried again on the next turn; the page keeps what it shows.
      await latest.current().catch(() => {});
      running = false;
      delay = Math.min(delay * BACKOFF, MAX_POLL_MS);
      schedule();
    };
    const onVisibility = () => {
      clearTimeout(timer);
      if (document.hidden) return;
      delay = FIRST_POLL_MS;
      void run();
    };

    schedule();
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      stopped = true;
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [polling]);

  return useCallback(() => setRequested((n) => n + 1), []);
}
