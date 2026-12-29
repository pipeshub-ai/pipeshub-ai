'use client';

/**
 * User Profile Store
 *
 * Pure state container — no API calls here.
 * Data is assembled by the `useInitializeUserProfile` hook (lib/hooks/) and
 * pushed in via the synchronous setters below.
 *
 * Sources resolved by the hook:
 *   1. JWT token  → userId
 *   2. GET /api/v1/users/:userId         → firstName, lastName, fullName, email, hasLoggedIn
 *   3. GET /api/v1/users/:userId → role / isAdmin (user.role)
 *   4. GET /api/v1/users/dp              → avatarUrl (data URL; silent fail if none)
 *
 * The profile (excluding avatarUrl) is persisted to localStorage for instant
 * avatar initials on reload. The initializer still fetches fresh data on mount.
 * Call `clearProfile()` on logout.
 */

import { create } from 'zustand';
import { devtools, persist, createJSONStorage } from 'zustand/middleware';
import { immer } from 'zustand/middleware/immer';
import { onSessionEnd } from '@/lib/api/session-cache';

// ============================================================
// Types
// ============================================================

export interface UserProfile {
  userId: string;
  firstName: string | null;
  lastName: string | null;
  /** Derived: `${firstName} ${lastName}` or fullName from API. null = none set; undefined = unknown (the users/:id request failed). */
  fullName?: string | null;
  email: string | null;
  /** null = unknown (groups API failed); false = confirmed non-admin; true = confirmed admin */
  isAdmin: boolean | null;
  /** Object URL created from the logo blob, or null if not set */
  avatarUrl: string | null;
  hasLoggedIn: boolean;
  /** null = none set; undefined = unknown (the users/:id request failed). */
  designation?: string | null;
  /** The screen language saved on the account. null = none saved; undefined = unknown. */
  language?: string | null;
  /** The person's own instructions for the assistant, as the profile read gave them (never persisted). null = none; undefined = unknown. */
  personalInstructions?: string | null;
}

interface UserProfileState {
  profile: UserProfile | null;
  /** True while the three API calls are in-flight */
  isLoading: boolean;
  /** True once initialization has completed (success or error) */
  isInitialized: boolean;
  error: string | null;
}

interface UserProfileActions {
  /** Called by the hook once all API data is resolved. */
  setProfile: (profile: UserProfile) => void;
  setLoading: (loading: boolean) => void;
  setError: (error: string | null) => void;
  setInitialized: (initialized: boolean) => void;
  /** Partially update fields (e.g. after the user edits their name). */
  updateProfile: (patch: Partial<UserProfile>) => void;
  /** Replace the avatar URL (revokes the previous object URL to avoid memory leaks). */
  setAvatarUrl: (url: string | null) => void;
  /** Clear all profile data — call on logout. */
  clearProfile: () => void;
}

export type UserProfileStore = UserProfileState & UserProfileActions;

// ============================================================
// Initial state
// ============================================================

const initialState: UserProfileState = {
  profile: null,
  isLoading: false,
  isInitialized: false,
  error: null,
};

// ============================================================
// Store
// ============================================================

