'use client';

import React, { useCallback, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { IconTile } from '@/app/components/ui/icon-tile';
import { Notice } from '@/app/components/ui/notice';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';
import { FormField } from '@/app/(main)/workspace/components/form-field';
import { isProcessedError } from '@/lib/api';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import { McpServersApi } from '../../../workspace/mcp-servers/api';
import {
  buildMultiEnvAuthPayload,
  isMultiEnvAuthComplete,
  isSecretFieldName,
  needsMultiEnvAuth,
} from '../../../workspace/mcp-servers/stdio-env-auth';
import type { McpMyServerEntry } from '../../../workspace/mcp-servers/types';
import { McpLogoImage } from '../../../workspace/mcp-servers/components';
import { useMcpServerLogo } from '../../../workspace/mcp-servers/logo-store';
import { mcpOAuthFailureMessage, useMcpOAuthPopup } from '../../../workspace/mcp-servers/hooks/use-mcp-oauth-popup';
import { CredentialsActions, CredentialsSubject, CredentialsTools } from './credentials-dialog-parts';
import { browserOAuthBaseUrl } from '@/lib/api/frontend-public-url';
import { SecretTextField } from '@/app/components/ui/secret-text-field';

/** The server's reason when it wrote one for a reader; never our own code's error text or a stack-trace line. */
function extractErrorDetail(e: unknown): string | undefined {
  return (isProcessedError(e) && getUserFacingErrorMessage(e, '')) || undefined;
}

export interface McpCredentialsDialogProps {
  instance: McpMyServerEntry;
  /** Present + non-null → scope every call to the agent-key MCP proxy routes (service-account agents). */
  agentKey?: string | null;
  onClose: () => void;
  /** Refresh the sidebar's MCP list; must not block closing the dialog. */
  onSuccess: () => void | Promise<void>;
  onNotify?: (message: string) => void;
}

/**
 * Attach-time credentials dialog for one MCP server instance inside the agent builder —
 * mirrors `AgentToolsetCredentialsDialog` but far simpler, since MCP auth is just
 * api-token / header / OAuth (no registry-driven schema form). Scoped generically by
 * `agentKey`: personal (`McpServersApi.authenticate`/`getOAuthAuthorizationUrl`) when
 * absent, agent-key (`...AgentInstance`/`getAgentOAuthAuthorizationUrl`) when present.
 */
export function McpCredentialsDialog({
  instance,
  agentKey,
  onClose,
  onSuccess,
  onNotify,
}: McpCredentialsDialogProps) {
  const { t } = useTranslation();
  const isAgentScoped = Boolean(agentKey);
  const isHeaderMode = instance.authMode === 'headers';
  const isOAuthMode = instance.authMode === 'oauth';
  const isNoneMode = instance.authMode === 'none' || instance.useAdminAuth;

  const [apiToken, setApiToken] = useState('');
  const [headerValue, setHeaderValue] = useState('');
  const [envValues, setEnvValues] = useState<Record<string, string>>({});
  const [saving, setSaving] = useState(false);
  const [removeConfirmOpen, setRemoveConfirmOpen] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [isAuthenticated, setIsAuthenticated] = useState(instance.isAuthenticated);
  const logo = useMcpServerLogo(instance._id);

  const verifyAuthenticated = useCallback(async (): Promise<boolean> => {
    const found = agentKey
      ? await McpServersApi.findAgentMcpServerByInstanceId(agentKey, instance._id)
      : (await McpServersApi.getMyMcpServers(false)).instances.find((i) => i._id === instance._id);
    return Boolean(found?.isAuthenticated);
  }, [agentKey, instance._id]);

  const { startOAuthPopup, status: oauthStatus } = useMcpOAuthPopup({
    verifyAuthenticated,
    onFailed: (failure) => setError(mcpOAuthFailureMessage(t, failure)),
    onVerified: () => {
      setIsAuthenticated(true);
      onNotify?.(t('agentBuilder.mcpAuthUpdatedNotify'));
      void Promise.resolve(onSuccess()).catch(() => undefined);
      onClose();
    },
    getAuthorizationUrl: agentKey
      ? (id: string) => McpServersApi.getAgentOAuthAuthorizationUrl(agentKey, id, browserOAuthBaseUrl())
      : undefined,
  });

  const authenticating = oauthStatus === 'authenticating';
  const busy = saving || removing || authenticating;

  const requiredEnv = instance.requiredEnv ?? [];
  const optionalEnv = instance.optionalEnv ?? [];
  const multiEnv = !isHeaderMode && !isOAuthMode && !isNoneMode && needsMultiEnvAuth(requiredEnv);
  const envKeys = multiEnv ? [...requiredEnv, ...optionalEnv] : [];

  const isFieldValid = isHeaderMode
    ? headerValue.trim().length > 0
    : multiEnv
      ? isMultiEnvAuthComplete(requiredEnv, envValues)
      : apiToken.trim().length > 0;

  const handleSaveCredentials = async () => {
    if (!isFieldValid) return;
    setSaving(true);
    setError(null);
    try {
      const payload = isHeaderMode
        ? { headerValue: headerValue.trim() }
        : multiEnv
          ? buildMultiEnvAuthPayload(requiredEnv, optionalEnv, envValues)
          : { apiToken: apiToken.trim() };
      if (isAgentScoped) {
        if (isAuthenticated) {
          await McpServersApi.updateAgentInstanceCredentials(agentKey!, instance._id, payload);
        } else {
          await McpServersApi.authenticateAgentInstance(agentKey!, instance._id, payload);
        }
      } else if (isAuthenticated) {
        await McpServersApi.updateCredentials(instance._id, payload);
      } else {
        await McpServersApi.authenticate(instance._id, payload);
      }
      setIsAuthenticated(true);
      onNotify?.(t('agentBuilder.mcpAuthUpdatedNotify'));
      await Promise.resolve(onSuccess()).catch(() => undefined);
      onClose();
    } catch (e) {
      setError(extractErrorDetail(e) || t('agentBuilder.mcpAuthSaveError'));
    } finally {
      setSaving(false);
    }
  };

  const handleRemoveConfirmed = async () => {
    setRemoveConfirmOpen(false);
    setRemoving(true);
    setError(null);
    try {
      if (isAgentScoped) {
        await McpServersApi.removeAgentInstanceCredentials(agentKey!, instance._id);
      } else {
        await McpServersApi.removeCredentials(instance._id);
      }
      setIsAuthenticated(false);
      onNotify?.(t('agentBuilder.mcpAuthUpdatedNotify'));
      await Promise.resolve(onSuccess()).catch(() => undefined);
      onClose();
    } catch (e) {
      setError(extractErrorDetail(e) || t('agentBuilder.mcpAuthRemoveError'));
    } finally {
      setRemoving(false);
    }
  };

  // Reconnecting is a new sign-in: the stored tokens are replaced only when it succeeds.
  const handleOAuthConnect = async () => {
    setError(null);
    await startOAuthPopup(instance._id);
  };

  const displayName = instance.name || instance.typeId || t('agentBuilder.mcpServerDefaultName');
  const tools = instance.tools || [];

  return (
    <>
      <AppDialog
        open
        onOpenChange={(open) => !open && onClose()}
        busy={busy}
        closeButton
        title={t('agentBuilder.mcpCredentialsTitle')}
        description={t('agentBuilder.mcpCredentialsDesc')}
        footer={
          <CredentialsActions
            authenticated={isAuthenticated}
            oauth={isOAuthMode}
            hasPrimary={!isNoneMode}
            primaryDisabled={!isFieldValid}
            saving={saving}
            authenticating={authenticating}
            busy={busy}
            closeDisabled={busy}
            onSave={() => void handleSaveCredentials()}
            onConnect={() => void handleOAuthConnect()}
            onRemove={() => setRemoveConfirmOpen(true)}
            onClose={onClose}
          />
        }
      >
        <Flex direction="column" gap="4">
          <CredentialsSubject
            mark={logo ? <IconTile size="lg"><McpLogoImage src={logo} size={28} /></IconTile> : <IconTile size="lg" icon="hub" />}
            name={displayName}
            badges={[instance.authMode]}
          />

          {isAgentScoped ? <Notice icon="smart_toy">{t('agentBuilder.agentCredentialScopeCallout')}</Notice> : null}
          {isAgentScoped && !isNoneMode ? (
            <Notice tone="warning">{t('agentBuilder.agentCredentialPersonalSignInWarning')}</Notice>
          ) : null}
          {error ? (
            <Notice tone="danger" role="alert">
              {error}
            </Notice>
          ) : null}

          {isNoneMode ? <Text size="2">{t('agentBuilder.noCredentialsRequired')}</Text> : null}

          {isOAuthMode ? (
            <Notice tone={isAuthenticated ? 'success' : 'info'} icon={isAuthenticated ? 'verified_user' : 'link'}>
              {isAuthenticated ? t('agentBuilder.oauthConnectedDesc') : t('agentBuilder.oauthPendingDesc')}
            </Notice>
          ) : null}

          {!isOAuthMode && !isNoneMode ? (
            <>
              {isHeaderMode ? (
                <FormField
                  label={t('workspace.mcpServers.form.headerValue', { headerName: instance.headerName || 'Authorization' })}
                >
                  <SecretTextField
                    size="2"
                    value={headerValue}
                    onChange={(e) => setHeaderValue(e.target.value)}
                    disabled={busy}
                    autoFocus
                  />
                </FormField>
              ) : multiEnv ? (
                envKeys.map((envKey, index) => (
                  <FormField key={envKey} label={envKey} required={requiredEnv.includes(envKey)} optional={!requiredEnv.includes(envKey)}>
                    <SecretTextField
                      size="2"
                      masked={isSecretFieldName(envKey)}
                      value={envValues[envKey] ?? ''}
                      onChange={(e) => setEnvValues((prev) => ({ ...prev, [envKey]: e.target.value }))}
                      disabled={busy}
                      autoFocus={index === 0}
                    />
                  </FormField>
                ))
              ) : (
                <FormField label={t('workspace.mcpServers.form.apiToken')}>
                  <SecretTextField
                    size="2"
                    value={apiToken}
                    onChange={(e) => setApiToken(e.target.value)}
                    disabled={busy}
                    autoFocus
                  />
                </FormField>
              )}
              {isAuthenticated ? <Notice tone="success">{t('agentBuilder.credentialUpdateHint')}</Notice> : null}
            </>
          ) : null}

          <CredentialsTools names={tools.map((tool) => tool.name)} />
        </Flex>
      </AppDialog>

      <ConfirmationDialog
        open={removeConfirmOpen}
        onOpenChange={setRemoveConfirmOpen}
        title={
          isOAuthMode
            ? t('agentBuilder.disconnectOAuthTitle', { name: displayName })
            : t('agentBuilder.removeCredentialsTitle')
        }
        message={
          isOAuthMode
            ? t('agentBuilder.disconnectOAuthDesc', { name: displayName })
            : t('agentBuilder.removeCredentialsDesc', { name: displayName })
        }
        confirmLabel={isOAuthMode ? t('agentBuilder.disconnectOAuth') : t('agentBuilder.remove')}
        confirmLoadingLabel={isOAuthMode ? t('agentBuilder.disconnectOAuthProgress') : t('agentBuilder.removing')}
        isLoading={removing}
        onConfirm={() => void handleRemoveConfirmed()}
      />
    </>
  );
}
