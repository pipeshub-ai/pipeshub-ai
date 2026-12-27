'use client';

import { useEffect, useState } from 'react';
import { LoadingScreen } from '@/app/components/ui/auth-guard';
import { buildDesktopDeepLink, isDesktopOAuthState } from '@/lib/auth/desktop-oauth';
import DesktopHandoffNotice from '@/app/(public)/auth/desktop-handoff-notice';
import SignInNotCompleted from '@/app/(public)/auth/sign-in-not-completed';

const MS_OAUTH_CB_PREFIX = 'ms_oauth_cb_';

/** One handoff per page load: React strict mode runs the effect twice. */
let handedOff = false;

export default function MicrosoftCallbackPage() {
  const [handoffLink, setHandoffLink] = useState<string | null>(null);
  const [notCompleted, setNotCompleted] = useState(false);

  useEffect(() => {
    const hashParams = new URLSearchParams(window.location.hash.substring(1));
    const queryParams = new URLSearchParams(window.location.search);
    const getParam = (key: string) => hashParams.get(key) || queryParams.get(key);

    const code = getParam('code');
    const state = getParam('state');
    const error = getParam('error');
    const errorDescription = getParam('error_description');

    // Desktop sign-in ran in the user's own browser, not in a popup the app
    // owns. Hand the code over and let the app validate its own state. The
    // dedupe below guards the popup's postMessage, which this path never uses.
    if (isDesktopOAuthState(state)) {
      if (handedOff) return;
      handedOff = true;
      const deepLink = buildDesktopDeepLink('microsoft', {
        state,
        code,
        error,
        error_description: errorDescription,
      });
      setHandoffLink(deepLink);
      window.location.href = deepLink;
      return;
    }

    // Opened outside the sign-in popup: nobody is waiting for an answer, and window.close() does nothing.
    if (!window.opener) setNotCompleted(true);

    const dedupeId = state || code?.slice(0, 48) || error || 'empty';
    try {
      const dedupeKey = `${MS_OAUTH_CB_PREFIX}${dedupeId}`;
      if (sessionStorage.getItem(dedupeKey) === '1') {
        window.close();
        return;
      }
      sessionStorage.setItem(dedupeKey, '1');
    } catch {
      // sessionStorage unavailable — opener still dedupes via PKCE verifier consumption
    }

    const expectedState = localStorage.getItem('microsoft_oauth_state');
    localStorage.removeItem('microsoft_oauth_state');

    // None stored: this browser started no sign-in, so whose answer this is cannot be told.
    if (!expectedState || state !== expectedState) {
      if (window.opener) {
        window.opener.postMessage(
          {
            type: 'MICROSOFT_AUTH_ERROR',
            error: 'Authentication response validation failed. Please try again.',
          },
          window.location.origin,
        );
      }
      window.close();
      return;
    }

    if (error) {
      if (window.opener) {
        window.opener.postMessage(
          {
            type: 'MICROSOFT_AUTH_ERROR',
            error: errorDescription || error || 'Microsoft sign-in failed.',
          },
          window.location.origin,
        );
      }
      window.close();
      return;
    }

    if (code && window.opener) {
      window.opener.postMessage(
        { type: 'MICROSOFT_AUTH_SUCCESS', code },
        window.location.origin,
      );
    } else if (window.opener) {
      window.opener.postMessage(
        {
          type: 'MICROSOFT_AUTH_ERROR',
          error: 'No authorization code received from Microsoft.',
        },
        window.location.origin,
      );
    }

    window.close();
  }, []);

  if (handoffLink) return <DesktopHandoffNotice deepLink={handoffLink} />;
  if (notCompleted) return <SignInNotCompleted />;

  return <LoadingScreen />;
}
