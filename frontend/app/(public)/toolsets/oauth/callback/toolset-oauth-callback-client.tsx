'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/app/components/ui/button';
import { StatusPage } from '@/app/components/feedback/status-page';
import { ToolsetsApi } from '@/app/(main)/toolsets/api';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import { failOnSessionEnd } from '@/lib/api/session-cache';
import { integrationHandoffLink } from '@/lib/auth/desktop-oauth';
import DesktopHandoffNotice from '@/app/(public)/auth/desktop-handoff-notice';
import {
  postToolsetOAuthErrorToOpener,
  postToolsetOAuthSuccessToOpener,
} from '@/app/(main)/toolsets/oauth/toolset-oauth-window-messages';
import { parseToolsetOAuthCallbackSlug } from '@/app/(main)/toolsets/oauth/parse-toolset-oauth-callback-slug';

type CallbackStatus = 'processing' | 'success' | 'error';

function closePopup() {
  try {
    window.close();
  } catch {
    /* ignore */
  }
}

/**
 * Completes toolset OAuth in a popup: exchanges `code` via the Node API (same contract as the legacy SPA),
 * notifies the opener with `oauth-success` / `oauth-error`, then closes the window.
 *
 * The toolset slug (for optional `postMessage` metadata) is taken from the URL path when present
 * (`/toolsets/oauth/callback/:slug`); no build-time slug list is required.
 */
export function ToolsetOAuthCallbackClient() {
  const { t } = useTranslation();
  const [status, setStatus] = useState<CallbackStatus>('processing');
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const ranRef = useRef(false);
  const [handoffLink, setHandoffLink] = useState<string | null>(null);

  const closeWindow = useCallback(() => {
    closePopup();
  }, []);

  useEffect(() => {
    if (ranRef.current) return;
    ranRef.current = true;

    // Started from the desktop app: hand code+state to it rather than completing here with
    // this browser's session, which may be signed out or belong to someone else.
    const handoff = integrationHandoffLink('toolset', new URLSearchParams(window.location.search));
    if (handoff) {
      setHandoffLink(handoff);
      window.location.href = handoff;
      return;
    }

    const run = async () => {
      const toolsetSlug = parseToolsetOAuthCallbackSlug(window.location.pathname);

      try {
        const searchParams = new URLSearchParams(window.location.search);
        const code = searchParams.get('code');
        const state = searchParams.get('state');
        const oauthError = searchParams.get('error');
        const oauthErrorDescription = searchParams.get('error_description');

        if (oauthError) {
          const providerMessage =
            oauthErrorDescription?.trim() ||
            oauthError ||
            t('agentBuilder.toolsetOAuthErrorRetryHint');
          throw new Error(t('agentBuilder.toolsetOAuthProviderError', { error: providerMessage }));
        }
        if (!code) {
          throw new Error(t('agentBuilder.toolsetOAuthNoCode'));
        }
        if (!state) {
          throw new Error(t('agentBuilder.toolsetOAuthNoState'));
        }

        // A sign-out (e.g. in another tab) drops the answer: fail into the error state rather than spin forever.
        const data = await failOnSessionEnd(
          ToolsetsApi.completeToolsetOAuthCallback({
            code,
            state,
            oauthError,
            baseUrl: window.location.origin,
          }),
        );

        if (data?.success === false) {
          const friendlyMessage = data.errorMessage;
          const errorCode = data.error;
          throw new Error(
            (typeof friendlyMessage === 'string' && friendlyMessage.trim())
              ? friendlyMessage
              : (typeof errorCode === 'string' && errorCode.trim())
                ? t('agentBuilder.toolsetOAuthServerError', { defaultValue: 'Authentication failed. Please try again or contact your administrator.' })
                : t('agentBuilder.toolsetOAuthBackendRejected')
          );
        }

        const ok = Boolean(data?.success) || Boolean(data?.redirectUrl) || Boolean(data?.redirect_url);

        if (!ok) {
          throw new Error(t('agentBuilder.toolsetOAuthBackendRejected'));
        }

        setStatus('success');
        setMessage(t('agentBuilder.toolsetOAuthSuccessBody'));
        setTimeout(() => {
          postToolsetOAuthSuccessToOpener(toolsetSlug);
          closeWindow();
        }, 1200);
      } catch (e) {
        const detail = getUserFacingErrorMessage(e, t('agentBuilder.toolsetOAuthErrorRetryHint'));
        setStatus('error');
        setError(detail);
        postToolsetOAuthErrorToOpener(toolsetSlug, detail);
      }
    };

    void run();
  }, [closeWindow, t]);

  if (handoffLink) {
    return <DesktopHandoffNotice deepLink={handoffLink} titleKey="auth.desktopHandoff.integrationTitle" />;
  }

  if (status === 'success') {
    return (
      <StatusPage icon="check" tone="success" title={t('agentBuilder.toolsetOAuthSuccessTitle')}>
        {message}
      </StatusPage>
    );
  }
  if (status === 'error') {
    return (
      <StatusPage
        icon="error"
        tone="danger"
        title={t('agentBuilder.toolsetOAuthFailedTitle')}
        action={
          <Button intent="secondary" icon="close" onClick={closeWindow}>
            {t('common.close')}
          </Button>
        }
      >
        {error}
      </StatusPage>
    );
  }
  return (
    <StatusPage loading title={t('agentBuilder.toolsetOAuthCompletingTitle')}>
      {t('agentBuilder.toolsetOAuthProcessingHint')}
    </StatusPage>
  );
}
