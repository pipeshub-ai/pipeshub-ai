'use client';

import useSWR from 'swr';
import { apiClient } from '@/lib/api';
import { SWR_NS, SWR_POLICY } from '@/lib/api/swr-cache';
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

export interface BuildInfoSource {
  /** `undefined` while unknown or unreadable, `null` when this build does not show it: both draw nothing. */
  info: BuildInfoView | null | undefined;
  /** The build the server answers for now, read again; what is shown is updated with it. */
  readNow: () => Promise<BuildInfoView | null>;
}

/**
 * For admins only (the route answers admins only). Read again on a mount after 30 s and when the tab regains focus:
 * a server upgraded or rolled back under an open page serves another build, and the page must not keep naming the old
 * one as the one running.
 */
export function useBuildInfoSource(isAdmin: boolean): BuildInfoSource {
  // A read that fails after one that succeeded keeps what that one read: SWR keeps its data beside the error.
  const { data, mutate } = useSWR(isAdmin ? KEY : null, fetchBuildInfo, SWR_POLICY.list30s);
  return {
    info: data,
    readNow: async () => {
      const fresh = await fetchBuildInfo();
      await mutate(fresh, { revalidate: false });
      return fresh;
    },
  };
}

/** The build info for the signed-in user, when they are an admin. */
export function useBuildInfo(): BuildInfoSource {
  return useBuildInfoSource(useEnterprisePrompt());
}

/** `useBuildInfo` for a caller that already knows whether the user is an admin (the settings sidebar does). */
export function useBuildInfoFor(isAdmin: boolean): BuildInfoView | null | undefined {
  return useBuildInfoSource(isAdmin).info;
}
