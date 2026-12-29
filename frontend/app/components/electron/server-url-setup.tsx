'use client';

import React, { useState, useLayoutEffect, useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text, Heading } from '@radix-ui/themes';
import AuthField from '@/app/(public)/forms/form-components/auth-field';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { requestElectronServerUrlChange } from '@/lib/store/auth-store';
import { ELECTRON_SERVER_URL_NAVIGATION_EVENT } from '@/config';
import { getApiBaseUrl } from '@/lib/utils/api-base-url';
import {
  isElectron,
  setSessionApiBaseUrl,
  shouldSkipElectronServerUrlSetup,
} from '@/lib/electron';
import { LoadingScreen } from '@/app/components/ui/auth-guard';

/**
 * ServerUrlGuard — wraps the app in Electron until the user connects a server URL.
 * Connect saves a draft (localStorage) for pre-fill on reopen; login ack is set
 * only after successful sign-in. Without ack, quit + reopen shows this screen
 * again with the last URL pre-filled.
 *
 * `allowChangeServer` renders a small "Change server" affordance over the
 * guarded pre-auth screens (login/sign-up) so a typo'd or unreachable URL can
 * be corrected on the spot — without it, a bad URL leads straight to a login
 * screen that can only fail, with no way back short of quitting the app.
 * Only pass this on layouts reachable while signed out; once authenticated,
 * server changes go through the explicit workspace-menu logout instead.
 *
 * On web this component is transparent (renders children immediately).
 */
export function ServerUrlGuard({
  children,
  allowChangeServer = false,
}: {
  children: React.ReactNode;
  allowChangeServer?: boolean;
}) {
  const [needsSetup, setNeedsSetup] = useState<boolean | null>(null);

  // useLayoutEffect (not useEffect) so we commit the real route before the
  // first browser paint. A plain effect runs after paint — on full navigations
  // (logout → /chat, or after URL setup "Continue") users briefly saw a blank
  // white screen because we returned null until the effect ran.
  //
  // The `isElectron()` check is inside the effect (not at the top of the
  // component) so the server-rendered HTML and the first client render both
  // produce <LoadingScreen />. That keeps the SSR/CSR trees identical under
  // Next's static export — `isElectron()` returns false in SSR but true at
  // runtime in Electron, and a top-level branch would mismatch on hydration.
  // Web users see no flash because the effect runs synchronously before paint.
  useLayoutEffect(() => {
    if (!isElectron()) {
      setNeedsSetup(false);
      return;
    }
    setNeedsSetup(!shouldSkipElectronServerUrlSetup());
  }, []);

  // Workspace logout clears the ack but keeps the last URL — re-show this screen
  // without remounting the layout (useLayoutEffect above only runs once).
  useEffect(() => {
    if (!isElectron()) return;
    const onWorkspaceLogout = () => setNeedsSetup(true);
    window.addEventListener(ELECTRON_SERVER_URL_NAVIGATION_EVENT, onWorkspaceLogout);
    return () => {
      window.removeEventListener(ELECTRON_SERVER_URL_NAVIGATION_EVENT, onWorkspaceLogout);
    };
  }, []);

  if (needsSetup === null) return <LoadingScreen />;

  if (needsSetup) {
    return <ServerUrlSetupScreen onComplete={() => setNeedsSetup(false)} />;
  }

  return (
    <>
      {children}
      {allowChangeServer && isElectron() && <ChangeServerLink />}
    </>
  );
}

/** Persistent escape hatch for pre-auth Electron screens — see ServerUrlGuard. */
function ChangeServerLink() {
  const { t } = useTranslation();

  return (
    <Button
      intent="link"
      size="sm"
      type="button"
      onClick={() => requestElectronServerUrlChange()}
      style={{
        position: 'fixed',
        top: 'var(--space-4)',
        right: 'var(--space-4)',
        zIndex: 'var(--z-float)',
      }}
    >
      {t('electron.serverUrlSetup.changeServer')}
    </Button>
  );
}

function ServerUrlSetupScreen({ onComplete }: { onComplete: () => void }) {
  const { t } = useTranslation();
  const existing = typeof window !== 'undefined' ? getApiBaseUrl() : '';
  const [url, setUrl] = useState(existing);
  const [error, setError] = useState('');

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    setError('');

    const trimmed = url.trim().replace(/\/+$/, '');
    if (!trimmed) {
      setError(t('electron.serverUrlSetup.errors.empty'));
      return;
    }

    let parsed: URL;
    try {
      parsed = new URL(trimmed);
    } catch {
      setError(t('electron.serverUrlSetup.errors.invalid'));
      return;
    }

    // Reject javascript:, file:, data:, etc. The stored value is later used as
    // axios.baseURL and string-concatenated into fetch() URLs, so anything
    // other than http(s) is unsafe.
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
      setError(t('electron.serverUrlSetup.errors.protocol'));
      return;
    }

    setSessionApiBaseUrl(trimmed);
    onComplete();
  };

  return (
    <Flex
      align="center"
      justify="center"
      className="viewport-height"
      style={{
        padding: 'var(--space-4)',
        backgroundColor: 'var(--surface-subtle)',
      }}
    >
      <Card padding="lg" className="enter" style={{ width: '100%', maxWidth: 440 }}>
        {/* Logo / header */}
        <Flex direction="column" align="center" gap="3" style={{ marginBottom: 'var(--space-6)' }}>
          <img
            src="/logo/pipes-hub.svg"
            alt="PipesHub"
            width={56}
            height={56}
          />
          <Heading size="5" align="center">
            {t('electron.serverUrlSetup.title')}
          </Heading>
          <Text size="2" color="gray" align="center">
            {existing
              ? t('electron.serverUrlSetup.subtitleExisting')
              : t('electron.serverUrlSetup.subtitleFirstRun')}
          </Text>
        </Flex>

        {/* Form */}
        <form onSubmit={handleSubmit}>
          <Flex direction="column" gap="4">
            <AuthField
              id="server-url"
              type="text"
              label={t('electron.serverUrlSetup.label')}
              value={url}
              onChange={(value) => {
                setUrl(value);
                setError('');
              }}
              error={error}
              placeholder="http://localhost:3000"
              autoFocus
            />

            <Button
              size="lg"
              type="submit"
              style={{ width: '100%' }}
            >
              {t('electron.serverUrlSetup.submit')}
            </Button>
          </Flex>
        </form>
      </Card>
    </Flex>
  );
}
