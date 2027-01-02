/**
 * User repository: the people (and service accounts) of an organisation.
 *
 * Rows leave as plain objects with every id as a string; dates stay `Date` so a
 * response built from them serialises as the document did. No driver type
 * appears here. Methods are use cases, not filters: "live" means not removed,
 * and who may see what is the caller's decision.
 *
 * Every method that reads or writes inside one organisation takes its id; the
 * only cross-organisation calls are on `IdentityPort`.
 */
import type { ProjectMemberRole } from '../../../modules/projects/types/project.interfaces';
import type { Tx } from '../uow';
import type {
  AccountToClose,
  AddressHolder,
  ChangedAccount,
} from './push-hold';

export type { AccountToClose } from './push-hold';

export type UserRole = 'admin' | 'member';

/** A project an heir was a member of before they became its owner, and their role in it. */
export interface HeirProjectRole {
  projectId: string;
  role: ProjectMemberRole;
}

/**
 * Progress of a removed account's permanent erasure; `requestedAt` is epoch ms. Of a live account only `getForEdit`,
 * `getAny`, `listByEmails` and `restoreByEmails` return it (`restoredAt`), for the caller's own use, never for an answer.
 */
export interface UserPurgeState {
  requestedAt?: number;
  attempts?: number;
  lastError?: string;
  /** Who took over what the person owned (an admin); absent when nobody could. */
  heirUserId?: string;
  /** The projects the heir took over, given back by a restore while the heir still owns them. */
  handedOverProjects?: string[];
  /** The roles the heir had as a member of those projects, put back when they are given back. */
  heirProjectRoles?: HeirProjectRole[];
  /** The admin chose to delete what only the person reached: the purge deletes it instead of handing it over. */
  deleteData?: boolean;
  /**
   * On a restored, live account only: when it was restored (epoch ms), while what the heir took over is still being
   * given back. The whole state goes once that is done.
   */
  restoredAt?: number;
  /**
   * The `at` of an answer without `requestedAt` (from a service that does not echo it) that a later request was sent
   * after: it answers that earlier request, never this one. 0 for an answer without `at`.
   */
  retriedAnswerAt?: number;
}

export interface UserDto {
  _id: string;
  orgId: string;
  slug?: string;
  fullName?: string;
  firstName?: string;
  lastName?: string;
  middleName?: string;
  email: string;
  mobile?: string;
  hasLoggedIn?: boolean;
  designation?: string;
  kind?: 'human' | 'service';
  description?: string;
  isDisabled?: boolean;
  restoreOpId?: string;
  role?: UserRole;
  address?: Record<string, unknown>;
  isDeleted?: boolean;
  deletedBy?: string;
  deletedAt?: Date;
  purge?: UserPurgeState;
  createdAt?: Date;
  updatedAt?: Date;
  __v?: number;
}

/** Fields a caller may write on an account; anything else is ignored by the store. */
export type UserFields = Partial<
  Pick<
    UserDto,
    | 'fullName'
    | 'firstName'
    | 'lastName'
    | 'middleName'
    | 'email'
    | 'mobile'
    | 'hasLoggedIn'
    | 'designation'
    | 'role'
    | 'address'
    | 'kind'
    | 'description'
    | 'isDisabled'
    | 'isDeleted'
  >
> &
  Record<string, unknown>;

export interface DirectoryQuery {
  skip: number;
  limit: number;
  search?: string;
  /** Service accounts are left out unless the caller may see them. */
  includeServiceAccounts: boolean;
  hasLoggedIn?: boolean;
  /** `true`: only blocked people (or, with `hasLoggedIn`, either); `false`: only the unblocked. */
  blocked?: boolean;
  /** `true`: only deactivated people (or, with the filters above, either); `false`: only the others. */
  disabled?: boolean;
  groupIds?: string[];
  /** Joined in `[from, to)`; either bound may be left out. */
  createdAt?: TimeRange;
  /** Last signed in or used their sign-in in `[from, to)`; a person who never did matches no range. */
  lastActive?: TimeRange;
}

export interface TimeRange {
  from?: Date;
  to?: Date;
}

export interface UserWithGroupsDto {
  _id: string;
  userId?: string;
  orgId: string;
  fullName?: string;
  hasLoggedIn?: boolean;
  groups: Array<{ name: string; type: string }>;
}

