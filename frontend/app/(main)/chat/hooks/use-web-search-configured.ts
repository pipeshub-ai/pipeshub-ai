'use client';

import useSWR from 'swr';
import { SWR_NS, SWR_POLICY } from '@/lib/api/swr-cache';
import { usePageSettled } from '@/lib/utils/page-opening';
import { WebSearchApi } from '@/app/(main)/workspace/web-search/api';

/**
 * Whether an admin has set web search up (a provider that can search is the default).
 * `null` while unknown: still loading, the read failed, or an older server sends no flag.
 * Callers treat unknown as set up, so a failed read never takes web search away,
 * and this background read never toasts: the user did not ask for it and nothing they do fails.
 * Only the + menu shows it, so a page that opens reads it once it has settled.
 */
function useWebSearchConfig() {
  const settled = usePageSettled();
  const { data } = useSWR(
    settled ? ([SWR_NS.webSearchConfig] as const) : null,
    () => WebSearchApi.getConfig({ suppressErrorToast: true }),
    SWR_POLICY.list60s,
  );
  return data;
}

export function useWebSearchConfigured(): boolean | null {
  const configured = useWebSearchConfig()?.configured;
  return typeof configured === 'boolean' ? configured : null;
}

/** The org switch is off. An agent chat loses web search then, whatever providers its agent has. */
export function useWebSearchOrgOff(): boolean {
  return useWebSearchConfig()?.enabled === false;
}

/** An admin switched web search off while a default provider is still stored; with none stored it is simply not set up. */
export function useWebSearchSwitchedOff(): boolean {
  const config = useWebSearchConfig();
  return config?.enabled === false && Boolean(config.providers?.some((p) => p.isDefault));
}
