import { EDITION_ACTIVITY_TYPES, EDITION_LOGIN_MODES } from '../../edition';

export const userActivitiesType = {
  LOGIN: 'LOGIN',
  LOGOUT: 'LOGOUT',
  OTP_GENERATE: 'OTP GENERATE',
  LOGIN_ATTEMPT: 'LOGIN ATTEMPT',
  WRONG_PASSWORD: 'WRONG PASSWORD',
  WRONG_OTP: 'WRONG OTP',
  REFRESH_TOKEN: 'REFRESH TOKEN',
  PASSWORD_CHANGED: 'PASSWORD CHANGED',
  ROLE_CHANGED: 'ROLE CHANGED',
  ACCOUNT_BLOCKED: 'ACCOUNT BLOCKED',
  ACCOUNT_DELETED: 'ACCOUNT DELETED',
  ACCOUNT_RESTORED: 'ACCOUNT RESTORED',
  ACCOUNT_DISABLED: 'ACCOUNT DISABLED',
  ACCOUNT_ENABLED: 'ACCOUNT ENABLED',
} as const;

/** What a person's "last active" time is the newest of: a sign-in, or the app carrying one on. */
export const LAST_ACTIVE_ACTIVITIES: readonly string[] = [
  userActivitiesType.LOGIN,
  userActivitiesType.REFRESH_TOKEN,
];

export type UserActivityType =
  (typeof userActivitiesType)[keyof typeof userActivitiesType];

/**
 * The entries of an account removed, switched off or back on. Every release stores the entry before it changes the account, and leaves
 * the account as it is when that fails. The least and the greatest as text: no other type is between them.
 */
export const ACCOUNT_CHANGES = {
  first: userActivitiesType.ACCOUNT_DELETED,
  last: userActivitiesType.ACCOUNT_RESTORED,
} as const;

export const isAccountChange = (activityType: string): boolean =>
  activityType >= ACCOUNT_CHANGES.first && activityType <= ACCOUNT_CHANGES.last;

/**
 * Every activity type a store must accept: the document schema and the PostgreSQL store both check against this list.
 * An edition adds its own through `EDITION_ACTIVITY_TYPES`.
 */
export const USER_ACTIVITY_TYPES: readonly string[] = [
  ...new Set([...Object.values(userActivitiesType), ...EDITION_ACTIVITY_TYPES]),
];

const BUILT_IN_LOGIN_MODES = [
  'OTP',
  'PASSWORD',
  'AUTH SERVICE',
  'GOOGLE OAUTH',
  'MICROSOFT OAUTH',
  'SSO',
  'AZUREAD OAUTH',
  'OAUTH',
  'GITHUB OAUTH',
] as const;

export type UserLoginMode = (typeof BUILT_IN_LOGIN_MODES)[number];

/** Every login mode a store must accept; an edition adds its own through `EDITION_LOGIN_MODES`. */
export const USER_LOGIN_MODES: readonly string[] = [
  ...new Set([...BUILT_IN_LOGIN_MODES, ...EDITION_LOGIN_MODES]),
];

export const SESSION_INVALIDATING_ACTIVITIES = [
  userActivitiesType.LOGOUT,
  userActivitiesType.PASSWORD_CHANGED,
  userActivitiesType.ROLE_CHANGED,
  userActivitiesType.ACCOUNT_BLOCKED,
  userActivitiesType.ACCOUNT_DELETED,
  userActivitiesType.ACCOUNT_RESTORED,
  // SEC-AZ-08: a deactivation ends the sessions handed out before it, so a reactivation resumes none of them.
  userActivitiesType.ACCOUNT_DISABLED,
] as const;

/** Whether a token names when its session began (`sst`). A token that does not is never trusted: it fails closed. */
export const hasSessionStart = (sst: unknown): sst is number =>
  typeof sst === 'number' && Number.isFinite(sst);

/**
 * Whether `activity` ended the session that began at `sessionStart` (milliseconds; the `sst` claim every session token
 * carries, set at sign-in and copied unchanged through every refresh and derived token).
 *
 * A session has ended when any session-ending event for the account has a time at or after its start. There is no
 * allowance for any type of event: a person who changes their own password signs in afresh, and so gets a session
 * that starts after the change, and no other event issues the account a token. A session with no recorded start
 * (a token from before the claim existed) has ended.
 */
export function activityEndsSession(
  activity: { activityType?: string; createdAt?: Date | null },
  sessionStart: number | undefined,
): boolean {
  if (!hasSessionStart(sessionStart)) return true;
  return (activity.createdAt?.getTime() || 0) >= sessionStart;
}
