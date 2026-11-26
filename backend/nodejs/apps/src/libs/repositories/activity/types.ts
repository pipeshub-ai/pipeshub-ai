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

export interface ActivityPurgeOptions {
  /** Rows created before this may go. */
  cutoff: Date;
  /** Rows read per page. */
  limit: number;
  /** `next` of the previous page; absent starts from the oldest row. */
  after?: string;
  /** Count what would go, delete nothing. */
  dryRun: boolean;
  /** Only this organisation's rows. */
  orgId?: string;
}

export interface ActivityPurgePage {
  scanned: number;
  /** Would-delete in dry-run. */
  deleted: number;
  kept: number;
  /** Where the next page starts; null once the rows past the cutoff are all read. */
  next: string | null;
}

export interface ActivityRepository {
  record(entry: NewActivity): Promise<void>;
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
  /** Removes every entry of this person in the organisation (their account is being erased); number removed. */
  deleteForUser(orgId: string, userId: string): Promise<number>;
  /** The newest password change of this person. */
  latestPasswordChange(
    userId: string,
    orgId: string,
  ): Promise<ActivityDto | null>;
  /**
   * One page of rows created before the cutoff, oldest first: deletes those no read can return. Every read takes a
   * person's newest live row of a type, so that row is kept however old it is (a sign-out from a year ago still ends
   * a token issued before it); older rows of the same person and type, removed rows and attempts with no person go.
   */
  purgeBatch(opts: ActivityPurgeOptions): Promise<ActivityPurgePage>;
}
