/**
 * Group repository: named sets of people inside one organisation. Every
 * organisation has an "everyone" group that new accounts join.
 */

import type { Tx } from '../uow';

export type GroupType = 'admin' | 'standard' | 'custom' | 'everyone';

export const GROUP_TYPES: readonly GroupType[] = [
  'admin',
  'standard',
  'everyone',
  'custom',
];

/** The groups every organisation is given; never purged, even when one is marked deleted. */
export const BUILT_IN_GROUP_TYPES: readonly GroupType[] = [
  'admin',
  'standard',
  'everyone',
];

/** The group types a purge may remove: every type but the built-in ones. */
export const PURGEABLE_GROUP_TYPES: readonly GroupType[] = GROUP_TYPES.filter(
  (t) => !BUILT_IN_GROUP_TYPES.includes(t),
);

export interface GroupDto {
  _id: string;
  slug?: string;
  name: string;
  type: GroupType;
  orgId: string;
  users: string[];
  isDeleted?: boolean;
  deletedBy?: string;
  /** Epoch ms of the delete: the purge's clock. */
  deletedAt?: number;
  createdAt?: Date;
  updatedAt?: Date;
  __v?: number;
}

export interface GroupListQuery {
  skip: number;
  limit: number;
  search?: string;
  createdAfter?: string;
  createdBefore?: string;
}

/** A group a person belongs to, as lists show it. */
export interface GroupSummaryDto {
  _id: string;
  name: string;
  type: string;
}

export interface GroupStat {
  _id: string;
  count: number;
  totalUsers: number;
  avgUsers: number;
}

export interface GroupRepository {
  list(
    orgId: string,
    q: GroupListQuery,
  ): Promise<{ rows: GroupDto[]; total: number }>;
  /** The group whether or not it was deleted. */
  get(orgId: string, id: string): Promise<GroupDto | null>;
  getLive(orgId: string, id: string): Promise<GroupDto | null>;
  /** The live groups among `ids`, in one read (a list that names the groups it holds, ADR-UI-03); others are absent. */
  listLiveByIds(
    orgId: string,
    ids: readonly string[],
  ): Promise<GroupSummaryDto[]>;
  /** A live group with this name; `exceptId` leaves one group out (a rename). */
  nameTaken(orgId: string, name: string, exceptId?: string): Promise<boolean>;
  /** Throws `UniqueConstraintError{key:'name'}` when a live group has the name. */
  create(
    orgId: string,
    input: { name: string; type: GroupType },
  ): Promise<GroupDto>;
  /** Same error as `create`; null when there is no live group. */
  rename(orgId: string, id: string, name: string): Promise<GroupDto | null>;
  softDelete(
    orgId: string,
    id: string,
    deletedBy?: string,
  ): Promise<GroupDto | null>;
  /**
   * Deleted groups of a `PURGEABLE_GROUP_TYPES` type whose last change, the delete, is at or before `cutoff`, by id after
   * `after`. Writes that still reach a deleted group (membership) leave `updatedAt`, so it is the delete time.
   */
  listPurgeDue(
    orgId: string,
    cutoff: Date,
    limit: number,
    after?: string,
  ): Promise<GroupDto[]>;
  /** Hard delete of a group listed by `listPurgeDue`, under the same conditions; false when it no longer meets them. */
  purgeDeleted(orgId: string, id: string, cutoff: Date): Promise<boolean>;

  /** Adds these people to the live groups among `groupIds`; returns how many groups changed. */
  addMembers(
    orgId: string,
    groupIds: string[],
    userIds: string[],
  ): Promise<number>;
  removeMembers(
    orgId: string,
    groupIds: string[],
    userIds: string[],
  ): Promise<number>;
  /** Adds one person to these groups, deleted or not (invites). */
  addMemberToGroups(
    orgId: string,
    groupIds: string[],
    userId: string,
  ): Promise<void>;
  /** With `liveOnly`, a removed "everyone" group is left alone (the single-sign-on and admin-created account paths). */
  addToEveryone(
    orgId: string,
    userId: string,
    opts?: { liveOnly?: boolean },
  ): Promise<void>;
  removeFromEveryone(orgId: string, userId: string): Promise<void>;
  /** Takes the user out of the groups that hold them; with `everyGroup`, every group of the organisation is written. */
  removeFromAll(
    orgId: string,
    userId: string,
    opts?: { everyGroup?: boolean },
    tx?: Tx,
  ): Promise<void>;

  groupsOfUser(orgId: string, userId: string): Promise<GroupSummaryDto[]>;
  /**
   * Inside `tx`, holds the person's membership of one of these live groups until `tx` ends, so their removal from it
   * (or its deletion) and the caller's write (an approval decision) cannot both commit; false when they are in none.
   */
  holdLiveMembership(
    orgId: string,
    groupIds: readonly string[],
    userId: string,
    tx?: Tx,
  ): Promise<boolean>;
  /** Member ids (as stored, repeats possible) of the live groups of these types. */
  memberIdsOfTypes(orgId: string, types: string[]): Promise<string[]>;
  /** Live groups containing any of these people, with their member lists. */
  summariesForUsers(
    orgId: string,
    userIds: string[],
  ): Promise<Array<GroupSummaryDto & { users: string[] }>>;
  stats(orgId: string): Promise<GroupStat[]>;
}
