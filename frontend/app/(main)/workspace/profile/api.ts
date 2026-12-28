import { apiClient } from '@/lib/api';
import { revalidateSwrNamespace, SWR_NS } from '@/lib/api/swr-cache';
import { useUserStore } from '@/lib/store/user-store';

// JWT token helpers are in lib/utils — re-exported for convenience
export { getUserIdFromToken, getUserEmailFromToken, getAccountTypeFromToken } from '@/lib/utils/jwt';

const USERS_URL = '/api/v1/users';
const AUTH_URL = '/api/v1/userAccount';

// ========================================
// Types
// ========================================

export interface UserData {
  _id: string;
  orgId: string;
  fullName: string;
  firstName?: string;
  lastName?: string;
  designation?: string;
  /** The screen language the person saved on their account; absent until they choose one. */
  language?: string;
  personalInstructions?: string;
  email?: string;
  hasLoggedIn: boolean;
  isDeleted: boolean;
  createdAt: string;
  updatedAt: string;
  slug?: string;
  role?: string;
}

export interface UpdateUserPayload {
  fullName?: string;
  firstName?: string;
  lastName?: string;
  designation?: string;
  email?: string;
  role?: string;
}

export interface ChangePasswordPayload {
  currentPassword: string;
  newPassword: string;
}

// ========================================
// API
// ========================================

export const ProfileApi = {
  /** GET /api/v1/users/{userId} */
  async getUser(userId: string): Promise<UserData> {
    const { data } = await apiClient.get<UserData>(`${USERS_URL}/${userId}`);
    return data;
  },

  /** GET /api/v1/users/{userId}/email */
  async getUserEmail(userId: string): Promise<string | null> {
    try {
      const { data } = await apiClient.get<{ email: string }>(
        `${USERS_URL}/${userId}/email`
      );
      return data.email ?? null;
    } catch {
      return null;
    }
  },

  /** PUT /api/v1/users/{userId}; a change to the signed-in user also updates the cached profile. */
  async updateUser(
    userId: string,
    payload: UpdateUserPayload,
    config?: { suppressErrorToast?: boolean },
  ): Promise<void> {
    await apiClient.put(`${USERS_URL}/${userId}`, payload, config);
    revalidateSwrNamespace(SWR_NS.userDirectory);
    const store = useUserStore.getState();
    if (store.profile?.userId !== userId) return;
    store.updateProfile({
      ...(payload.fullName !== undefined ? { fullName: payload.fullName } : {}),
      ...(payload.designation !== undefined ? { designation: payload.designation } : {}),
      ...(payload.role !== undefined ? { isAdmin: payload.role === 'admin' } : {}),
    });
  },

  /** PATCH /api/v1/users/{userId}/language: the signed-in person's own screen language, saved quietly. */
  async updateLanguage(userId: string, language: string): Promise<void> {
    await apiClient.patch(`${USERS_URL}/${userId}/language`, { language }, { suppressErrorToast: true });
  },

  /** PATCH /api/v1/users/{userId}/personal-instructions: the caller's own; an empty text removes them. Answers the saved text. */
  async updatePersonalInstructions(userId: string, personalInstructions: string): Promise<string> {
    const { data } = await apiClient.patch<{ personalInstructions: string }>(
      `${USERS_URL}/${userId}/personal-instructions`,
      { personalInstructions },
      { suppressErrorToast: true },
    );
    return data.personalInstructions ?? '';
  },

  /** GET /api/v1/users/dp — download current user's avatar (resolved from JWT) */
  async getAvatar(): Promise<string | null> {
    try {
      const response = await apiClient.get<ArrayBuffer>(`${USERS_URL}/dp`, {
        responseType: 'arraybuffer',
        headers: { Accept: 'image/*, */*' },
      });
      const contentType = (response.headers as Record<string, string>)['content-type'];
      if (!contentType || contentType.includes('application/json') || contentType.includes('text/html')) return null;
      const blob = new Blob([response.data as ArrayBuffer], { type: contentType });
      return await new Promise<string | null>((resolve, reject) => {
        const reader = new FileReader();
        reader.onloadend = () => resolve(reader.result as string);
        reader.onerror = reject;
        reader.readAsDataURL(blob);
      });
    } catch {
      return null;
    }
  },

  /** PUT /api/v1/users/dp — upload avatar (multipart/form-data, field: 'file'). User resolved from JWT. */
  async uploadAvatar(file: File): Promise<string | null> {
    const formData = new FormData();
    formData.append('file', file);
    await apiClient.put(`${USERS_URL}/dp`, formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    });
    revalidateSwrNamespace(SWR_NS.userDirectory);
    // Fetch back the processed image from server (EXIF stripped, compressed)
    return this.getAvatar();
  },

  /** DELETE /api/v1/users/dp — user resolved from JWT */
  async deleteAvatar(): Promise<void> {
    await apiClient.delete(`${USERS_URL}/dp`);
    revalidateSwrNamespace(SWR_NS.userDirectory);
  },

  // ─────────────────────────────────────────────────────────────────────────
  // Change Password — used by the profile change-password UI flow
  // ─────────────────────────────────────────────────────────────────────────

  /** GET /api/v1/userAccount/password/status */
  async getPasswordStatus(): Promise<{ hasPassword: boolean }> {
    const { data } = await apiClient.get<{ hasPassword: boolean }>(`${AUTH_URL}/password/status`);
    return data;
  },

  /** POST /api/v1/userAccount/password/setup/email — mails the link for a first password */
  async sendPasswordSetupEmail(): Promise<void> {
    await apiClient.post(`${AUTH_URL}/password/setup/email`);
  },

  /**
   * POST /api/v1/userAccount/password/reset. Quiet: the dialog shows the
   * server's reason itself ("Current password is incorrect").
   */
  async changePassword(payload: ChangePasswordPayload): Promise<void> {
    await apiClient.post(`${AUTH_URL}/password/reset`, payload, { suppressErrorToast: true });
  },


  // ─────────────────────────────────────────────────────────────────────────
  // Change Email verification flow
  // ─────────────────────────────────────────────────────────────────────────

  /**
   * STUB: Checks whether `newEmail` is tied to an existing account.
   * Replace with a real API call (e.g. GET /api/v1/users/check-email?email=…)
   * when the backend endpoint is available.
   */
  async checkEmailExists(_newEmail: string): Promise<{ exists: boolean }> {
    // Stub always returns { exists: true } so the "found" state is reachable.
    return { exists: true };
  },

  /**
   * PUT /api/v1/users/{userId} with `{ email }` — backend sends the verification
   * link to the new address (see users.controller `updateUser` → `emailChange`).
   * Quiet: the dialog shows a refusal itself and stays open. Resolves with
   * whether the mail went out; the server answers 200 even when it did not.
   */
  async sendEmailVerificationLink(
    userId: string,
    newEmail: string
  ): Promise<{ mailFailed: boolean }> {
    const { data } = await apiClient.put<
      UserData & { meta?: { emailChangeMailStatus?: 'notNeeded' | 'sent' | 'failed' } }
    >(`${USERS_URL}/${userId}`, { email: newEmail }, { suppressErrorToast: true });
    return { mailFailed: data.meta?.emailChangeMailStatus === 'failed' };
  },
};
