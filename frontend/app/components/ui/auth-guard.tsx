'use client';

import { useEffect } from 'react';
import { useRouter } from 'next/navigation';
import { SessionCheckScreen } from './session-check-screen';
import { Flex } from '@radix-ui/themes';
import { useAuthStore } from '@/config';
import { LottieLoader } from './lottie-loader';
import { getOrgExists } from '@/lib/api/org-exists-public';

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
      style={{ width: '100%', backgroundColor: 'var(--olive-1)' }}
    >
      <LottieLoader variant="loader" size={64} />
    </Flex>
  );
}

/**
 * Blocks rendering of protected routes until auth state is resolved.
 *
 * - While the session is being restored: shows a loading screen.
 * - Once hydrated and not authenticated: redirects to /login (loading screen prevents any flash).
 * - Once hydrated and authenticated: renders children.
 */
export function AuthGuard({ children }: { children: React.ReactNode }) {
  const router = useRouter();
  const isAuthenticated = useAuthStore((s) => s.isAuthenticated);
  const isHydrated = useAuthStore((s) => s.isHydrated);
  
  useEffect(() => {
    if (!isHydrated) return;
    if (!isAuthenticated) {
      let cancelled = false;
      void getOrgExists()
        .then((response) => {
          if (cancelled) return;
          router.replace(response.exists === false ? '/sign-up' : '/login');
        })
        .catch(() => {
          if (cancelled) return;
          router.replace('/login');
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
