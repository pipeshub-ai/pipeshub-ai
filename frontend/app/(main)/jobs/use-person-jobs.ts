'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import useSWR from 'swr';
import { isProcessedError } from '@/lib/api/api-error';
import { describeFailure } from '@/lib/api/error-description';
import { SWR_POLICY } from '@/lib/api/swr-cache';
import { PERSON_JOBS_KEY, PERSON_JOBS_PAGE } from '@/lib/harness-jobs/swr-keys';
import type { PersonRuns } from '@/lib/contracts/harness/generated/ext/pipeshub/api/person-runs';
import { fetchMorePersonJobs, fetchPersonJobs } from './api';

type PersonRun = PersonRuns['runs'][number];

export interface PersonJobs {
  runs: PersonRun[];
  loading: boolean;
  /** The first read failed and nothing is shown. */
  failed: boolean;
  /** Why it failed, in the server's words when they were written for a reader, with its reference; else empty. */
  failedReason: string;
  hasMore: boolean;
  loadingMore: boolean;
  loadMore: () => void;
  retry: () => void;
}

/**
 * The caller's jobs: the first page from the shared cache key (refreshed by pushes and a job's end, §6), and the
 * pages after it read on Load more. A refresh of the first page replaces those rows; the older pages stay.
 */
export function usePersonJobs(): PersonJobs {
  const { data, error, isLoading, mutate } = useSWR(PERSON_JOBS_KEY, fetchPersonJobs, SWR_POLICY.list30s);
  const [older, setOlder] = useState<PersonRun[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  // The first page as last read (its rows' ids and its cursor), whether Load more has run since it was read, and a
  // generation a restart bumps so a Load more started before it is dropped when it answers.
  const firstPage = useRef<string | null>(null);
  const paged = useRef(false);
  const generation = useRef(0);

  // A first page that changed restarts the older pages from its own cursor: rows Load more read past its end may now
  // sit between the two pages (a job pushed off it) or be gone (a deleted chat's), and only the server's next read can
  // tell. An unchanged page keeps the cursor, so the walk past deleted chats' jobs is not read again.
  useEffect(() => {
    if (!data) return;
    const shape = JSON.stringify([data.runs.map((r) => r.runId), data.nextCursor]);
    if (shape === firstPage.current) return;
    firstPage.current = shape;
    if (paged.current) {
      paged.current = false;
      generation.current += 1;
      setOlder([]);
    }
    setCursor(data.nextCursor);
  }, [data]);

  const runs = useMemo(() => {
    const first = data?.runs ?? [];
    const known = new Set(first.map((r) => r.runId));
    return [...first, ...older.filter((r) => !known.has(r.runId))];
  }, [data, older]);

  const loadMore = useCallback(() => {
    if (!cursor || loadingMore) return;
    setLoadingMore(true);
    paged.current = true;
    const started = generation.current;
    fetchMorePersonJobs(cursor, PERSON_JOBS_PAGE)
      .then((page) => {
        if (generation.current !== started) return;
        setOlder((rows) => {
          const known = new Set(rows.map((r) => r.runId));
          return [...rows, ...page.runs.filter((r) => !known.has(r.runId))];
        });
        setCursor(page.nextCursor);
      })
      .catch(() => {
        // The rows already shown stay; Load more stays offered.
      })
      .finally(() => setLoadingMore(false));
  }, [cursor, loadingMore]);

  return {
    runs,
    loading: isLoading && !data,
    failed: Boolean(error) && !data,
    failedReason: !data && isProcessedError(error) ? describeFailure(error) : '',
    hasMore: Boolean(cursor),
    loadingMore,
    loadMore,
    retry: () => void mutate(),
  };
}
