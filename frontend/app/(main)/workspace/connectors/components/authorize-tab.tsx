'use client';

import React from 'react';
import { Flex, Text, Separator } from '@radix-ui/themes';
import { Notice } from '@/app/components/ui/notice';
import { SettingsSection } from '@/app/(main)/workspace/components/settings-section';
import { Button } from '@/app/components/ui/button';
import { AuthCard } from './auth-card';
import { useConnectorsStore } from '../store';
import { isConnectorInstanceAuthenticatedForUi } from '../utils/auth-helpers';
import type { AuthCardState } from '../types';

export type AuthorizeTabProps = {
  startOAuthPopup: () => void | Promise<void>;
  isAuthenticating: boolean;
};

/**
 * Browser OAuth step after the instance exists (connector id required).
 * Credentials and OAuth app live on the Authenticate tab; this tab only runs consent.
 *
 * `startOAuthPopup` / `isAuthenticating` are owned by {@link ConnectorPanel} so the OAuth
 * `postMessage` listener stays mounted while the panel is open (Radix Tabs may unmount this tab).
 */
export function AuthorizeTab({ startOAuthPopup, isAuthenticating }: AuthorizeTabProps) {
  const panelConnector = useConnectorsStore((s) => s.panelConnector);
  const panelConnectorId = useConnectorsStore((s) => s.panelConnectorId);
  const connectorConfig = useConnectorsStore((s) => s.connectorConfig);
  const authState = useConnectorsStore((s) => s.authState);

  if (!panelConnector || !panelConnectorId) return null;

  const cardState: AuthCardState =
    authState === 'authenticating' ? 'empty' : (authState as AuthCardState);

  const authed = isConnectorInstanceAuthenticatedForUi(
    panelConnectorId,
    panelConnector,
    connectorConfig
  );
  const reauthFailed = authed && authState === 'failed';
  /**
   * True while the popup + verification flow is active. Using only `isAuthenticating` (not
   * `authState === 'authenticating'`) mirrors the toolset pattern: the hook explicitly resets
   * `authState` to `'empty'` on failure, so relying on `authState` here would leave the button
   * stuck in loading if the hook reset `isAuthenticating` before `authState` caught up.
   */
  const consentOauthBusy = isAuthenticating;
  const reauthOauthBusy = isAuthenticating;

  return (
    <Flex direction="column" gap="6" style={{ padding: '4px 0', width: '100%', minWidth: 0 }}>
      {!authed ? (
        <SettingsSection
          title="Sign in with your provider"
          description={
            <>
              Open your identity provider&apos;s sign-in window and approve access. When sign-in
              succeeds, choose <Text weight="medium">Continue to configuration</Text> in the footer
              to set up sync, filters, and records.
            </>
          }
        >
          <AuthCard
            state={cardState}
            connectorName={panelConnector.name}
            onAuthenticate={() => void startOAuthPopup()}
            onRetry={() => void startOAuthPopup()}
            loading={consentOauthBusy}
          />
        </SettingsSection>
      ) : (
        <SettingsSection
          title="Authorization status"
          description="This instance can access your data at the provider. Continue to configure sync and indexing, or sign in again if you revoked access or rotated credentials."
          gap="4"
        >
          <Notice tone="success">Connected — you can continue to Configure records</Notice>

          {reauthFailed ? (
            <Notice tone="danger" role="alert">
              Sign-in did not complete. Try again, or check your identity provider settings.
            </Notice>
          ) : null}

          <Separator size="4" />

          <Flex direction="column" gap="2">
            <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
              Refresh access
            </Text>
            <Text size="1" style={{ color: 'var(--text-secondary)', lineHeight: 1.55 }}>
              Same as the legacy Reauthenticate action when tokens need to be renewed.
            </Text>
            <Button
              intent="secondary"
              icon="sync_lock"
              type="button"
              loading={reauthOauthBusy}
              loadingLabel="Authenticating…"
              style={{ alignSelf: 'flex-start' }}
              onClick={() => void startOAuthPopup()}
            >
              Re-authenticate with provider
            </Button>
          </Flex>
        </SettingsSection>
      )}
    </Flex>
  );
}
