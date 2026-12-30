import { apiClient } from '@/lib/api';
import { getUserFacingErrorMessage, isRequestCancelledError } from '@/lib/api/api-error';
import { isUntoldFailure } from '@/lib/api/error-description';
import { searchByName } from '@/lib/api/refused-search';
import { missingSetupOf } from '@/lib/api/setup-required';
import { revalidateSwrNamespace, SWR_NS } from '@/lib/api/swr-cache';
import { toLookupUserIds } from '@/lib/utils/user-ids';
import { USER_ROLES } from '../constants';
import type {
  User,
  UserByIdsDoc,
  UsersListResponse,
  WithGroupsUser,
} from './types';

/** One item of a bulk action that the server refused, and its reason. */
export interface BulkFailure {
  id: string;
  /** The server's reason when it was written for a reader, else empty. */
  message: string;
}

export interface BulkResult {
  succeeded: number;
  failed: BulkFailure[];
}

/**
 * Runs `run` for every id in parallel and keeps each refusal's reason. A
 * cancelled request or a sign-out is left out of `failed`: nobody is told
 * about those (sign-in takes over).
 */
async function settleEach(ids: string[], run: (id: string) => Promise<unknown>): Promise<BulkResult> {
  const results = await Promise.allSettled(ids.map(run));
  const failed: BulkFailure[] = [];
  results.forEach((r, i) => {
    if (r.status === 'fulfilled' || isUntoldFailure(r.reason)) return;
    failed.push({ id: ids[i], message: getUserFacingErrorMessage(r.reason, '') });
  });
  return { succeeded: results.filter((r) => r.status === 'fulfilled').length, failed };
}

function mongoIdToString(id: UserByIdsDoc['_id']): string {
  return typeof id === 'string' ? id : id.toString();
}

/** Maps POST /by-ids payload into the shared {@link User} shape used across the app. */
function userFromByIdsDoc(doc: UserByIdsDoc): User {
  const userId = mongoIdToString(doc._id);
  return {
    id: userId,
    userId,
    name: doc.fullName,
    email: doc.email,
    hasLoggedIn: doc.hasLoggedIn ?? false,
    // Not merged with block list here; treat as active org member for display lookups.
    isActive: true,
    profilePicture: doc.profilePicture,
  };
}

/**
 * Get all groups for a specific user by their MongoDB _id.
 * Calls the fetch/with-groups endpoint (same source used when building the Users table).
 * Returns the raw groups array — callers decide which group types to display or use for
 * role derivation.
 *
 * TODO: Replace with a dedicated GET /api/v1/users/{userId}/groups endpoint once available.
 * Current implementation downloads all users to find one — O(n) on network payload.
 */
export async function getUserGroupsForProfile(
  mongoId: string
): Promise<Array<{ name: string; type: string }>> {
  const users = await UsersApi.fetchUsersWithGroups();
  const user = users.find((u) => u._id === mongoId);
  return user?.groups ?? [];
}

const BASE_URL = '/api/v1/users';

export interface InviteUsersResult {
  queued: boolean;
  /** Counts are absent when the server predates them. */
  invited?: number;
  reinvited?: number;
  restored?: number;
  alreadyActive?: number;
  /** Addresses not invited, and why, in the server's words. */
  refused?: string[];
  refusedReason?: string;
  /** Addresses of removed users who could not be brought back this time. */
  notRestored?: string[];
}

/**
 * What an address already is in the workspace: has signed in, has a pending invite, was removed (an invite brings the
 * account back), or was removed and is being permanently deleted (an invite is refused).
 */
export type InviteAddressStatus = 'member' | 'invited' | 'removed' | 'erasing';

const INVITE_ADDRESS_STATUSES: readonly unknown[] = ['member', 'invited', 'removed', 'erasing'] satisfies InviteAddressStatus[];

const INVITE_CHECK_BATCH = 500;

