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
  // Set by the first Load more, even one that found no rows (a page past deleted chats' jobs), so a refresh of the
  // first page does not move the cursor back.
  const [paged, setPaged] = useState(false);
  const firstPage = useRef<PersonRun[] | null>(null);
  // Bumped when the older pages restart: a Load more started before then answers for a cursor no longer held.
  const generation = useRef(0);

  useEffect(() => {
    if (!data) return;
    const before = firstPage.current;
    firstPage.current = data.runs;
    if (!paged) {
      setCursor(data.nextCursor);
      return;
    }
    // After Load more a refresh keeps the cursor past deleted chats' jobs, unless newer jobs may have pushed rows past
    // the first page's end: then the rows between are the server's to list again (a pushed-off job comes back, a
    // deleted chat's does not), so the older pages restart from the new end. An empty refresh moves nothing.
    const was = before?.[before.length - 1];
    const now = data.runs[data.runs.length - 1];
    if (now === undefined) return;
    const moved = was === undefined ? data.runs.length >= PERSON_JOBS_PAGE : listedBefore(now, was);
    if (!moved) return;
    generation.current += 1;
    setOlder([]);
    setCursor(data.nextCursor);
  }, [data, paged]);

  const runs = useMemo(() => {
    const first = data?.runs ?? [];
    const known = new Set(first.map((r) => r.runId));
    return [...first, ...older.filter((r) => !known.has(r.runId))];
  }, [data, older]);

  const loadMore = useCallback(() => {
    if (!cursor || loadingMore) return;
    setLoadingMore(true);
    const started = generation.current;
    fetchMorePersonJobs(cursor, PERSON_JOBS_PAGE)
      .then((page) => {
        if (generation.current !== started) return;
        setOlder((rows) => {
          const known = new Set(rows.map((r) => r.runId));
          return [...rows, ...page.runs.filter((r) => !known.has(r.runId))];
        });
        setCursor(page.nextCursor);
        setPaged(true);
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

/** Whether `a` comes before `b` in the list's order: newest first, ties by run id, descending (as the server pages). */
function listedBefore(a: PersonRun, b: PersonRun): boolean {
  return a.createdAt > b.createdAt || (a.createdAt === b.createdAt && a.runId > b.runId);
}
