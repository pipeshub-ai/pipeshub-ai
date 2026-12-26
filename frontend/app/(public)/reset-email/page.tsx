'use client';

import React, { useEffect, useRef, useState, Suspense } from 'react';
import { useRouter } from 'next/navigation';
import { Flex, Text } from '@radix-ui/themes';
import { useAuthStore } from '@/config';
import { useAuthWideLayout } from '@/lib/hooks/use-breakpoint';
import { apiErrorStatus } from '@/lib/api/caught-api-error';
import AuthHero from '../components/auth-hero';
import FormPanel from '../components/form-panel';
import { AuthApi } from '../api';

/** The login page has its own text for each code: words in an address could be anyone's. */
function failedLogin(code?: 'missing_token' | 'link_expired' | 'email_in_use'): string {
  return `/login?email_verify=error${code ? `&email_verify_code=${code}` : ''}`;
}

function failureCode(err: unknown) {
  switch (apiErrorStatus(err)) {
    case 401:
      return 'link_expired';
    case 400:
    case 409:
      return 'email_in_use';
    default:
      return undefined;
  }
}

function ResetEmailContent() {
  const router = useRouter();
  const splitLayout = useAuthWideLayout();
  const isHydrated = useAuthStore((s) => s.isHydrated);
  const verifyStartedRef = useRef(false);
  const [token, setToken] = useState<string | null>(null);
  const [urlReady, setUrlReady] = useState(false);

  useEffect(() => {
    // Token is read exclusively from the hash fragment (#token=) so it is
    // never stored in browser history or sent to the server as a query param.
    const hash = window.location.hash;
    const hashMatch = hash.match(/[#&?]?token=([^&]+)/);
    const t = hashMatch ? decodeURIComponent(hashMatch[1]) : null;
    setToken(t);
    setUrlReady(true);
    // window.location.hash is stable on mount; no reactive deps needed.
  }, []);

  useEffect(() => {
    if (!isHydrated || !urlReady) return;
    if (verifyStartedRef.current) return;
    verifyStartedRef.current = true;

    if (!token) {
      router.replace(failedLogin('missing_token'));
      return;
    }

    AuthApi.validateEmailChange(token)
      .then(() => {
        useAuthStore.getState().logout();
        router.replace('/login?email_verify=success');
      })
      .catch((err: unknown) => {
        router.replace(failedLogin(failureCode(err)));
      });
  }, [isHydrated, urlReady, token, router]);

  if (!isHydrated || !urlReady) return null;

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
        <Flex align="center" justify="center" style={{ flex: 1 }}>
          <Text size="4" weight="medium" color="gray" highContrast>
            Completing email verification…
          </Text>
        </Flex>
      </FormPanel>
    </Flex>
  );
}

export default function ResetEmailPage() {
  return (
    <Suspense fallback={null}>
      <ResetEmailContent />
    </Suspense>
  );
}
