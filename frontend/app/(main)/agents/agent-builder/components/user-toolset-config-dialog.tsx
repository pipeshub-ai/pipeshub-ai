'use client';

import React, { startTransition, useCallback, useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { IconTile } from '@/app/components/ui/icon-tile';
import { Notice } from '@/app/components/ui/notice';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';
import { ToolsetCredentialsSkeleton } from '@/app/(main)/workspace/connectors/components/setup-form-skeletons';
import { ConnectorIcon } from '@/app/components/ui';
import { SchemaFormField } from '@/app/(main)/workspace/connectors/components/schema-form-field';
import type { AuthSchemaField } from '@/app/(main)/workspace/connectors/types';
import {
  isNoneAuthType,
  isOAuthType,
  isCredentialAuthType,
} from '@/app/(main)/workspace/connectors/utils/auth-helpers';
import { formatAuthTypeName } from '@/app/(main)/workspace/connectors/components/authenticate-tab/helpers';
import { ToolsetsApi, type BuilderSidebarToolset } from '@/app/(main)/toolsets/api';
import {
  apiErrorDetail,
  authFieldsForType,
  getToolsetAuthConfigFromSchema,
  isOrgOAuthAppCredentialFieldName,
} from './toolset-agent-auth-helpers';
import { CredentialsActions, CredentialsSubject } from './credentials-dialog-parts';
import { useToolsetOauthPopupFlow } from '../hooks/use-toolset-oauth-popup-flow';
import {
  useWorkspaceDrawerNestedModalHost,
  useWorkspaceRightPanelBodyRefresh,
  WORKSPACE_DRAWER_POPPER_Z_INDEX,
} from '@/app/(main)/workspace/components/workspace-right-panel';
import { browserOAuthBaseUrl } from '@/lib/api/frontend-public-url';

export interface UserToolsetConfigDialogProps {
  /** False while it closes, kept mounted so it closes with its animation. Default true. */
  open?: boolean;
  toolset: BuilderSidebarToolset;
  instanceId: string;
  onClose: () => void;
  /** Refresh toolsets / follow-up work; must not block closing the dialog. */
  onSuccess: () => void | Promise<void>;
  onNotify?: (message: string) => void;
  /** When true, renders body only (no modal shell) for use inside e.g. `WorkspaceRightPanel`. */
  embedded?: boolean;
}

/**
 * User-scoped toolset auth (workspace “my toolsets”): OAuth popup + verify, non-OAuth fields,
 * and remove credentials (OAuth uses reauthenticate; non-OAuth uses DELETE credentials).
 */
export function UserToolsetConfigDialog({
  toolset,
  instanceId,
  onClose,
  onSuccess,
  onNotify,
  embedded = false,
  open = true,
}: UserToolsetConfigDialogProps) {
  const { t } = useTranslation();
  const authType = (toolset.authType || 'NONE').toUpperCase();
  const productName =
    toolset.displayName || toolset.name || t('agentBuilder.toolsetDefaultName');
  const instanceLabel = (toolset.instanceName ?? '').trim();
  const displayName = instanceLabel || productName;
  const subtitle =
    instanceLabel && productName && instanceLabel !== productName ? productName : null;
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

  const nestedModalHost = useWorkspaceDrawerNestedModalHost(embedded);
  const drawerBodyRefresh = useWorkspaceRightPanelBodyRefresh();

  useEffect(() => {
    setIsAuthenticated(toolset.isAuthenticated ?? false);
  }, [toolset.isAuthenticated]);

  const authConfig = useMemo(() => getToolsetAuthConfigFromSchema(schemaRaw), [schemaRaw]);

  const manageFields: AuthSchemaField[] = useMemo(
    () => authFieldsForType(authConfig, authType),
    [authConfig, authType]
  );

  /** End users must never see org OAuth app secrets (client id / secret), even if mis-tagged in schema. */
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
    if (Object.keys(errors).length > 0) {
      requestAnimationFrame(() => {
        const first = Object.keys(errors)[0];
        document
          .querySelector(`[data-ph-field="${first}"]`)
          ?.scrollIntoView({ behavior: 'smooth', block: 'center' });
      });
    }
    return Object.keys(errors).length === 0;
  }, [userCredentialFields, formData, t]);

  const verifyOAuthComplete = useCallback(async (): Promise<boolean> => {
    try {
      const row = await ToolsetsApi.findMyToolsetByInstanceId(instanceId);
      return Boolean(row?.isAuthenticated);
    } catch {
      return false;
    }
  }, [instanceId]);

  const onOAuthVerified = useCallback(() => {
    setIsAuthenticated(true);
    if (embedded) {
      drawerBodyRefresh.requestRefresh();
    }
    // Close immediately: parent `onClose` already refreshes the list. Do not wait on
    // `onSuccess` — a slow or stuck `refreshToolsets` would leave this dialog open forever.
    startTransition(() => {
      onClose();
    });
    void Promise.resolve(onSuccess()).catch(() => {
      /* extra refresh failed; list was already updated from onClose where applicable */
    });
  }, [drawerBodyRefresh, embedded, onClose, onSuccess]);

  const onOAuthIncomplete = useCallback(() => {
    setError(t('agentBuilder.oauthSignInIncomplete'));
  }, [t]);

  const { authenticating, authenticatingRef, beginOAuth, cancelForUserDismissal, stopOAuthUi } =
    useToolsetOauthPopupFlow({
      t,
      verifyAuthenticated: verifyOAuthComplete,
      onVerified: onOAuthVerified,
      onNotify,
      onIncomplete: onOAuthIncomplete,
      onOAuthPopupError: (msg) => setError(msg),
    });

  useEffect(() => {
    if (!embedded) return;
    return () => {
      stopOAuthUi();
    };
  }, [embedded, stopOAuthUi]);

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
    setError(null);
    if (!validateForm()) {
      return;
    }
    try {
      setSaving(true);
      setError(null);
      const safeAuthPayload = Object.fromEntries(
        Object.entries(formData).filter(([k]) => !isOrgOAuthAppCredentialFieldName(k))
      );
      if (isAuthenticated) {
        await ToolsetsApi.updateMyToolsetCredentials(instanceId, safeAuthPayload);
      } else {
        await ToolsetsApi.authenticateMyToolsetInstance(instanceId, safeAuthPayload);
      }
      setIsAuthenticated(true);
      onNotify?.(t('agentBuilder.toolsetAuthUpdated'));
      onSuccess();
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
      'oauth_user_toolset',
      async () => {
        const result = await ToolsetsApi.getInstanceOAuthAuthorizationUrl(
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
        await ToolsetsApi.reauthenticateMyToolsetInstance(instanceId);
      } else {
        await ToolsetsApi.removeMyToolsetCredentials(instanceId);
      }
      setIsAuthenticated(false);
      onNotify?.(t('agentBuilder.toolsetAuthUpdated'));
      onSuccess();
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

  const actions = (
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
  );

  const body = (
    <Flex direction="column" gap="4">
      <CredentialsSubject
        mark={
          <IconTile size="lg">
            <ConnectorIcon type={toolset.toolsetType || toolset.name} size={28} />
          </IconTile>
        }
        name={displayName}
        subtitle={subtitle}
        badges={[...(toolset.category ? [toolset.category] : []), formatAuthTypeName(authType)]}
      />

      {embedded ? (
        <Text as="p" size="2" style={{ color: 'var(--text-secondary)' }}>
          {t('agentBuilder.userToolsetDesc')}
        </Text>
      ) : null}

      {schemaLoading ? (
        <ToolsetCredentialsSkeleton label={t('agentBuilder.loadingSchema')} authType={authType} />
      ) : (
        <>
          {error ? (
            <Notice tone="danger" role="alert">
              {error}
            </Notice>
          ) : null}
          {isNoneAuthType(authType) ? <Text size="2">{t('agentBuilder.noCredentialsRequired')}</Text> : null}
          {isOAuthType(authType) ? (
            <Notice tone={isAuthenticated ? 'success' : 'info'} icon={isAuthenticated ? 'verified_user' : 'link'}>
              {isAuthenticated ? t('agentBuilder.userToolsetOAuthConnected') : t('agentBuilder.userToolsetOAuthPending')}
            </Notice>
          ) : null}
          {isCredentialAuthType(authType) && userCredentialFields.length > 0 ? (
            <>
              <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
                {t('agentBuilder.userCredentialsFieldsHeading')}
              </Text>
              {userCredentialFields.map((field) => (
                <SchemaFormField
                  key={field.name}
                  field={field}
                  value={formData[field.name]}
                  onChange={setField}
                  error={saveAttempted ? formErrors[field.name] : undefined}
                  disabled={busy}
                  selectPortalZIndex={embedded ? WORKSPACE_DRAWER_POPPER_Z_INDEX : undefined}
                />
              ))}
              {isAuthenticated ? <Notice tone="success">{t('agentBuilder.userCredentialUpdateHint')}</Notice> : null}
            </>
          ) : null}
          {isCredentialAuthType(authType) && userCredentialFields.length === 0 ? (
            <Notice tone="warning">{t('agentBuilder.noCredentialFields')}</Notice>
          ) : null}
        </>
      )}
    </Flex>
  );

  return (
    <>
      {embedded ? (
        <>
          {body}
          <Flex gap="2" justify="end" align="center" wrap="wrap" mt="5">
            {actions}
          </Flex>
        </>
      ) : (
        <AppDialog
          open={open}
          onOpenChange={handleMainOpenChange}
          busy={dismissLocked}
          closeButton
          title={t('agentBuilder.userToolsetConfigureTitle')}
          description={t('agentBuilder.userToolsetDesc')}
          footer={actions}
        >
          {body}
        </AppDialog>
      )}

      <ConfirmationDialog
        open={removeConfirmOpen && (!embedded || Boolean(nestedModalHost))}
        onOpenChange={setRemoveConfirmOpen}
        title={
          oauthDisconnectFlow
            ? t('agentBuilder.disconnectOAuthTitle', { name: displayName })
            : t('agentBuilder.removeCredentialsTitle')
        }
        message={
          oauthDisconnectFlow
            ? t('agentBuilder.userToolsetDisconnectOAuthDesc', { name: displayName })
            : t('agentBuilder.userToolsetRemoveDesc', { name: displayName })
        }
        confirmLabel={oauthDisconnectFlow ? t('agentBuilder.disconnectOAuth') : t('agentBuilder.remove')}
        confirmLoadingLabel={oauthDisconnectFlow ? t('agentBuilder.disconnectOAuthProgress') : t('agentBuilder.removing')}
        isLoading={deleting}
        onConfirm={() => void handleRemoveConfirmed()}
        container={embedded ? nestedModalHost : undefined}
      />
    </>
  );
}
