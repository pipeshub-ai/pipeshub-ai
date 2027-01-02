'use client';

/**
 * UserProfileInitializer
 *
 * Mounts invisibly inside the (main) layout. Delegates all logic to
 * `useInitializeUserProfile`. Watches auth state and:
 *   • Triggers initialization when the user is authenticated.
 *   • Re-initializes (force) when the decoded userId changes (true re-login, not token refresh).
 *   • Clears the profile when the user is no longer authenticated.
 *   • Retries while a failed request left the admin role unknown.
 *
 * Renders nothing — purely a side-effect component.
 */

import { useEffect } from 'react';
import { useInitializeUserProfile } from '@/config';
import { selectAdminRoleNeedsRetry, useUserStore } from '@/lib/store/user-store';
import { followAccountLanguage } from '@/lib/hooks/account-language';
import { getUserIdFromToken } from '@/lib/utils/jwt';

const LOG = '[user-initializer]';
export const ADMIN_ROLE_RETRY_MS = 30_000;

export function UserProfileInitializer() {
  const {
    isHydrated,
    isAuthenticated,
    accessToken,
    prevUserIdRef,
    initialize,
    clearProfile,
  } = useInitializeUserProfile();

  useEffect(() => {
    // Wait for the auth store to rehydrate from localStorage
    if (!isHydrated) {
      console.debug(LOG, 'Waiting for auth store to hydrate…');
      return;
    }

    if (isAuthenticated && accessToken) {
      // Decode userId from the current token — only force re-init when the
      // authenticated user actually changes (true re-login), not on every
      // silent token refresh which only changes the token string.
      const currentUserId = getUserIdFromToken();
      const userIdChanged =
        prevUserIdRef.current !== null && prevUserIdRef.current !== currentUserId;

      if (userIdChanged) {
        console.debug(LOG, 'User changed — forcing re-initialization');
      } else {
        console.debug(LOG, 'Authenticated — initializing profile');
      }

      initialize(userIdChanged);
      prevUserIdRef.current = currentUserId;
    } else {
      if (prevUserIdRef.current !== null) {
        console.debug(LOG, 'User unauthenticated — clearing profile');
      }
      clearProfile();
      prevUserIdRef.current = null;
    }
  }, [isHydrated, isAuthenticated, accessToken, initialize, clearProfile, prevUserIdRef]);

  const adminRoleNeedsRetry = useUserStore(selectAdminRoleNeedsRetry);
  useEffect(() => {
    if (!isAuthenticated || !adminRoleNeedsRetry) return;
    // Forced: a failed refresh can leave a stored role that the skip check would accept.
    const timer = setTimeout(() => initialize(true), ADMIN_ROLE_RETRY_MS);
    return () => clearTimeout(timer);
  }, [isAuthenticated, adminRoleNeedsRetry, initialize]);

  // Once the account's language is known: show it here, and save each language the person picks to the account.
  const profileUserId = useUserStore((s) => s.profile?.userId);
  const accountLanguage = useUserStore((s) => s.profile?.language);
  useEffect(() => {
    if (!isAuthenticated || !profileUserId || accountLanguage === undefined) return;
    return followAccountLanguage(profileUserId, accountLanguage);
  }, [isAuthenticated, profileUserId, accountLanguage]);

  return null;
}
