'use client';

import useSWR from 'swr';
import { SWR_NS } from '@/lib/api/swr-cache';
import { LICENSE_NOTICE_POLICY } from '@/app/components/license-notices/use-license-notice';
import { useEnterprisePrompt } from '@/lib/hooks/use-enterprise-prompt';
import { LicenseApi } from './api';
import type { LicenseStatusView } from './types';

/**
 * The plan this installation is on, as admins see it named: Community Edition without a key in force,
 * Business while one is (a trial and a development key are Business too). In code the plan keeps the
 * key's type name, `pro`; only what admins read says Business. Enterprise Edition is a separate build,
 * never this one.
 */
export type CurrentPlan = 'community' | 'pro' | 'proTrial' | 'proDevelopment';

const IN_FORCE: ReadonlySet<string> = new Set(['active', 'expiring', 'grace']);
const PRO_BY_TYPE: Readonly<Record<string, CurrentPlan>> = {
  pro: 'pro',
  trial: 'proTrial',
  development: 'proDevelopment',
};

export function planOf(view: LicenseStatusView): CurrentPlan {
  if (!view.license || !IN_FORCE.has(view.status)) return 'community';
  return PRO_BY_TYPE[view.license.type] ?? 'community';
}

export const isPro = (plan: CurrentPlan | undefined): boolean => plan !== undefined && plan !== 'community';

const LICENSE_STATUS_KEY = [SWR_NS.licenseStatus] as const;

const fetchPlan = async (): Promise<CurrentPlan> => planOf(await LicenseApi.getStatus({ quiet: true }));

// Read again every 5 minutes, as the license notice is (its short dedupe window lets every tick fetch): a key
// ends or starts on its own dates. The poll stops while the last read failed, so a failed read is retried
// with SWR's backoff instead, except a 401: it has already been through a token refresh and a replay, and
// retrying it would refresh again each time (the app's own rule, in the main layout's SWR config).
const PLAN_POLICY = {
  ...LICENSE_NOTICE_POLICY,
  shouldRetryOnError: (error: { statusCode?: number } | undefined) => error?.statusCode !== 401,
};

/**
 * For admins (the license status is theirs only): undefined until known, and while it can't be read, so
 * nothing claims a plan it hasn't checked. A key installed or renewed on the License page refreshes it.
 */
export function useCurrentPlan(): CurrentPlan | undefined {
  const isAdmin = useEnterprisePrompt();
  const { data, error } = useSWR(isAdmin ? LICENSE_STATUS_KEY : null, fetchPlan, PLAN_POLICY);
  // A failed refresh keeps the last answer in `data`: it may no longer be true, so it is not shown.
  return error ? undefined : data;
}

/** The translation key of `plan`'s name: the edition's, or the license type's for Business and its trial and development keys. */
export const planLabelKey = (plan: CurrentPlan): string =>
  ({
    community: 'workspace.enterprise.overview.plans.community.name',
    pro: 'workspace.license.type.pro',
    proTrial: 'workspace.license.type.trial',
    proDevelopment: 'workspace.license.type.development',
  })[plan];
