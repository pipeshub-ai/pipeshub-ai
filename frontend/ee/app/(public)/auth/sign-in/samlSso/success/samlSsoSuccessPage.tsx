// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

'use client';

import { useEffect, useState } from 'react';
import { useRouter } from 'next/navigation';
import { useAuthStore } from '@/config';
import { fetchAndSetCurrentUser } from '@/lib/auth/hydrate-user';
import { SAML_WEB_VERIFIER_KEY } from '../../../../../../lib/auth/saml-web-signin';
import { LoadingScreen } from '@/app/components/ui/auth-guard';
import { buildDesktopDeepLink, isDesktopOAuthState } from '@/lib/auth/desktop-oauth';
import DesktopHandoffNotice from '@/app/(public)/auth/desktop-handoff-notice';
import { getSafeReturnTo } from '@/lib/utils/safe-return-to';
import { AuthApi } from '@/app/(public)/api';

/** Survives React Strict Mode remounts (useRef resets). */
let samlBridgeRan = false;

export default function SamlSsoSuccessPage() {
  const router = useRouter();
  const isHydrated = useAuthStore((s) => s.isHydrated);
  const setTokens = useAuthStore((s) => s.setTokens);
  const logout = useAuthStore((s) => s.logout);
  const [handoffLink, setHandoffLink] = useState<string | null>(null);

  // A desktop sign-in lands here in the user's browser, with a handoff code
  // instead of tokens. Forward it to the app, which holds the PKCE verifier.
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const state = params.get('state');
    if (!isDesktopOAuthState(state) || samlBridgeRan) return;
    samlBridgeRan = true;
    const deepLink = buildDesktopDeepLink('saml', {
      state,
      code: params.get('code'),
      saml_error: params.get('saml_error'),
    });
    setHandoffLink(deepLink);
    window.location.href = deepLink;
  }, []);

  useEffect(() => {
    if (!isHydrated) return;
    if (samlBridgeRan) return;
    samlBridgeRan = true;

    const run = async () => {
      const params = new URLSearchParams(window.location.search);
      const code = params.get('code');
      // The code leaves the address bar and history at once; it is redeemed from memory.
      window.history.replaceState(window.history.state, '', window.location.pathname);
      const verifier = sessionStorage.getItem(SAML_WEB_VERIFIER_KEY);
      sessionStorage.removeItem(SAML_WEB_VERIFIER_KEY);

      if (!code) {
        logout();
        router.replace('/login?error=saml_sso');
        return;
      }

      const { accessToken, refreshToken } = await AuthApi.exchangeSamlCode(
        code,
        verifier ?? undefined,
      );
      if (!accessToken || !refreshToken) {
        logout();
        router.replace('/login?error=saml_sso');
        return;
      }

      setTokens(accessToken, refreshToken);

      const userOk = await fetchAndSetCurrentUser();
      if (!userOk) {
        logout();
        router.replace('/login?error=saml_sso');
        return;
      }

      const returnTo = getSafeReturnTo(params.get('returnTo'));
      router.replace(returnTo ?? '/');
    };

    void run().catch(() => {
      logout();
      router.replace('/login?error=saml_sso');
    });
  }, [isHydrated, logout, router, setTokens]);

  if (handoffLink) return <DesktopHandoffNotice deepLink={handoffLink} />;

  // Full-screen loader until rehydration finishes, bridge completes, and client navigates away.
  return <LoadingScreen />;
}
