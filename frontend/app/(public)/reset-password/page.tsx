'use client';

import React, { useEffect, useState, Suspense } from 'react';
import { Flex } from '@radix-ui/themes';
import { useAuthWideLayout } from '@/lib/hooks/use-breakpoint';
import AuthHero from '../components/auth-hero';
import FormPanel from '../components/form-panel';
import PasswordResetSuccess from '../components/password-reset-success';
import PasswordResetFailure from '../components/password-reset-failure';
import ChangePassword from '../forms/change-password';
import { decodeJwtUser } from '@/lib/utils/auth-helpers';
import type { JwtUser } from '@/lib/utils/auth-helpers';
import { useAuthStore } from '@/config';
import { discardAllChatDrafts } from '@/lib/storage/chat-drafts';
import { discardAllChatUnread } from '@/lib/storage/chat-unread';
import {
  PASSWORD_RESET_FAILURE_VARIANT,
  INVITE_LIFETIME_SECONDS,
  INVITE_VS_RESET_LIFETIME_CUTOFF_SECONDS,
} from './constants';
import type { PasswordResetFailureVariant } from './types';

// ─── Inner component ─────────────────────────────────────────────────────────

function ResetPasswordContent() {
  const splitLayout = useAuthWideLayout();
  const isHydrated = useAuthStore((s) => s.isHydrated);

  const [token, setToken] = useState<string | null>(null);
  const [user, setUser] = useState<JwtUser>({});
  const [ready, setReady] = useState(false);
  const [success, setSuccess] = useState(false);
  // Checked once when the token is decoded on mount; avoids calling Date.now()
  // during render. A token that expires after mount is still caught on submit
  // via onInvalidToken → tokenInvalidated.
  const [tokenExpiredOnMount, setTokenExpiredOnMount] = useState(false);
  // Set when the backend rejects the token because the user no longer exists
  // (cancelled invite or deleted account). JWTs are stateless, so expiry alone
  // can't tell us this — we learn about it on submit and lift it up here.
  const [tokenInvalidated, setTokenInvalidated] = useState(false);

  useEffect(() => {
    // Token is read exclusively from the hash fragment (#token=) so it is
    // never stored in browser history or sent to the server as a query param.
    const hash = window.location.hash;
    const hashMatch = hash.match(/[#&?]?token=([^&]+)/);
    const t = hashMatch ? decodeURIComponent(hashMatch[1]) : null;
    if (t) {
      setToken(t);
      const decoded = decodeJwtUser(t);
      setUser(decoded);
      if (decoded.exp && decoded.exp * 1000 < Date.now()) {
        setTokenExpiredOnMount(true);
      }
    }
    setReady(true);
  // window.location.hash is stable on mount; no reactive deps needed.
  }, []);

  // Don't render until the Zustand auth store has rehydrated from localStorage
  if (!isHydrated || !ready) return null;

  // A signed-in browser still gets the form: the link in the email is the
  // credential, and redirecting would silently discard it. Once the password
  // changes, the stored session is dropped so "Sign In" reaches the login page
  // instead of bouncing back into the app. The store is read when the request
  // finishes: another tab may have signed in while it was pending.
  const handleSuccess = () => {
    const { isAuthenticated, logout } = useAuthStore.getState();
    if (isAuthenticated) {
      // A deliberate end of the session, like the workspace-menu sign-out.
      discardAllChatUnread();
      discardAllChatDrafts();
      logout();
    }
    setSuccess(true);
  };

  // Decide which screen to show: no token, expired token (invite vs reset),
  // server-invalidated token (cancelled invite / deleted account), or the
  // password form. We gate expiry before the form so users don't have to
  // submit a password just to discover the link is dead.
  const tokenLifetimeSeconds = user.iat && user.exp ? user.exp - user.iat : 0;
  const isInviteToken = !user.isReset && tokenLifetimeSeconds > INVITE_VS_RESET_LIFETIME_CUTOFF_SECONDS;
  // A reset link can be configured past an hour; only an invite lasts the two days that make this a first visit.
  const joining = !user.isReset && tokenLifetimeSeconds >= INVITE_LIFETIME_SECONDS;

  let failureVariant: PasswordResetFailureVariant | null = null;
  if (!token) {
    failureVariant = PASSWORD_RESET_FAILURE_VARIANT.MISSING_TOKEN;
  } else if (tokenExpiredOnMount) {
    failureVariant = isInviteToken
      ? PASSWORD_RESET_FAILURE_VARIANT.INVITE_EXPIRED
      : PASSWORD_RESET_FAILURE_VARIANT.RESET_EXPIRED;
  } else if (tokenInvalidated) {
    failureVariant = isInviteToken
      ? PASSWORD_RESET_FAILURE_VARIANT.INVITE_EXPIRED
      : PASSWORD_RESET_FAILURE_VARIANT.RESET_EXPIRED;
  }

  return (
    <Flex
      direction={splitLayout ? 'row' : 'column'}
      style={{
        minHeight: '100dvh',
        overflow: splitLayout ? 'hidden' : undefined,
      }}
    >
      <AuthHero splitLayout={splitLayout} />

      <FormPanel splitLayout={splitLayout}>
        {success ? (
          <PasswordResetSuccess joining={joining} />
        ) : failureVariant ? (
          <PasswordResetFailure variant={failureVariant} />
        ) : (
          <ChangePassword
            token={token!}
            user={user}
            disabled={false}
            onSuccess={handleSuccess}
            onInvalidToken={() => setTokenInvalidated(true)}
            joining={joining}
          />
        )}
      </FormPanel>
    </Flex>
  );
}

// ─── Page export ──────────────────────────────────────────────────────────────

export default function ResetPasswordPage() {
  return (
    <Suspense fallback={null}>
      <ResetPasswordContent />
    </Suspense>
  );
}

