import type { Tx } from '../uow';

/**
 * Activity repository: the append-only record of sign-ins, sign-outs, lockouts,
 * password and role changes. The newest session-ending entry is what every
 * authenticated request checks, so `latestSessionEnding` is the hot read.
 */
export type ActivityType =
  | 'LOGIN'
  | 'LOGOUT'
  | 'LOGIN ATTEMPT'
  | 'OTP GENERATE'
  | 'WRONG OTP'
  | 'WRONG PASSWORD'
  | 'REFRESH TOKEN'
  | 'PASSWORD CHANGED'
  | 'ROLE CHANGED'
  | 'ACCOUNT BLOCKED'
  | 'ACCOUNT DELETED'
  | 'ACCOUNT RESTORED';

export interface NewActivity {
  activityType: string;
  /** Absent for attempts made before the person is known. */
  email?: string;
  userId?: string;
  orgId?: string;
  ipAddress: string | undefined;
  loginMode?: string;
}

export interface ActivityDto {
  _id: string;
  email?: string;
  userId?: string;
  orgId?: string;
  activityType: string;
  loginMode?: string;
  ipAddress: string;
  isDeleted?: boolean;
  createdAt?: Date;
  updatedAt?: Date;
}

/** A row of the retention walk. */
export interface ActivityAgeRow {
  id: string;
  /** Absent for an attempt made before the person was known. */
  userId?: string;
  activityType: string;
  isDeleted: boolean;
  /** An older release's account change that no pass has looked at: it stays. */
  unsettled?: boolean;
}

/** An account that an older release removed, switched off or back on; the entry is stored before the account changes. */
export interface AccountChange {
  id: string;
  userId?: string;
  /** Back on: restored or switched on. */
  back: boolean;
  at: Date;
}

/** A person and an activity type. */
export interface ActivityKey {
  userId: string;
  activityType: string;
}

/** One page of the newest session-ending entry per person, in person-id order; `next` is the cursor for the page after, null at the end. */
export interface SessionEndingPage {
  rows: Array<{ userId: string; activityType: string; createdAt: Date }>;
  next: string | null;
}

export interface ActivityRepository {
  /** With `tx`, one unit with what else it writes; the entry is then of the organisation the unit is for. */
  record(entry: NewActivity, tx?: Tx): Promise<void>;
  /** One write for several entries (a role change reaches every membership). */
  recordMany(entries: NewActivity[]): Promise<void>;
  /** The newest sign-out, password change, role change, lock, removal or restore of this person. */
  latestSessionEnding(
    userId: string,
    orgId: string,
  ): Promise<ActivityDto | null>;
  /**
   * Session-ending entries of these people created at or after `since`, newest first (the caller keeps the first per
   * person and organisation).
   */
  listSessionEndingSince(
    userIds: string[],
    since: Date,
  ): Promise<ActivityDto[]>;
  /** Removes the entries of this person in the organisation (their account is being erased), an `AccountChange` excepted; number removed. */
  deleteForUser(orgId: string, userId: string): Promise<number>;
  /**
   * One organisation's session-ending entries created at or after `since`, the newest per person, `limit` people per page in id
   * order after the cursor `after` (null for the first page). Reads that organisation's rows only.
   */
  listSessionEndingPage(
    orgId: string,
    since: Date,
    after: string | null,
    limit: number,
  ): Promise<SessionEndingPage>;
  /** When each of these people last signed in or used their sign-in; a person who never did is left out. */
  lastActive(
    orgId: string,
    userIds: readonly string[],
  ): Promise<Array<{ userId: string; at: Date }>>;
  /** The newest password change of this person. */
  latestPasswordChange(
    userId: string,
    orgId: string,
  ): Promise<ActivityDto | null>;
  /**
   * Up to `limit` of the organisation's rows created before `cutoff`, by id after `after`. `orgId` null reads the rows
   * that name no organisation (attempts recorded before the person was known to one; PostgreSQL keeps none).
   */
  pageOlderThan(
    orgId: string | null,
    q: { cutoff: Date; after?: string; limit: number },
  ): Promise<ActivityAgeRow[]>;
  /** The id of each person's newest live row of each type asked for, however old it is. */
  newestLiveIds(
    orgId: string | null,
    keys: readonly ActivityKey[],
  ): Promise<string[]>;
  /** Removes these rows of the organisation; how many went. */
  deleteByIds(orgId: string | null, ids: readonly string[]): Promise<number>;
  /**
   * The first organisation id after `after` (null: from the start) that rows name but no organisation record holds,
   * removed ones included; null when there is none. PostgreSQL: always null, since an organisation's row is never
   * removed there (its erase keeps it) and a read across organisations needs a vetted function.
   */
  nextVanishedOrgId(after: string | null): Promise<string | null>;
  /** The first organisation after `after` (null: from the start) with an `AccountChange` to look at. PostgreSQL: none, a trigger writes those holds. */
  nextOrgWithChanges(after: string | null): Promise<string | null>;
  /** The organisation's changes to look at, in id order after `after`. */
  openChanges(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<AccountChange[]>;
  /** The holds for these changes are written. */
  noteChangesSettled(orgId: string, ids: readonly string[]): Promise<void>;
}
