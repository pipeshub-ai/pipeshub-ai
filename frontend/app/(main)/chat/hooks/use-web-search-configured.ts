'use client';

import useSWR from 'swr';
import { SWR_NS, SWR_POLICY } from '@/lib/api/swr-cache';
import { WebSearchApi } from '@/app/(main)/workspace/web-search/api';

/**
 * Whether an admin has set web search up (a provider that can search is the default).
 * `null` while unknown: still loading, the read failed, or an older server sends no flag.
 * Callers treat unknown as set up, so a failed read never takes web search away,
 * and this background read never toasts: the user did not ask for it and nothing they do fails.
 */
function useWebSearchConfig() {
  const { data } = useSWR(
    [SWR_NS.webSearchConfig] as const,
    () => WebSearchApi.getConfig({ suppressErrorToast: true }),
    SWR_POLICY.list60s,
  );
  return data;
}

export function useWebSearchConfigured(): boolean | null {
  const configured = useWebSearchConfig()?.configured;
  return typeof configured === 'boolean' ? configured : null;
}

/** An admin switched web search off. It then also reads as not configured, but its providers are set up. */
export function useWebSearchSwitchedOff(): boolean {
  return useWebSearchConfig()?.enabled === false;
}
