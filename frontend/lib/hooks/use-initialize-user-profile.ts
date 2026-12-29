'use client';

/**
 * useInitializeUserProfile
 *
 * Orchestrates the four-source profile resolution and pushes results
 * into the UserStore via synchronous setters.
 *
 * Sources:
 *   1. JWT decode    → userId
 *   2. GET /api/v1/users/:userId         → firstName, lastName, fullName, email, hasLoggedIn, role
 *   3. GET /api/v1/userGroups/users/:id  → legacy isAdmin fallback, asked only if role not set
 *   4. GET /api/v1/users/dp              → avatarUrl (data URL from image bytes; silent fail if none)
 *
 * isAdmin prefers user.role === 'admin' | 'member'.
 *
 * Idempotent: skips if already initialized unless `force = true`.
 * Called by <UserProfileInitializer> in the (main) layout.
 */

import { useCallback, useRef } from 'react';
import { ProfileApi } from '@/app/(main)/workspace/profile/api';
import { useAuthStore } from '@/config';
import { useUserStore } from '@/lib/store/user-store';
import { apiClient } from '@/lib/api';
import { getUserIdFromToken } from '@/lib/utils/jwt';
import { GroupType } from '@/app/(main)/workspace/groups/types';

const LOG = '[user-initializer]';

/** The role a user record names, or null where it names none (older records). */
function roleOf(user: { role?: unknown } | null | undefined): 'admin' | 'member' | null {
  const role = typeof user?.role === 'string' ? user.role.trim().toLowerCase() : null;
  return role === 'admin' || role === 'member' ? role : null;
}

