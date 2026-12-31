'use client';

import useSWR from 'swr';
import { SWR_POLICY } from '@/lib/api/swr-cache';
import { ORG_KEYS, OrgApi } from './api';

// Its name is on every page, and a hook that mounts later does not ask again while one that failed is on screen (SWR):
// one failed read would leave the session without it. A 401 is not asked again: apiClient owns sign-out.
const READ_AGAIN = {
  shouldRetryOnError: (error: unknown) => (error as { statusCode?: number } | null)?.statusCode !== 401,
  errorRetryCount: 4,
  errorRetryInterval: 10_000,
} as const;

/** The current org, read once per session; `OrgApi.updateOrg` refreshes it. Not `wanted`: nothing is asked. */
export function useOrg(wanted = true) {
  return useSWR(wanted ? ORG_KEYS.details : null, () => OrgApi.getOrg(), { ...SWR_POLICY.sessionStable, ...READ_AGAIN });
}

/** The org logo as a data URL (null when none), read once per session; logo writes update it. */
export function useOrgLogo() {
  return useSWR(ORG_KEYS.logo, () => OrgApi.getLogoUrl(), SWR_POLICY.sessionStable);
}
