import type { ReactNode } from 'react';
import type { OrgExistsResponse } from '@/lib/api/org-exists-public';

/**
 * What an edition shows on the sign-up form about the data it shares, and what the person chose there.
 * The page owns none of it; editions plug in via config.ts (`useSignUpNotice`).
 */
export interface SignUpNotice {
  /** What to show above the submit button; null when there is nothing. */
  node: ReactNode;
  /** Sent with the sign-up: the person asked not to be emailed. */
  contactOptOut: boolean;
}

/**
 * The deployment's answer to GET /api/v1/org/exists: undefined while it is being asked, null when
 * it could not be asked.
 */
export type OrgExistsAnswer = OrgExistsResponse | null | undefined;

const NO_NOTICE: SignUpNotice = { node: null, contactOptOut: false };

/** For an edition that shows nothing on the sign-up form. */
export function useNoSignUpNotice(_answer: OrgExistsAnswer, _disabled: boolean): SignUpNotice {
  return NO_NOTICE;
}