export const UsersApi = {
  /**
   * List users with pagination and server-side filters.
   * GET /api/v1/users?page=&limit=&search=&hasLoggedIn=&groupIds=&joinedFrom=&joinedTo=&lastActiveFrom=&lastActiveTo=
   * Queries MongoDB directly with filters applied at the database level.
   */
  async listUsers(params?: {
    page?: number;
    limit?: number;
    search?: string;
    hasLoggedIn?: string;
    isBlocked?: string;
    isDisabled?: string;
    groupIds?: string;
    /** Epoch-ms bounds on the join date: `From` inclusive, `To` exclusive. */
    joinedFrom?: string;
    joinedTo?: string;
    /** Epoch-ms bounds on last activity: `From` inclusive, `To` exclusive. */
    lastActiveFrom?: string;
    lastActiveTo?: string;
    /** `'true'` also returns service accounts, which are left out by default. */
    includeServiceAccounts?: string;
  }, options?: { suppressErrorToast?: boolean }): Promise<{ users: User[]; totalCount: number }> {
    return searchByName(params?.search, { users: [], totalCount: 0 }, async (quiet) => {
      const { data } = await apiClient.get<UsersListResponse>(
        BASE_URL,
        { params, ...quiet, ...options }
      );
      return {
        users: data.users ?? [],
        totalCount: data.pagination?.totalCount ?? data.users?.length ?? 0,
      };
    });
  },

  /**
   * Fetch users with their group memberships and hasLoggedIn status.
   * GET /api/v1/users/fetch/with-groups
   */
  async fetchUsersWithGroups(): Promise<WithGroupsUser[]> {
    const { data } = await apiClient.get(`${BASE_URL}/fetch/with-groups`);
    return Array.isArray(data) ? data : (data as { users: WithGroupsUser[] }).users ?? [];
  },

  /**
   * Update a user (admin or self). Pass `{ role: 'admin' | 'member' }` to change org role.
   * PUT /api/v1/users/:userId
   */
  async updateUser(
    userId: string,
    payload: { role?: string; fullName?: string; [key: string]: unknown },
    config?: { suppressErrorToast?: boolean },
  ): Promise<void> {
    await apiClient.put(`${BASE_URL}/${userId}`, payload, config);
    revalidateSwrNamespace(SWR_NS.userDirectory);
  },

  /**
   * Unblock a user. PUT /api/v1/users/:userId/unblock (admin)
   */
  async unblockUser(userId: string): Promise<void> {
    await apiClient.put(`${BASE_URL}/${userId}/unblock`);
    revalidateSwrNamespace(SWR_NS.userDirectory);
  },

  /**
   * Deactivate a member: their running work stops, schedules pause, tokens are revoked.
   * PUT /api/v1/users/:userId/deactivate (admin)
   */
  async deactivateUser(userId: string): Promise<{ cancelledRuns: number; pausedSchedules: number }> {
    const { data } = await apiClient.put<{ cancelledRuns: number; pausedSchedules: number }>(
      `${BASE_URL}/${userId}/deactivate`,
    );
    return data;
  },

  /**
   * Reactivate a deactivated member; nothing they had restarts.
   * PUT /api/v1/users/:userId/reactivate (admin)
   */
  async reactivateUser(userId: string): Promise<void> {
    await apiClient.put(`${BASE_URL}/${userId}/reactivate`);
  },

  /**
   * Fetch users with all enrichment (groups, blocked status, profile pictures).
   * Single call to GET /api/v1/users — backend returns everything.
   */
  async fetchMergedUsers(params?: {
    page?: number;
    limit?: number;
    search?: string;
    hasLoggedIn?: string;
    isBlocked?: string;
    isDisabled?: string;
    groupIds?: string;
    /** Epoch-ms bounds on the join date: `From` inclusive, `To` exclusive. */
    joinedFrom?: string;
    joinedTo?: string;
    /** Epoch-ms bounds on last activity: `From` inclusive, `To` exclusive. */
    lastActiveFrom?: string;
    lastActiveTo?: string;
    /** `'true'` also returns service accounts, which are left out by default. */
    includeServiceAccounts?: string;
  }): Promise<{ users: User[]; totalCount: number }> {
    return UsersApi.listUsers(params);
  },

  /**
   * Get a single user by ID.
   * GET /api/v1/users/:id
   */
  async getUser(id: string, options?: { suppressErrorToast?: boolean }): Promise<User> {
    const { data } = await apiClient.get<User>(`${BASE_URL}/${id}`, options);
    return data;
  },

  /**
   * One person's row as the list shows it, wherever they fall in it (a "View profile" link can name anyone): found by
   * their email, as a search would. Null when they are not listed here or a lookup fails.
   */
  async findListedUser(id: string): Promise<User | null> {
    try {
      const { email } = await UsersApi.getUser(id, { suppressErrorToast: true });
      if (!email) return null;
      const { users } = await UsersApi.listUsers({ search: email, limit: 25 }, { suppressErrorToast: true });
      return users.find((u) => u.userId === id) ?? null;
    } catch {
      return null;
    }
  },

  /**
   * Batch lookup users by their MongoDB IDs.
   * POST /api/v1/users/by-ids
   * Use this to enrich known user IDs with name/email without scanning
   * the whole user list.
   */
  async getUsersByIds(
    ids: ReadonlyArray<string | null | undefined>,
    options?: { suppressErrorToast?: boolean },
  ): Promise<User[]> {
    const userIds = toLookupUserIds(ids);
    if (userIds.length === 0) return [];
    const { data } = await apiClient.post<
      UserByIdsDoc[] | { users: UserByIdsDoc[] }
    >(`${BASE_URL}/by-ids`, { userIds }, options);
    const raw = Array.isArray(data) ? data : data.users ?? [];
    return raw.map(userFromByIdsDoc);
  },

  /**
   * Invite users by email, optionally adding them to groups.
   * POST /api/v1/users/bulk/invite
   */
  /**
   * Answers 409 when every address already belongs to an active account, so
   * nothing was sent.
   */
  async inviteUsers(
    emails: string[],
    groupIds?: string[],
    role?: string,
  ): Promise<InviteUsersResult> {
    const payload: { emails: string[]; groupIds?: string[]; role?: string } = { emails };
    if (groupIds && groupIds.length > 0) {
      payload.groupIds = groupIds;
    }
    if (role) {
      payload.role =
        role === USER_ROLES.ADMIN || role === 'admin' ? 'admin' : 'member';
    }
    const { data } = await apiClient.post<Partial<InviteUsersResult>>(
      `${BASE_URL}/bulk/invite`,
      payload,
      { suppressErrorToast: true },
    );
    const count = (n: unknown) => (typeof n === 'number' ? n : undefined);
    return {
      queued: data?.queued === true,
      invited: count(data?.invited),
      reinvited: count(data?.reinvited),
      restored: count(data?.restored),
      alreadyActive: count(data?.alreadyActive),
      refused: Array.isArray(data?.refused) ? data.refused : undefined,
      refusedReason: typeof data?.refusedReason === 'string' ? data.refusedReason : undefined,
      notRestored: Array.isArray(data?.notRestored) ? data.notRestored : undefined,
    };
  },

  /**
   * Which of these addresses already have an account in the workspace, removed
   * ones included, so the invite form can warn before anything is sent.
   * Addresses that would get a new account are left out. Sends nothing.
   * POST /api/v1/users/bulk/invite/check
   */
  async checkInviteStatus(emails: string[]): Promise<Record<string, InviteAddressStatus>> {
    const found: Record<string, InviteAddressStatus> = {};
    // The server takes at most 1000 per request.
    for (let i = 0; i < emails.length; i += INVITE_CHECK_BATCH) {
      const { data } = await apiClient.post<{
        existing?: Array<{ email?: unknown; status?: unknown }>;
      }>(
        `${BASE_URL}/bulk/invite/check`,
        { emails: emails.slice(i, i + INVITE_CHECK_BATCH) },
        // A warning is a courtesy: when the check fails the form simply shows none.
        { suppressErrorToast: true },
      );
      for (const item of data?.existing ?? []) {
        if (typeof item.email !== 'string') continue;
        if (INVITE_ADDRESS_STATUSES.includes(item.status)) {
          found[item.email.toLowerCase()] = item.status as InviteAddressStatus;
        }
      }
    }
    return found;
  },

  /**
   * Invite users from an uploaded CSV/Excel file. The server parses the file,
   * responds immediately, and notifies the uploader when the batch finishes.
   * POST /api/v1/users/bulk/invite/upload
   */
  async inviteUsersFromFile(file: File, groupIds?: string[]): Promise<void> {
    const formData = new FormData();
    formData.append('file', file);
    if (groupIds && groupIds.length > 0) {
      formData.append('groupIds', JSON.stringify(groupIds));
    }
    await apiClient.post(`${BASE_URL}/bulk/invite/upload`, formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    });
  },

  /**
   * Delete (remove) a user from the workspace.
   * DELETE /api/v1/users/:userId
   */
  async deleteUser(userId: string, opts: { deleteData?: boolean } = {}): Promise<void> {
    await apiClient.delete(`${BASE_URL}/${userId}`, opts.deleteData ? { params: { deleteData: 'true' } } : undefined);
    revalidateSwrNamespace(SWR_NS.userDirectory);
  },

  /**
   * How many OAuth apps this person created. Deleting them moves those apps
   * to the admin who deletes them.
   * GET /api/v1/oauth-clients?createdBy=:userId&limit=1
   */
  async countOAuthAppsCreatedBy(userId: string): Promise<number> {
    const { data } = await apiClient.get<{ pagination?: { total?: number } }>(
      '/api/v1/oauth-clients',
      { params: { createdBy: userId, limit: 1 }, suppressErrorToast: true }
    );
    return data.pagination?.total ?? 0;
  },

  /**
   * Asks, before the invite panel opens, whether an invitation can go out beyond email: it needs an embedding
   * model, which a member cannot add later. When one is missing the setup card has already opened (the API
   * client does it for any refusal) and this answers false; any other failure answers true, and the invite
   * routes still refuse what they must.
   * GET /api/v1/users/invite-readiness
   */
  async isInviteReady(): Promise<boolean> {
    try {
      await apiClient.get(`${BASE_URL}/invite-readiness`, { suppressErrorToast: true });
      return true;
    } catch (error) {
      // Cancelled because the account changed: the answer belongs to the session that ended.
      if (isRequestCancelledError(error)) return false;
      return missingSetupOf(error) === null;
    }
  },

  /**
   * Resend an invite to a pending user.
   * POST /api/v1/users/:userId/resend-invite
   */
  async resendInvite(userId: string): Promise<void> {
    await apiClient.post(`${BASE_URL}/${userId}/resend-invite`);
  },

  // ── Bulk operations ───────────────────────────────────────────
  // Each item is its own quiet call: the page shows one toast for the whole
  // batch, naming who failed and why, instead of one toast per failure (only
  // one shows at a time, so each would replace the last).

  /** Remove several users from the workspace; one refusal does not stop the others. */
  async bulkRemoveUsers(userIds: string[]): Promise<BulkResult> {
    const result = await settleEach(userIds, (id) =>
      apiClient.delete(`${BASE_URL}/${id}`, { suppressErrorToast: true })
    );
    if (result.succeeded > 0) revalidateSwrNamespace(SWR_NS.userDirectory);
    return result;
  },

  /** Resend invites to several pending users. */
  async bulkResendInvites(userIds: string[]): Promise<BulkResult> {
    return settleEach(userIds, (id) =>
      apiClient.post(`${BASE_URL}/${id}/resend-invite`, undefined, { suppressErrorToast: true })
    );
  },

  /**
   * Cancel invites for several pending users.
   * Cancelling an invite is effectively deleting the pending user.
   */
  async bulkCancelInvites(userIds: string[]): Promise<BulkResult> {
    return settleEach(userIds, (id) =>
      apiClient.delete(`${BASE_URL}/${id}`, { suppressErrorToast: true })
    );
  },
};
