'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/app/components/ui/button';
import { StatusPage } from '@/app/components/feedback/status-page';
import { McpServersApi } from '@/app/(main)/workspace/mcp-servers/api';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import { failOnSessionEnd } from '@/lib/api/session-cache';
import { integrationHandoffLink, type DesktopIntegrationFamily } from '@/lib/auth/desktop-oauth';
import DesktopHandoffNotice from '@/app/(public)/auth/desktop-handoff-notice';
import {
  postMcpOAuthErrorToOpener,
  postMcpOAuthSuccessToOpener,
} from '@/app/(main)/workspace/mcp-servers/oauth/mcp-oauth-window-messages';

type CallbackStatus = 'processing' | 'success' | 'error';

function closePopup() {
  try {
    window.close();
  } catch {
    /* ignore */
  }
}

type CompleteCallback = (params: { code: string; state: string }) => Promise<{
  success: boolean;
  instanceId?: string | null;
  errorMessage?: string | null;
}>;

/**
 * Completes an OAuth sign-in in a popup: exchanges `code`+`state` via the Node proxy
 * (MCP's `GET /api/v1/mcp-servers/oauth/callback` unless `completeCallback` names another
 * feature's), notifies the opener with `MCP_OAUTH_SUCCESS` / `MCP_OAUTH_ERROR`, then closes the window.
 */
export function McpOAuthCallbackClient({
  completeCallback = McpServersApi.completeOAuthCallback,
  desktopFamily = 'mcp',
}: { completeCallback?: CompleteCallback; desktopFamily?: DesktopIntegrationFamily } = {}) {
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
    const handoff = integrationHandoffLink(desktopFamily, new URLSearchParams(window.location.search));
    if (handoff) {
      setHandoffLink(handoff);
      window.location.href = handoff;
      return;
    }

    const run = async () => {
      try {
        const searchParams = new URLSearchParams(window.location.search);
        const code = searchParams.get('code');
        const state = searchParams.get('state');
        const oauthError = searchParams.get('error');
        const oauthErrorDescription = searchParams.get('error_description');

        if (oauthError) {
          const providerMessage =
            oauthErrorDescription?.trim() || oauthError || t('workspace.mcpServers.oauth.retryHint');
          throw new Error(t('workspace.mcpServers.oauth.providerError', { error: providerMessage }));
        }
        if (!code) {
          throw new Error(t('workspace.mcpServers.oauth.noCode'));
        }
        if (!state) {
          throw new Error(t('workspace.mcpServers.oauth.noState'));
        }

        // A sign-out (e.g. in another tab) drops the answer: fail into the error state rather than spin forever.
        const data = await failOnSessionEnd(completeCallback({ code, state }));

        if (!data?.success) {
          const friendlyMessage = data?.errorMessage;
          throw new Error(
            typeof friendlyMessage === 'string' && friendlyMessage.trim()
              ? friendlyMessage
              : t('workspace.mcpServers.oauth.backendRejected')
          );
        }

        setStatus('success');
        setMessage(t('workspace.mcpServers.oauth.successBody'));
        setTimeout(() => {
          postMcpOAuthSuccessToOpener(data.instanceId ?? null);
          closeWindow();
        }, 900);
      } catch (e) {
        const detail = getUserFacingErrorMessage(e, t('workspace.mcpServers.oauth.retryHint'));
        setStatus('error');
        setError(detail);
        postMcpOAuthErrorToOpener(detail);
      }
    };

    void run();
  }, [closeWindow, completeCallback, desktopFamily, t]);

  if (handoffLink) {
    return <DesktopHandoffNotice deepLink={handoffLink} titleKey="auth.desktopHandoff.integrationTitle" />;
  }

  if (status === 'success') {
    return (
      <StatusPage icon="check" tone="success" title={t('workspace.mcpServers.oauth.successTitle')}>
        {message}
      </StatusPage>
    );
  }
  if (status === 'error') {
    return (
      <StatusPage
        icon="error"
        tone="danger"
        title={t('workspace.mcpServers.oauth.failedTitle')}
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
    <StatusPage loading title={t('workspace.mcpServers.oauth.completingTitle')}>
      {t('workspace.mcpServers.oauth.processingHint')}
    </StatusPage>
  );
}
