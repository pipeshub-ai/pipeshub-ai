'use client';

import useSWR from 'swr';
import { apiClient } from '@/lib/api';
import { SWR_NS } from '@/lib/api/swr-cache';
import { useEnterprisePrompt } from '@/lib/hooks/use-enterprise-prompt';

/** `GET /api/v1/build-info`: what the image was built from. Either value is null when the build did not set it. */
export interface BuildInfoView {
  edition: 'community' | 'enterprise';
  version: string | null;
  commitId: string | null;
}

const KEY = [SWR_NS.buildInfo] as const;

async function fetchBuildInfo(): Promise<BuildInfoView | null> {
  try {
    const { data } = await apiClient.get<BuildInfoView>('/api/v1/build-info', { suppressErrorToast: true });
    return data;
  } catch (error) {
    // 404: this build does not show its version (an edition can turn it off).
    if ((error as { statusCode?: number })?.statusCode === 404) return null;
    throw error;
  }
}

/** A commit as people quote it: its first 10 characters. */
export const shortCommit = (commitId: string): string => commitId.slice(0, 10);

/**
 * For admins only (the route answers admins only). `undefined` while unknown or unreadable, `null` when this build does
 * not show it: both draw nothing. A build never changes while the page is open, so it is read once.
 */
export function useBuildInfo(): BuildInfoView | null | undefined {
  return useBuildInfoFor(useEnterprisePrompt());
}

/** `useBuildInfo` for a caller that already knows whether the user is an admin (the settings sidebar does). */
export function useBuildInfoFor(isAdmin: boolean): BuildInfoView | null | undefined {
  const { data, error } = useSWR(isAdmin ? KEY : null, fetchBuildInfo, {
    revalidateOnFocus: false,
    revalidateIfStale: false,
    shouldRetryOnError: false,
  });
  return error ? undefined : data;
}
