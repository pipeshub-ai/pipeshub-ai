'use client';

import { useEffect, useRef } from 'react';
import { useRouter } from 'next/navigation';
import { SessionCheckScreen } from './session-check-screen';
import { Flex } from '@radix-ui/themes';
import { useAuthStore } from '@/config';
import { LoaderMark } from './loader-mark';
import { getOrgExists } from '@/lib/api/org-exists-public';
import { forgetReturnTo, rememberReturnTo } from '@/lib/auth/post-sign-in-return';

export function LoadingScreen() {
  // Said here, so every page that waits for the session behind this screen says it.
  const sessionCheck = useAuthStore((s) => s.sessionCheck);
  if (sessionCheck === 'slow' || sessionCheck === 'stopped') {
    return <SessionCheckScreen checking={sessionCheck === 'slow'} />;
  }

  return (
    <Flex
      align="center"
      justify="center"
      className="viewport-height"
      style={{ width: '100%', backgroundColor: 'var(--surface-raised)' }}
    >
      <LoaderMark size={64} />
    </Flex>
  );
}

/**
 * Blocks rendering of protected routes until auth state is resolved.
 *
 * - While the session is being restored: shows a loading screen.
 * - Once hydrated and not authenticated: redirects to /login (loading screen prevents any flash), and the sign-in
 *   comes back to the address that was opened. Not after a sign-out here: the next sign-in then starts afresh.
 * - Once hydrated and authenticated: renders children.
 */
export function AuthGuard({ children }: { children: React.ReactNode }) {
  const router = useRouter();
  const isAuthenticated = useAuthStore((s) => s.isAuthenticated);
  const isHydrated = useAuthStore((s) => s.isHydrated);
  const signedInHere = useRef(false);

  useEffect(() => {
    if (!isHydrated) return;
    if (isAuthenticated) {
      signedInHere.current = true;
      forgetReturnTo();
    } else {
      let cancelled = false;
      const { pathname, search, hash } = window.location;
      const toLogin = () => {
        if (!signedInHere.current) rememberReturnTo(pathname + search + hash);
        router.replace('/login');
      };
      void getOrgExists()
        .then((response) => {
          if (cancelled) return;
          if (response.exists === false) router.replace('/sign-up');
          else toLogin();
        })
        .catch(() => {
          if (cancelled) return;
          toLogin();
        });
      return () => {
        cancelled = true;
      };
    }
  }, [isHydrated, isAuthenticated, router]);

  if (!isHydrated || !isAuthenticated) {
    return <LoadingScreen />;
  }

  return <>{children}</>;
}