export interface UserAccountState {
  kind?: 'human' | 'service';
  role?: UserRole;
  isDisabled?: boolean;
}

export interface UserAuthSnapshot {
  _id: string;
  email: string;
  fullName?: string;
  role?: UserRole;
  isDisabled?: boolean;
  kind?: 'human' | 'service';
}

export interface UserRoleSnapshot {
  role?: UserRole | null;
  kind?: string | null;
}

export interface MemberSummaryDto {
  _id: string;
  fullName?: string;
  firstName?: string;
  lastName?: string;
  email?: string;
}

/**
 * The admin-role lease a `withAdminLease` callback runs under. Nothing stops a holder
 * whose lease expired, so a write that removes an admin confirms the lease first.
 */
export interface AdminLease {
  /** True, and renewed for a full term, while the lease is still this holder's. */
  confirm(): Promise<boolean>;
}

export interface UserRepository {
  // --- single account
  /** The live account in this organisation. */
  getLive(orgId: string, id: string): Promise<UserDto | null>;
  /** The live account with stored defaults applied, for a caller about to change it. */
  getForEdit(orgId: string, id: string): Promise<UserDto | null>;
  /** Just the address of a live account. */
  getEmail(orgId: string, id: string): Promise<Pick<UserDto, 'email'> | null>;
  /** The account in this organisation whether or not it was removed. */
  getAny(orgId: string, id: string): Promise<UserDto | null>;
  /** The live account by id alone (session check: the token names the organisation). */
  getLiveById(id: string): Promise<UserDto | null>;
  /** Whether the account may hold a session at all, and with which role. */
  getAccountState(id: string): Promise<UserAccountState | null>;
  /** The few fields a token-authenticated request needs. */
  getAuthSnapshot(orgId: string, id: string): Promise<UserAuthSnapshot | null>;
  /** Role and kind of a not-removed account. */
  getRoleSnapshot(orgId: string, id: string): Promise<UserRoleSnapshot | null>;
  /**
   * Only the named fields of a live account in this organisation (token and
   * consent checks that need a few columns). `serviceOnly` also requires a
   * service account.
   */
  getLiveFields<K extends keyof UserDto>(
    orgId: string,
    id: string,
    fields: K[],
    opts?: { serviceOnly?: boolean; strict?: boolean },
  ): Promise<Pick<UserDto, K> | null>;
  /** The account in this organisation by id or address, removed ones included (delegation checks). */
  getByIdOrEmail<K extends keyof UserDto>(
    orgId: string,
    key: { id: string } | { email: string },
    fields: K[],
  ): Promise<Pick<UserDto, K> | null>;
  /** Who may sign in to the organisation: signed in before, not disabled, not a service account. `_id`, name and address only. */
  listSignInEligible(
    orgId: string,
  ): Promise<Array<Pick<UserDto, '_id' | 'fullName' | 'email'>>>;
  /** The live accounts at this address (in one organisation when `orgId` is given), only the named fields. */
  listLiveByEmail<K extends keyof UserDto>(
    email: string,
    fields: K[],
    orgId?: string,
  ): Promise<Array<Pick<UserDto, K>>>;
  /** An account at this address that is not removed (a row without the flag counts), as `{ _id, orgId, email }`. */
  findActiveByEmail(
    email: string,
  ): Promise<{ _id: string; orgId: string; email: string } | null>;
  /** The live accounts at this address, as `{ _id, orgId }`. */
  listLiveMembershipsByEmail(
    email: string,
  ): Promise<Array<{ _id: string; orgId: string }>>;
  /** Only the named fields of the live accounts with these ids, in any organisation. */
  listLiveFieldsByIds<K extends keyof UserDto>(
    ids: string[],
    fields: K[],
  ): Promise<Array<Pick<UserDto, K>>>;
  /** Only the named fields of the accounts with these ids, in any organisation and any state. */
  listFieldsByIds<K extends keyof UserDto>(
    ids: string[],
    fields: K[],
  ): Promise<Array<Pick<UserDto, K>>>;
  /** The id of the organisation's longest-standing not-removed account. */
  getOldestId(orgId: string): Promise<string | null>;
  /** The account whether or not it was removed, by id alone. */
  getAnyById(id: string): Promise<UserDto | null>;
  /** The live account in this organisation at this address. */
  getLiveByEmail(orgId: string, email: string): Promise<UserDto | null>;
  /** Name and address of an account, in any organisation (the caller is signed in as it). */
  getContact(
    id: string,
  ): Promise<Pick<UserDto, '_id' | 'fullName' | 'email'> | null>;
  /** An account at this address in any state, in any organisation (addresses are unique store-wide). */
  getByEmail(email: string): Promise<UserDto | null>;