export function useInitializeUserProfile() {
  const accessToken = useAuthStore((s) => s.accessToken);
  const isHydrated = useAuthStore((s) => s.isHydrated);
  const isAuthenticated = useAuthStore((s) => s.isAuthenticated);

  const { setProfile, setLoading, setError, setInitialized, clearProfile } = useUserStore();

  // Track the previous userId to detect re-login in the same tab
  const prevUserIdRef = useRef<string | null>(null);

  const initialize = useCallback(
    async (force = false) => {
      // Always read current state from the store — never use closed-over values,
      // which may be stale when multiple concurrent calls race through this guard.
      const { isLoading, isInitialized } = useUserStore.getState();

      if (!force && isLoading) {
        console.debug(LOG, 'Skipping — initialization already in-flight');
        return;
      }
      // A missing profile or unknown role is retried on the next call (e.g. a token refresh)
      // so a recovered request can still send an admin to onboarding.
      if (!force && isInitialized && typeof useUserStore.getState().profile?.isAdmin === 'boolean') {
        console.debug(LOG, 'Skipping — profile already initialized', useUserStore.getState().profile);
        return;
      }

      console.debug(LOG, 'Starting profile initialization', { force });
      setLoading(true);
      setError(null);

      try {
        const userId = getUserIdFromToken();
        console.debug(LOG, 'Decoded userId from JWT:', userId);

        if (!userId) {
          console.warn(LOG, 'No userId in token — aborting');
          setLoading(false);
          setInitialized(true);
          return;
        }

        // Capture userId at the start of this async chain to detect staleness
        const capturedUserId = userId;
        // What the profile held for the instructions when this read began: a save made while it is on its way is
        // newer than what the read returns, and its text is kept.
        const instructionsAtStart = useUserStore.getState().profile?.personalInstructions;

        // ── Parallel: profile + display picture (JWT-scoped GET /users/dp). The groups only where the profile does not
        // say the role: every page load asked for them for nothing.
        console.debug(LOG, 'Fetching user profile + avatar in parallel…');
        const userRead = apiClient.get(`/api/v1/users/${userId}`);
        const [userResult, groupsResult, avatarResult] = await Promise.allSettled([
          userRead,
          userRead.then(
            ({ data }) => (roleOf(data) === null ? apiClient.get(`/api/v1/userGroups/users/${userId}`) : { data: null }),
            () => ({ data: null }),
          ),
          ProfileApi.getAvatar(),
        ]);

        const user =
          userResult.status === 'fulfilled'
            ? userResult.value.data
            : null;

        if (userResult.status === 'rejected') {
          console.warn(LOG, 'User API failed:', userResult.reason);
        } else {
          console.debug(LOG, 'User API OK:', {
            name: user?.fullName,
            email: user?.email,
            role: user?.role,
          });
        }

        const groupsRaw =
          groupsResult.status === 'fulfilled' ? groupsResult.value.data : null;
        const groups = Array.isArray(groupsRaw)
          ? groupsRaw.filter(
              (g): g is { type: string } =>
                g != null &&
                typeof g === 'object' &&
                typeof (g as { type?: unknown }).type === 'string',
            )
          : null;

        if (groupsResult.status === 'rejected') {
          console.warn(LOG, 'Groups API failed:', groupsResult.reason);
        } else {
          console.debug(LOG, 'Groups API OK, count:', groups?.length ?? 0);
        }

        const avatarUrl =
          avatarResult.status === 'fulfilled' ? avatarResult.value : null;
        if (avatarResult.status === 'rejected') {
          console.warn(LOG, 'Avatar (GET /users/dp) failed:', avatarResult.reason);
        }

        const role = roleOf(user);
        let isAdmin: boolean | null = null;
        if (role !== null) {
          isAdmin = role === 'admin';
        } else if (groups && userResult.status === 'fulfilled') {
          // Admins are marked by role; a group stands in only for a record that loaded without one.
          // When the record did not load the role stays unknown, whatever the groups say.
          isAdmin = groups.some((g) => g.type === GroupType.ADMIN);
        }

        console.debug(LOG, 'isAdmin resolved:', isAdmin);

        // ── Staleness check ───────────────────────────────────
        // If the user logged out or re-logged in mid-flight, abort to avoid
        // clobbering a newer profile or leaking the fresh blob URL.
        if (getUserIdFromToken() !== capturedUserId) {
          console.debug(LOG, 'Stale initialization — userId changed mid-flight, aborting');
          return;
        }

        // A failed request says nothing about the person, so the details already known stay.
        const previous = useUserStore.getState().profile;
        const details = user ?? (previous?.userId === userId ? previous : null);
        const email = details?.email ?? null;
        // Keep fullName strictly reflective of the backend — no email-prefix
        // fallback, so the FullNameDialog gate in the layout can correctly detect
        // users who haven't set a name yet.
        const fullName =
          details?.fullName ??
          ([details?.firstName, details?.lastName].filter(Boolean).join(' ') || (user ? null : undefined));

        const resolvedProfile = {
          userId,
          firstName: details?.firstName ?? null,
          lastName: details?.lastName ?? null,
          fullName,
          email,
          isAdmin,
          hasLoggedIn: user?.hasLoggedIn ?? false,
          designation: user ? (user.designation ?? null) : undefined,
          language: user ? (user.language ?? null) : undefined,
          personalInstructions:
            useUserStore.getState().profile?.personalInstructions !== instructionsAtStart
              ? useUserStore.getState().profile?.personalInstructions
              : user
                ? (user.personalInstructions ?? null)
                : undefined,
        };

        setProfile({ ...resolvedProfile, avatarUrl });
        setInitialized(true);
        setLoading(false);
        if (process.env.NODE_ENV !== 'production') {
          console.debug(LOG, 'Profile initialized successfully — full resolved profile:', resolvedProfile);
          console.debug(LOG, 'UserStore state after resolution:', useUserStore.getState());
        }
      } catch (error) {
        console.error(LOG, 'Unexpected error during initialization:', error);
        setError('Failed to load user profile');
        setLoading(false);
        setInitialized(true);
      }
    },
    // Setters are stable Zustand actions — no deps that change, keeping initialize
    // stable so the UserProfileInitializer effect doesn't re-fire on store updates.
    []
  );

  return {
    isHydrated,
    isAuthenticated,
    accessToken,
    prevUserIdRef,
    initialize,
    clearProfile,
  };
}
