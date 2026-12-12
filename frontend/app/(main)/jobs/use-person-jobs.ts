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

  useEffect(() => {
    if (!data) return;
    const before = firstPage.current;
    firstPage.current = data.runs;
    if (!paged) {
      setCursor(data.nextCursor);
      return;
    }
    // After Load more the cursor stays; a job a newer one pushed off the first page sits just before the older pages,
    // or it would be in neither list. One gone from inside the page's range was removed, and stays gone.
    const last = data.runs[data.runs.length - 1];
    if (before === null || last === undefined) return;
    const shown = new Set(data.runs.map((r) => r.runId));
    const slid = before.filter((r) => !shown.has(r.runId) && r.createdAt <= last.createdAt);
    if (slid.length === 0) return;
    setOlder((rows) => {
      const known = new Set(rows.map((r) => r.runId));
      return [...slid.filter((r) => !known.has(r.runId)), ...rows];
    });
  }, [data, paged]);

  const runs = useMemo(() => {
    const first = data?.runs ?? [];
    const known = new Set(first.map((r) => r.runId));
    return [...first, ...older.filter((r) => !known.has(r.runId))];
  }, [data, older]);

  const loadMore = useCallback(() => {
    if (!cursor || loadingMore) return;
    setLoadingMore(true);
    fetchMorePersonJobs(cursor, PERSON_JOBS_PAGE)
      .then((page) => {
        setOlder((rows) => [...rows, ...page.runs]);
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