  // --- lists
  listLiveByIds(orgId: string, ids: string[]): Promise<UserDto[]>;
  /**
   * Active human members (live, not disabled, not service accounts) of whom every token (lowercase) starts the first,
   * middle or last name, a word of the full name, or the address. `tier` says how the first token must match: 0 the
   * first name or the start of the full name, 1 the middle or last name or a later full-name word, 2 anyhow. Leaves out
   * `excludeIds`; by full name, then id; at most `limit`.
   */
  searchActiveMembers(
    orgId: string,
    tokens: string[],
    q: { tier: 0 | 1 | 2; excludeIds: string[]; limit: number },
  ): Promise<UserDto[]>;
  /** Active human members who have signed in and have a full name, leaving out `excludeIds`; by full name, then id; at most `limit`. */
  listNamedActiveMembers(
    orgId: string,
    limit: number,
    excludeIds: string[],
  ): Promise<UserDto[]>;
  /** Display names of live accounts among these ids (callers pass well-formed ids). */
  listNamesByIds(orgId: string, ids: string[]): Promise<MemberSummaryDto[]>;
  listAllLive(orgId: string): Promise<UserDto[]>;
  /** The ids of every account of the organisation, removed ones included. */
  listIdsInOrg(orgId: string): Promise<string[]>;
  /** Name, role and sign-in state for graph-listed users (removed ones included). */
  listSummariesByIds(
    orgId: string,
    ids: string[],
  ): Promise<Array<Pick<UserDto, '_id' | 'hasLoggedIn' | 'fullName' | 'role'>>>;
  listDirectory(
    orgId: string,
    q: DirectoryQuery,
  ): Promise<{ rows: UserDto[]; total: number }>;
  /** Every live account of the org with its groups; service accounts only with `includeServiceAccounts`. */
  listWithGroups(
    orgId: string,
    opts?: { includeServiceAccounts?: boolean },
  ): Promise<UserWithGroupsDto[]>;
  /** One page of a group's members; ids of accounts in another organisation are not listed. */
  listMembersPage(
    orgId: string,
    ids: string[],
    q: {
      search?: string;
      skip: number;
      limit: number;
      /** Service accounts are left out of the page and of the count unless this is set. */
      includeServiceAccounts?: boolean;
    },
  ): Promise<{ rows: MemberSummaryDto[]; total: number }>;
  /** Accounts at these addresses in this organisation, removed ones included. */
  listByEmails(orgId: string, emails: string[]): Promise<UserDto[]>;
  listAdminIds(orgId: string): Promise<string[]>;
  listServiceAccounts(orgId: string): Promise<UserDto[]>;
  /** Of these ids, the ones that are service accounts of this organisation. */
  serviceAccountIdsAmong(orgId: string, ids: string[]): Promise<string[]>;
  getServiceAccount(orgId: string, id: string): Promise<UserDto | null>;
  countActiveAdmins(orgId: string, tx?: Tx): Promise<number>;
  /** Accounts not removed, invited ones too; service accounts only when `withServiceAccounts`. */
  countLive(orgId: string, withServiceAccounts: boolean): Promise<number>;

  // --- address checks
  existsLiveEmail(email: string): Promise<boolean>;
  /** Another live account in this organisation holds the address. */
  emailTakenByOther(
    orgId: string,
    email: string,
    exceptId: string,
  ): Promise<boolean>;
  /** Any account, anywhere, other than this one holds the address. */
  emailTakenElsewhere(email: string, exceptId: string): Promise<boolean>;
  /** A removed account of this organisation holds the address. */
  hasRemovedAccount(orgId: string, email: string): Promise<boolean>;

