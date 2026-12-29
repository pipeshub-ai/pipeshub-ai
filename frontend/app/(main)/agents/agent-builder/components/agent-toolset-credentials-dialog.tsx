'use client';

import React, { startTransition, useCallback, useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { IconTile } from '@/app/components/ui/icon-tile';
import { Notice } from '@/app/components/ui/notice';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';
import { ToolsetCredentialsSkeleton } from '@/app/(main)/workspace/connectors/components/setup-form-skeletons';
import { SchemaFormField } from '@/app/(main)/workspace/connectors/components/schema-form-field';
import type { AuthSchemaField } from '@/app/(main)/workspace/connectors/types';
import { isNoneAuthType, isOAuthType, isCredentialAuthType } from '@/app/(main)/workspace/connectors/utils/auth-helpers';
import { formatAuthTypeName } from '@/app/(main)/workspace/connectors/components/authenticate-tab/helpers';
import { ToolsetsApi, type BuilderSidebarToolset } from '@/app/(main)/toolsets/api';
import {
  apiErrorDetail,
  authFieldsForType,
  getToolsetAuthConfigFromSchema,
  isOrgOAuthAppCredentialFieldName,
} from './toolset-agent-auth-helpers';
import { CredentialsActions, CredentialsSubject, CredentialsTools } from './credentials-dialog-parts';
import { useToolsetOauthPopupFlow } from '../hooks/use-toolset-oauth-popup-flow';
import { browserOAuthBaseUrl } from '@/lib/api/frontend-public-url';

export interface AgentToolsetCredentialsDialogProps {
  toolset: BuilderSidebarToolset;
  instanceId: string;
  agentKey: string;
  onClose: () => void;
  /** Refresh toolsets / follow-up work; must not block closing the dialog. */
  onSuccess: () => void | Promise<void>;
  /** Optional banner / toast line (e.g. OAuth success or cancelled). */
  onNotify?: (message: string) => void;
}

export function AgentToolsetCredentialsDialog({
  toolset,
  instanceId,
  agentKey,
  onClose,
  onSuccess,
  onNotify,
}: AgentToolsetCredentialsDialogProps) {
  const { t } = useTranslation();
  const authType = (toolset.authType || 'NONE').toUpperCase();
  const productName =
    toolset.displayName || toolset.name || t('agentBuilder.toolsetDefaultName');
  const instanceLabel = (toolset.instanceName ?? '').trim();
  const displayName = instanceLabel || productName;
  const subtitle =
    instanceLabel && productName && instanceLabel !== productName ? productName : null;
  const iconPath = toolset.iconPath || '';
  const tools = toolset.tools || [];
  const [iconBroken, setIconBroken] = useState(false);

  const [schemaRaw, setSchemaRaw] = useState<unknown>(null);
  const [schemaLoading, setSchemaLoading] = useState(true);
  const [formData, setFormData] = useState<Record<string, unknown>>({});
  const [formErrors, setFormErrors] = useState<Record<string, string>>({});
  const [saveAttempted, setSaveAttempted] = useState(false);

  const [saving, setSaving] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [removeConfirmOpen, setRemoveConfirmOpen] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [isAuthenticated, setIsAuthenticated] = useState(toolset.isAuthenticated ?? false);

  useEffect(() => {
    setIsAuthenticated(toolset.isAuthenticated ?? false);
  }, [toolset.isAuthenticated]);

  useEffect(() => {
    setIconBroken(false);
  }, [iconPath]);

  const authConfig = useMemo(() => getToolsetAuthConfigFromSchema(schemaRaw), [schemaRaw]);

  const manageFields: AuthSchemaField[] = useMemo(
    () => authFieldsForType(authConfig, authType),
    [authConfig, authType]
  );

  /** Never collect org OAuth app id/secret in agent (or user) credential flows. */
  const userCredentialFields = useMemo(
    () => manageFields.filter((f) => !isOrgOAuthAppCredentialFieldName(f.name)),
    [manageFields]
  );

  useEffect(() => {
    const toolsetType = toolset.toolsetType?.trim();
    if (!toolsetType) {
      setSchemaLoading(false);
      return;
    }
    let cancelled = false;
    (async () => {
      try {
        setSchemaLoading(true);
        const s = await ToolsetsApi.getToolsetRegistrySchema(toolsetType);
        if (!cancelled) setSchemaRaw(s);
      } catch {
        if (!cancelled) setSchemaRaw(null);
      } finally {
        if (!cancelled) setSchemaLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [toolset.toolsetType]);

  useEffect(() => {
    if (!toolset.auth || authType === 'OAUTH' || isNoneAuthType(authType)) return;
    const hydrated: Record<string, unknown> = {};
    userCredentialFields.forEach((field) => {
      const v = toolset.auth?.[field.name];
      if (v !== undefined && v !== null) {
        hydrated[field.name] = Array.isArray(v) ? v.join(',') : v;
      }
    });
    if (Object.keys(hydrated).length > 0) {
      setFormData((prev) => ({ ...hydrated, ...prev }));
    }
  }, [toolset.auth, authType, userCredentialFields]);

  const setField = useCallback((name: string, value: unknown) => {
    setFormData((p) => ({ ...p, [name]: value }));
    setFormErrors((p) => {
      const n = { ...p };
      delete n[name];
      return n;
    });
  }, []);

  const validateForm = useCallback(() => {
    const errors: Record<string, string> = {};
    userCredentialFields.forEach((field) => {
      const value = formData[field.name];
      if (field.required && (value === undefined || value === null || String(value).trim() === '')) {
        errors[field.name] = t('agentBuilder.fieldRequired', { field: field.displayName });
      }
    });
    setFormErrors(errors);
    return Object.keys(errors).length === 0;
  }, [userCredentialFields, formData, t]);

  const verifyOAuthComplete = useCallback(async (): Promise<boolean> => {
    try {
      const row = await ToolsetsApi.findAgentToolsetByInstanceId(agentKey, instanceId);
      return Boolean(row?.isAuthenticated);
    } catch {
      return false;
    }
  }, [agentKey, instanceId]);

  const onOAuthVerified = useCallback(() => {
    setIsAuthenticated(true);
    startTransition(() => {
      onClose();
    });
    void Promise.resolve(onSuccess()).catch(() => {
      /* extra refresh failed; parent onClose already triggers a refresh */
    });
  }, [onClose, onSuccess]);

  const onOAuthIncomplete = useCallback(() => {
    setError(t('agentBuilder.oauthSignInIncomplete'));
  }, [t]);

  const { authenticating, authenticatingRef, beginOAuth, cancelForUserDismissal } = useToolsetOauthPopupFlow({
    t,
    verifyAuthenticated: verifyOAuthComplete,
    onVerified: onOAuthVerified,
    onNotify,
    onIncomplete: onOAuthIncomplete,
    onOAuthPopupError: (msg) => setError(msg),
  });

  const dismissLocked = saving || deleting;

  const requestDismiss = useCallback(() => {
    if (dismissLocked) return;
    if (authenticatingRef.current) {
      cancelForUserDismissal();
    }
    onClose();
  }, [authenticatingRef, cancelForUserDismissal, dismissLocked, onClose]);

  const handleSaveCredentials = async () => {
    setSaveAttempted(true);
    if (!validateForm()) {
      setError(t('agentBuilder.fillRequiredFields'));
      return;
    }
    try {
      setSaving(true);
      setError(null);
      const safeAuthPayload = Object.fromEntries(
        Object.entries(formData).filter(([k]) => !isOrgOAuthAppCredentialFieldName(k))
      );
      if (isAuthenticated) {
        await ToolsetsApi.updateAgentToolsetCredentials(agentKey, instanceId, safeAuthPayload);
      } else {
        await ToolsetsApi.authenticateAgentToolset(agentKey, instanceId, safeAuthPayload);
      }
      setIsAuthenticated(true);
      onNotify?.(t('agentBuilder.toolsetAuthUpdated'));
      onClose();
    } catch (e) {
      setError(apiErrorDetail(e));
    } finally {
      setSaving(false);
    }
  };

  const handleOAuthAuthenticate = async () => {
    setError(null);
    await beginOAuth(
      'oauth_agent_toolset',
      async () => {
        const result = await ToolsetsApi.getAgentToolsetOAuthUrl(
          agentKey,
          instanceId,
          browserOAuthBaseUrl()
        );
        if (!result.success || !result.authorizationUrl) {
          throw new Error(t('agentBuilder.oauthUrlFailed'));
        }
        return result.authorizationUrl;
      },
      {
        onTimeout: () => setError(t('agentBuilder.authTimeout')),
        onOpenError: (e) => setError(apiErrorDetail(e)),
      }
    );
  };

  const handleRemoveConfirmed = async () => {
    setRemoveConfirmOpen(false);
    try {
      setDeleting(true);
      setError(null);
      if (isOAuthType(authType)) {
        await ToolsetsApi.reauthenticateAgentToolset(agentKey, instanceId);
      } else {
        await ToolsetsApi.removeAgentToolsetCredentials(agentKey, instanceId);
      }
      setIsAuthenticated(false);
      onNotify?.(t('agentBuilder.toolsetAuthUpdated'));
      onClose();
    } catch (e) {
      setError(apiErrorDetail(e));
    } finally {
      setDeleting(false);
    }
  };

  const busy = saving || authenticating || deleting;
  const oauthDisconnectFlow = isOAuthType(authType);

  const showFooterPrimaryCluster =
    !schemaLoading &&
    (isOAuthType(authType) || (isCredentialAuthType(authType) && userCredentialFields.length > 0));

  const handleMainOpenChange = (open: boolean) => {
    if (!open && !dismissLocked) requestDismiss();
  };

  return (
    <>
      <AppDialog
        open
        onOpenChange={handleMainOpenChange}
        busy={dismissLocked}
        closeButton
        title={t('agentBuilder.toolsetCredentialsTitle')}
        description={t('agentBuilder.toolsetCredentialsDesc')}
        footer={
          <CredentialsActions
            authenticated={isAuthenticated}
            oauth={oauthDisconnectFlow}
            hasPrimary={showFooterPrimaryCluster}
            saving={saving}
            authenticating={authenticating}
            busy={busy}
            closeDisabled={dismissLocked}
            onSave={() => void handleSaveCredentials()}
            onConnect={() => void handleOAuthAuthenticate()}
            onRemove={() => setRemoveConfirmOpen(true)}
            onClose={requestDismiss}
          />
        }
      >
        <Flex direction="column" gap="4">
          <CredentialsSubject
            mark={
              iconPath && !iconBroken ? (
                <IconTile size="lg">
                  <img
                    src={iconPath}
                    alt=""
                    width={28}
                    height={28}
                    style={{ objectFit: 'contain' }}
                    onError={() => setIconBroken(true)}
                  />
                </IconTile>
              ) : (
                <IconTile size="lg" icon="extension" />
              )
            }
            name={displayName}
            subtitle={subtitle}
            badges={[formatAuthTypeName(authType), t('agentBuilder.toolsetCredentialsBadge')]}
          />

          <Notice icon="smart_toy">{t('agentBuilder.agentCredentialScopeCallout')}</Notice>
          <Notice tone="warning">{t('agentBuilder.agentCredentialPersonalSignInWarning')}</Notice>

          {schemaLoading ? (
            <ToolsetCredentialsSkeleton label={t('agentBuilder.loadingSchema')} authType={authType} />
          ) : (
            <>
              {toolset.description ? (
                <Text size="2" style={{ color: 'var(--text-secondary)' }}>
                  {toolset.description}
                </Text>
              ) : null}
              {error ? (
                <Notice tone="danger" role="alert">
                  {error}
                </Notice>
              ) : null}
              {isNoneAuthType(authType) ? <Text size="2">{t('agentBuilder.noCredentialsRequired')}</Text> : null}
              {isOAuthType(authType) ? (
                <Notice tone={isAuthenticated ? 'success' : 'info'} icon={isAuthenticated ? 'verified_user' : 'link'}>
                  {isAuthenticated ? t('agentBuilder.oauthConnectedDesc') : t('agentBuilder.oauthPendingDesc')}
                </Notice>
              ) : null}
              {isCredentialAuthType(authType) && userCredentialFields.length > 0 ? (
                <>
                  <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
                    {t('agentBuilder.agentCredentialsFieldsHeading')}
                  </Text>
                  {userCredentialFields.map((field) => (
                    <SchemaFormField
                      key={field.name}
                      field={field}
                      value={formData[field.name]}
                      onChange={setField}
                      error={saveAttempted ? formErrors[field.name] : undefined}
                      disabled={busy}
                    />
                  ))}
                  {isAuthenticated ? <Notice tone="success">{t('agentBuilder.credentialUpdateHint')}</Notice> : null}
                </>
              ) : null}
              {isCredentialAuthType(authType) && userCredentialFields.length === 0 ? (
                <Notice tone="warning">{t('agentBuilder.noCredentialFields')}</Notice>
              ) : null}
              <CredentialsTools names={tools.map((tool) => tool.name)} />
            </>
          )}
        </Flex>
      </AppDialog>

      <ConfirmationDialog
        open={removeConfirmOpen}
        onOpenChange={setRemoveConfirmOpen}
        title={
          oauthDisconnectFlow
            ? t('agentBuilder.disconnectOAuthTitle', { name: displayName })
            : t('agentBuilder.removeCredentialsTitle')
        }
        message={
          oauthDisconnectFlow
            ? t('agentBuilder.disconnectOAuthDesc', { name: displayName })
            : t('agentBuilder.removeCredentialsDesc', { name: displayName })
        }
        confirmLabel={oauthDisconnectFlow ? t('agentBuilder.disconnectOAuth') : t('agentBuilder.remove')}
        confirmLoadingLabel={oauthDisconnectFlow ? t('agentBuilder.disconnectOAuthProgress') : t('agentBuilder.removing')}
        isLoading={deleting}
        onConfirm={() => void handleRemoveConfirmed()}
      />
    </>
  );
}
