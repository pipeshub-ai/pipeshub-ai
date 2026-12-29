'use client';

import { useEffect, useRef, useState } from 'react';
import NextLink from 'next/link';
import { useTranslation } from 'react-i18next';
import { Button } from '@/app/components/ui/button';
import { StatusPage } from '@/app/components/feedback/status-page';
import { ConnectorsApi } from '@/app/(main)/workspace/connectors/api';
import type { UserAccessLinkInfo } from '@/app/(main)/workspace/connectors/types';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import { apiErrorStatus } from '@/lib/api/caught-api-error';
import { webUrlOrThrow } from '@/lib/utils/web-url';

type View =
  | { kind: 'loading' }
  | { kind: 'ready'; info: UserAccessLinkInfo }
  | { kind: 'confirmOptOut'; info: UserAccessLinkInfo }
  | { kind: 'expired' }
  | { kind: 'optedOut' }
  | { kind: 'rateLimited' }
  | { kind: 'error'; reason: string | null };

/** 404: unknown, expired or used; 400: not a token at all; 429: the per-address limit. Anything else keeps the server's reason. */
function failedView(e: unknown, expiredOn400: boolean): View {
  const status = apiErrorStatus(e);
  if (status === 429) return { kind: 'rateLimited' };
  if (status === 404 || (expiredOn400 && status === 400)) return { kind: 'expired' };
  return { kind: 'error', reason: getUserFacingErrorMessage(e, '') || null };
}

function OpenAppButton({ href }: { href: string }) {
  const { t } = useTranslation();
  return (
    <Button intent="secondary" asChild>
      <NextLink href={href}>{t('workspace.connectors.userAccess.link.openApp')}</NextLink>
    </Button>
  );
}

/**
 * Reads `?token=` and starts the source sign-in in this tab. With `&optOut=1` it asks first:
 * mail scanners open links, so loading the page must not turn reminders off.
 */
const LINK_TOKEN_KEY = 'pipeshub:connectLinkToken';
const LINK_ENTRY_KEY = 'pipeshubConnectLink';

export function ConnectAccountClient() {
  const { t } = useTranslation();
  const [view, setView] = useState<View>({ kind: 'loading' });
  const [token, setToken] = useState('');
  const [busy, setBusy] = useState(false);
  const ranRef = useRef(false);

  useEffect(() => {
    if (ranRef.current) return;
    ranRef.current = true;
    const params = new URLSearchParams(window.location.search);
    // The token works without a login: keep it out of the address bar and history, and in this
    // tab only, so a reload or Back from the source still finds it.
    // Each history entry keeps its own link (two links opened in one tab must not swap on reload).
    const state = (window.history.state ?? {}) as Record<string, unknown>;
    const entry = typeof state[LINK_ENTRY_KEY] === 'string' ? (state[LINK_ENTRY_KEY] as string) : String(Date.now());
    let linkToken = params.get('token')?.trim() ?? '';
    try {
      if (linkToken) sessionStorage.setItem(`${LINK_TOKEN_KEY}:${entry}`, linkToken);
      else linkToken = sessionStorage.getItem(`${LINK_TOKEN_KEY}:${entry}`) ?? '';
    } catch {
      // Storage blocked: the token only lives in this page.
    }
    if (params.has('token')) {
      params.delete('token');
      const rest = params.toString();
      window.history.replaceState(
        { ...state, [LINK_ENTRY_KEY]: entry },
        '',
        `${window.location.pathname}${rest ? `?${rest}` : ''}`
      );
    }
    setToken(linkToken);
    if (!linkToken) {
      setView({ kind: 'expired' });
      return;
    }
    const optOut = params.get('optOut') === '1';
    ConnectorsApi.getUserAccessLinkInfo(linkToken)
      .then((info) => setView(optOut ? { kind: 'confirmOptOut', info } : { kind: 'ready', info }))
      .catch((e) => setView(failedView(e, true)));
  }, []);

  // Back from the source restores this page from the back/forward cache with the button still spinning.
  useEffect(() => {
    const onPageShow = (event: PageTransitionEvent) => {
      if (event.persisted) setBusy(false);
    };
    window.addEventListener('pageshow', onPageShow);
    return () => window.removeEventListener('pageshow', onPageShow);
  }, []);

  const proceed = async () => {
    setBusy(true);
    try {
      window.location.assign(webUrlOrThrow(await ConnectorsApi.authorizeUserAccessLink(token)));
    } catch (e) {
      setBusy(false);
      setView(failedView(e, false));
    }
  };

  const optOut = async () => {
    setBusy(true);
    try {
      await ConnectorsApi.optOutUserAccessLink(token);
      setView({ kind: 'optedOut' });
    } catch (e) {
      setView(failedView(e, true));
    } finally {
      setBusy(false);
    }
  };

  const forEmail = (info: UserAccessLinkInfo) =>
    t('workspace.connectors.userAccess.link.forEmail', { email: info.email });

  switch (view.kind) {
    case 'loading':
      return <StatusPage loading title={t('workspace.connectors.userAccess.link.loading')} />;
    case 'ready': {
      const { info } = view;
      const source = info.sourceType || info.connectorName;
      const canSignIn = !info.connected && info.signInAvailable;
      return (
        <StatusPage
          icon={info.connected ? 'check' : 'link'}
          tone={info.connected ? 'success' : 'neutral'}
          title={t('workspace.connectors.userAccess.link.title', { source })}
          action={
            canSignIn ? (
              <Button size="lg" loading={busy} onClick={() => void proceed()}>
                {t('workspace.connectors.userAccess.link.continue', { source })}
              </Button>
            ) : (
              <OpenAppButton href="/" />
            )
          }
        >
          <p style={{ margin: 0 }}>{forEmail(info)}</p>
          <p style={{ margin: 'var(--space-3) 0 0' }}>
            {info.connected
              ? t('workspace.connectors.userAccess.link.alreadyConnected', { source })
              : canSignIn
                ? t('workspace.connectors.userAccess.connectDialog.signInHint', { source })
                : t('workspace.connectors.userAccess.link.noSignIn')}
          </p>
        </StatusPage>
      );
    }
    case 'confirmOptOut':
      return (
        <StatusPage
          icon="notifications_off"
          title={t('workspace.connectors.userAccess.link.confirmOptOut', { name: view.info.connectorName })}
          action={
            <Button size="lg" loading={busy} onClick={() => void optOut()}>
              {t('workspace.connectors.userAccess.link.stopReminders')}
            </Button>
          }
        >
          {forEmail(view.info)}
        </StatusPage>
      );
    case 'optedOut':
      return (
        <StatusPage
          icon="notifications_off"
          tone="success"
          title={t('workspace.connectors.userAccess.link.optedOut')}
          action={<OpenAppButton href="/" />}
        />
      );
    case 'expired':
      return (
        <StatusPage
          icon="link_off"
          title={t('workspace.connectors.userAccess.link.expired')}
          action={<OpenAppButton href="/" />}
        />
      );
    default:
      return (
        <StatusPage
          icon="error_outline"
          tone="danger"
          title={
            view.kind === 'rateLimited'
              ? t('workspace.connectors.userAccess.link.rateLimited')
              : (view.kind === 'error' && view.reason) || t('workspace.connectors.userAccess.link.error')
          }
        />
      );
  }
}