export const useUserStore = create<UserProfileStore>()(
  devtools(
    persist(
      immer((set, get) => ({
        ...initialState,

        // ----------------------------------------------------------
        setProfile: (profile) =>
          set((state) => {
            // Revoke previous blob URL before replacing the profile to avoid memory leaks
            const prevAvatarUrl = state.profile?.avatarUrl;
            if (
              prevAvatarUrl &&
              prevAvatarUrl !== profile.avatarUrl &&
              prevAvatarUrl.startsWith('blob:')
            ) {
              URL.revokeObjectURL(prevAvatarUrl);
            }
            state.profile = profile;
          }),

        setLoading: (loading) =>
          set((state) => {
            state.isLoading = loading;
          }),

        setError: (error) =>
          set((state) => {
            state.error = error;
          }),

        setInitialized: (initialized) =>
          set((state) => {
            state.isInitialized = initialized;
          }),

        // ----------------------------------------------------------
        updateProfile: (patch) =>
          set((state) => {
            if (!state.profile) return;
            // Route avatarUrl updates through the same revocation logic as setAvatarUrl
            if (Object.prototype.hasOwnProperty.call(patch, 'avatarUrl')) {
              const newAvatarUrl = patch.avatarUrl ?? null;
              const prev = state.profile.avatarUrl;
              if (prev && prev !== newAvatarUrl && prev.startsWith('blob:')) {
                URL.revokeObjectURL(prev);
              }
              state.profile.avatarUrl = newAvatarUrl;
              const { avatarUrl: _ignored, ...rest } = patch;
              Object.assign(state.profile, rest);
            } else {
              Object.assign(state.profile, patch);
            }
          }),

        // ----------------------------------------------------------
        setAvatarUrl: (url) =>
          set((state) => {
            if (!state.profile) return;
            const prev = state.profile.avatarUrl;
            // No-op if URL hasn't changed — avoids revoking a still-valid blob URL
            if (prev === url) return;
            // Revoke previous blob URL to avoid memory leaks
            if (prev?.startsWith('blob:')) URL.revokeObjectURL(prev);
            state.profile.avatarUrl = url;
          }),

        // ----------------------------------------------------------
        clearProfile: () => {
          // Revoke blob URL before clearing
          const prev = get().profile?.avatarUrl;
          if (prev?.startsWith('blob:')) URL.revokeObjectURL(prev);
          set(() => ({ ...initialState }));
        },
      })),
      {
        name: 'user-profile-storage',
        storage: createJSONStorage(() => localStorage),
        partialize: (state) => ({
          // Persist only the profile for instant avatar/initials on reload.
          // Exclude avatarUrl (blob URLs don't survive reloads) and transient flags.
          profile: state.profile
            ? {
                userId: state.profile.userId,
                firstName: state.profile.firstName,
                lastName: state.profile.lastName,
                fullName: state.profile.fullName,
                email: state.profile.email,
                isAdmin: state.profile.isAdmin,
                avatarUrl: null,
                hasLoggedIn: state.profile.hasLoggedIn,
                designation: state.profile.designation,
              }
            : null,
        }),
      }
    ),
    { name: 'UserStore' }
  )
);

// The profile initializer is unmounted by the time auth turns false, so it cannot clear this;
// without it the next person on the desktop app would inherit this name and admin role.
onSessionEnd(() => useUserStore.getState().clearProfile());

// ============================================================
// Selectors (stable references — use in components)
// ============================================================

export const selectProfile = (s: UserProfileStore) => s.profile;
export const selectIsAdmin = (s: UserProfileStore) => s.profile?.isAdmin ?? null;
/** isAdmin once this session's profile refresh has finished; null before then and during a retry, because the persisted value may be out of date. */
export const selectRefreshedIsAdmin = (s: UserProfileStore) =>
  s.isInitialized && !s.isLoading && !s.error ? (s.profile?.isAdmin ?? null) : null;
/** A finished refresh that left the admin role unknown (a failed request); it is retried, and the role reads as unknown until then. */
export const selectAdminRoleNeedsRetry = (s: UserProfileStore) =>
  s.isInitialized && !s.isLoading && Boolean(s.profile) && selectRefreshedIsAdmin(s) === null;
export const selectAvatarUrl = (s: UserProfileStore) => s.profile?.avatarUrl ?? null;
export const selectFullName = (s: UserProfileStore) => s.profile?.fullName ?? null;
/** The server answered and has no name for this person; a request that failed does not count. */
export const selectNeedsFullName = (s: UserProfileStore) =>
  s.isInitialized && Boolean(s.profile) && s.profile?.fullName !== undefined && !s.profile?.fullName?.trim();
export const selectUserEmail = (s: UserProfileStore) => s.profile?.email ?? null;
export const selectIsProfileLoading = (s: UserProfileStore) => s.isLoading;
export const selectIsProfileInitialized = (s: UserProfileStore) => s.isInitialized;