  // --- writes
  /** Throws `UniqueConstraintError{key}` on a duplicate address or slug. */
  create(orgId: string, fields: UserFields, tx?: Tx): Promise<UserDto>;
  createMany(orgId: string, rows: UserFields[], tx?: Tx): Promise<UserDto[]>;
  /** Writes the given fields on the live account; null when there is none. */
  updateProfile(
    orgId: string,
    id: string,
    fields: UserFields,
    tx?: Tx,
  ): Promise<UserDto | null>;
  /**
   * Marks the account removed (kept for restore); null when there is none, with `onlyMember` when it is an admin at
   * the moment of the write, and with `onlyLive` when it was already removed (of two removals at once, one gets null).
   * With `tx`, only if that commits.
   */
  markDeleted(
    orgId: string,
    id: string,
    extra?: {
      signedOut?: boolean;
      deletedBy?: string;
      onlyMember?: boolean;
      onlyLive?: boolean;
      /** Stored as `purge.heirUserId` (null: nobody took over). */
      heirUserId?: string | null;
      /** Stored as `purge.handedOverProjects`, with the heir. */
      handedOverProjects?: string[];
      /** Stored as `purge.heirProjectRoles`, with the heir. */
      heirProjectRoles?: HeirProjectRole[];
      /** Stored as `purge.deleteData`, with or without an heir. */
      deleteData?: boolean;
      /** Undoes an account this request made: its address is not remembered as used. */
      undoCreate?: boolean;
    },
    tx?: Tx,
  ): Promise<UserDto | null>;
  /**
   * One organisation's accounts removed at or after `since` (when: the row's last change), `limit` per page in id order after the
   * cursor `after` (null for the first page); `next` is the cursor for the page after, null at the end. Reads that organisation only.
   */
  listRemovedSincePage(
    orgId: string,
    since: Date,
    after: string | null,
    limit: number,
  ): Promise<{
    rows: Array<{ id: string; removedAt: Date }>;
    next: string | null;
  }>;
  /**
   * Brings removed accounts at these addresses back as members, clearing `deletedAt`; returns every live account at
   * them, restored now or already live. `purge` stays, with `restoredAt`, until `setOpenRestore` clears it. An account
   * whose erasure has started stays removed, and so does a person the graph is not closed for (`prepareReturn`, `noteClosed`;
   * the close step is `services/account-return.service.ts`).
   */
  restoreByEmails(orgId: string, emails: string[], tx?: Tx): Promise<UserDto[]>;
  /** Writes what is still to be given back to the person restored at `restoredAt` (null: nothing), while that restore is open. */
  setOpenRestore(
    orgId: string,
    id: string,
    restoredAt: number,
    purge: UserPurgeState | null,
    tx?: Tx,
  ): Promise<void>;
  /**
   * Inside `tx`, holds the account restored at `restoredAt` while that restore is open, until `tx` ends, so a removal of
   * it and the caller's write cannot both commit; false when the restore is closed or the account was removed again.
   */
  holdOpenRestore(
    orgId: string,
    id: string,
    restoredAt: number,
    tx?: Tx,
  ): Promise<boolean>;
  /**
   * Takes one project off `purge.heirProjectRoles` of the person restored at `restoredAt`, while that restore is open.
   * False when it is not on the list any more: another run took it, and its role is not this run's to give.
   */
  takeHeirProjectRole(
    orgId: string,
    id: string,
    restoredAt: number,
    projectId: string,
    tx?: Tx,
  ): Promise<boolean>;
  /** Puts back what `takeHeirProjectRole` took, for a store without transactions, while that restore is open. */
  putBackHeirProjectRole(
    orgId: string,
    id: string,
    restoredAt: number,
    role: HeirProjectRole,
  ): Promise<void>;
  /**
   * First step of bringing back people who were removed or suspended: makes every lesser hold full with a new life, and names the accounts the
   * graph is still to be closed for. An account that is to be looked up stays so, and is closed too: nothing shows that it was never on.
   */
  prepareReturn(orgId: string, ids: string[]): Promise<AccountToClose[]>;
  /**
   * Second step, after the graph was closed for them; false when one of them came back, was erased or was removed again
   * since it was named.
   */
  noteClosed(orgId: string, accounts: AccountToClose[]): Promise<boolean>;
  /** Switches a live person's account off, on hold with a new life; false when there is none that is on. */
  suspend(orgId: string, id: string): Promise<boolean>;
  /**
   * Switches a person's account on, and looks its address up where that is still to be done. False until the graph is closed for it
   * (`noteClosed`).
   */
  reinstate(orgId: string, id: string): Promise<boolean>;
  /** The people who have these addresses now, switched off or not; an address nobody has is left out. */
  findHolders(orgId: string, addresses: string[]): Promise<AddressHolder[]>;
  /** Those of the addresses that somebody gave up or was removed with and that are not noted as used yet, also ones stored with blank characters around them. */
  givenUpAmong(orgId: string, addresses: string[]): Promise<string[]>;
  /**
   * At every start and every hour: the holds that a release without holds did not write. PostgreSQL does this with a trigger. Returns the accounts it looked at.
   */
  settleOlderWrites(orgId: string): Promise<number>;
  /**
   * People who are on though the graph was not closed for their last life: an older release brought them back. In id order, after
   * `after`. None on PostgreSQL, which refuses such a row.
   */
  backWithoutClose(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<AccountToClose[]>;
  /**
   * Accounts an older release removed, switched off or brought back, as the holds have to be after that: on hold, with a life the graph
   * was not closed for and the address noted. The state is read after the write: `on` (to be closed next), `off` (closed at the return),
   * `gone` (no such person), `changing` (written by somebody else meanwhile: ask again). Repeatable. PostgreSQL: never asked.
   */
  holdChanged(orgId: string, ids: string[]): Promise<ChangedAccount[]>;
  /** After the graph was closed for them; leaves out who was removed again since they were named. Returns how many it noted. */
  noteClosedAfterReturn(
    orgId: string,
    accounts: AccountToClose[],
  ): Promise<number>;
  /**
   * An administrator's confirmation: lifts a full hold, in one write that also requires the account to be a live,
   * switched-on person with this address and this life (null: it has none), and the graph to be closed for that life. False when any of
   * that does not hold.
   */
  liftHold(
    orgId: string,
    id: string,
    address: string,
    life: string | null,
  ): Promise<boolean>;
  /**
   * Looks up the addresses of the accounts whose hold is `unchecked`: used before makes it full, else it is lifted. One
   * that is switched off was never on: it is looked up when it is switched on.
   */
  settleHolds(orgId: string, ids: string[], tx?: Tx): Promise<void>;
  /** Stamps `deletedAt = at` on removed accounts removed before it was stored; number stamped (at most `limit`). */
  stampDeletedAt(orgId: string, at: Date, limit: number): Promise<number>;
  /**
   * Removed accounts, service accounts included, whose `deletedAt` is at or before `cutoff`, oldest first (by
   * `deletedAt`, then id), after `after` when given.
   */
  listPurgeDue(
    orgId: string,
    cutoff: Date,
    limit: number,
    after?: { deletedAt: Date; id: string },
  ): Promise<UserDto[]>;
  /**
   * Writes `purge` (null clears it) while the account is still removed at `deletedAt` (null as in `holdRemoved`); false
   * when it is not. With
   * `whileRequestedAt`, only while the stored request is still the one sent at that time (null: while there is none).
   */
  setPurgeState(
    orgId: string,
    id: string,
    deletedAt: Date | null,
    purge: UserPurgeState | null,
    tx?: Tx,
    opts?: { whileRequestedAt?: number | null },
  ): Promise<boolean>;
  /** Hard delete while the account is still removed at `deletedAt` (not restored, not removed again); false otherwise. */
  hardDeleteIfStillDeleted(
    orgId: string,
    id: string,
    deletedAt: Date,
  ): Promise<boolean>;
  /** Makes these live people admins; removed accounts are skipped, and a batch naming a live service account is refused. */
  promoteToAdmin(orgId: string, ids: string[], tx?: Tx): Promise<void>;
  setRole(orgId: string, id: string, role: UserRole): Promise<void>;
  /** Serialises concurrent admin changes in this organisation (inside a transaction). */
  lockOrgAdminChanges(orgId: string, tx: Tx): Promise<void>;
  /** The same lock for several organizations in one unit of work, taken in the order given. */
  lockOrgsAdminChanges(orgIds: readonly string[], tx: Tx): Promise<void>;
  /** Fails when the unit of work that took that lock is no longer running in the store, so the lock is gone. */
  assertOrgAdminChangesLocked(orgId: string, tx: Tx): Promise<void>;
  /**
   * Inside `tx`, holds an active (live, not disabled) human admin's account until `tx` ends, so a demotion or removal of the account and the
   * caller's write (an approval decision) cannot both commit; false when the account is not one.
   */
  holdLiveAdmin(orgId: string, id: string, tx?: Tx): Promise<boolean>;
  /**
   * Inside `tx`, holds an account that is still removed at `deletedAt` (null: with no time stored, as people removed
   * before it was kept) until `tx` ends, so a restore of it, or another
   * writer of its purge state, and the caller's write cannot both commit. Returns that state as it is stored now (empty
   * when there is none); null when the account is not removed.
   */
  holdRemoved(
    orgId: string,
    id: string,
    deletedAt: Date | null,
    tx?: Tx,
  ): Promise<UserPurgeState | null>;
  /**
   * Runs `fn` while holding this organisation's admin-role lease, for stores whose
   * units of work are not transactions (a standalone MongoDB), where
   * `lockOrgAdminChanges` cannot serialise anything. Not re-entrant: a nested call
   * for the same organisation waits for itself and then fails as busy.
   */
  withAdminLease<T>(
    orgId: string,
    fn: (lease: AdminLease) => Promise<T>,
  ): Promise<T>;
  /** Hard delete, to undo a create that did not finish. */
  deleteById(id: string): Promise<void>;
  /** Hard delete of a removed account, to undo a create that did not finish; false when it was brought back meanwhile. */
  deleteRemoved(
    orgId: string,
    id: string,
    opts?: { undoCreate?: boolean },
  ): Promise<boolean>;
  listRemovedIdsByEmail(orgId: string, email: string): Promise<string[]>;
  /**
   * Gives a removed account another address, so its own is free for a new account while the removed one waits for its
   * purge. Null, and nothing written, when the account is live again or no longer holds `email` at the write.
   * `email` is remembered as used, so a new account there is on hold for custom sources until an admin confirms it.
   */
  releaseRemovedAddress(
    orgId: string,
    id: string,
    email: string,
    replacement: string,
    tx?: Tx,
  ): Promise<UserDto | null>;
  /** Switch sample accounts at this domain on or off, except the caller's own; never on past a suspension. */
  setDisabledByEmailDomain(
    orgId: string,
    domain: string,
    exceptId: string | undefined,
    disabled: boolean,
  ): Promise<number>;
  /**
   * Disables every live account of the organisation that is enabled (its deletion); the ids it disabled, sorted.
   * On MongoDB this puts no hold on them: to switch off a person who may come back, use `suspend`.
   */
  disableEnabledAccounts(orgId: string): Promise<string[]>;
  /**
   * Sets the disabled flag of these live accounts of the organisation; how many changed. Never switches on past a suspension.
   * On MongoDB switching off this way puts no hold on them: to switch a person off use `suspend`, and `reinstate` for the way back.
   */
  setAccountsDisabled(
    orgId: string,
    ids: string[],
    disabled: boolean,
  ): Promise<number>;
  /**
   * Moves the account to this address; null when it does not exist, and with `onlyLive` when it is removed at the
   * moment of the write (a removal that lands first wins).
   */
  changeEmail(
    id: string,
    email: string,
    extra?: { onlyLive?: boolean },
  ): Promise<UserDto | null>;
  /** Rewrites an address without validation of ownership (token-verified UPN fix). */
  correctEmail(id: string, email: string): Promise<void>;

  // --- service accounts (same table, `kind: 'service'`)
  /** Enable a service account unless a restore is in flight. */
  enableServiceAccount(orgId: string, id: string): Promise<boolean>;
  /** False when no live service account matched (it was deleted since it was read): nothing was written. */
  updateServiceAccount(
    orgId: string,
    id: string,
    changes: Record<string, unknown>,
  ): Promise<boolean>;
}

/** How an organization's admin lease answers while another server holds it. */
export const ADMIN_LEASE_BUSY_MESSAGE =
  'Another administrator change for this organisation is in progress. Try again in a moment.';
