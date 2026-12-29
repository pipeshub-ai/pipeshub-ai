'use client';

import React, { useContext, useEffect, useMemo, useRef } from 'react';
import { Flex, Text, Select, Box, Separator } from '@radix-ui/themes';
import { Card } from '@/app/components/ui/card';
import { Notice } from '@/app/components/ui/notice';
import { SchemaFormField } from '../schema-form-field';
import { useConnectorsStore } from '../../store';
import {
  isNoneAuthType,
  isOAuthType,
  shouldRenderOAuthAuthSchemaField,
  resolveOAuthFieldVisibility,
  snapshotOAuthCredentialFieldValues,
} from '../../utils/auth-helpers';
import { DocumentationSection } from './documentation-section';
import { ConnectionCheckError, EgressIpNotice } from './connection-check';
import { OAuthAppSelector } from '@/config';
import { resolveAuthFields, formatAuthTypeName } from './helpers';
import { CopyField } from '@/app/(main)/workspace/components/copy-field';
import { SettingsSection } from '@/app/(main)/workspace/components/settings-section';
import { ConnectorInfoNotice } from '../connector-info-notice';
import { WORKSPACE_DRAWER_POPPER_Z_INDEX, WorkspaceRightPanelBodyPortalContext } from '@/app/(main)/workspace/components/workspace-right-panel';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import { useFrontendPublicUrl } from '@/lib/hooks/use-frontend-public-url';
import { joinRedirectUri } from '@/lib/api/frontend-public-url';
import { ConnectorsApi } from '../../api';
import { FormField, LabeledTextField } from '@/app/(main)/workspace/components/form-field';
import { whenPressEnds } from '@/app/(main)/workspace/components/use-form-validation';
import {
  nestedConfigFromOAuthRegistrationDoc,
  readAuthValueFromFlatRecord,
  readRegistrationValueForAuthField,
} from '../../utils/oauth-registration-values';
import { getConnectorInfoText, getConnectorDocumentationUrl } from '../../utils/connector-metadata';
import { getPersonalConnectorRedirectType } from '../../utils/admin-access-helpers';
import { useTranslation } from 'react-i18next';
import { useCanEditLinkedOAuthApp, useCanEnterOAuthClient } from './use-can-enter-oauth-client';

export function AuthenticateTab() {
  const panelBodyPortal = useContext(WorkspaceRightPanelBodyPortalContext);
  const isAdmin = useUserStore(selectIsAdmin);
  const mayEnterOAuthClient = useCanEnterOAuthClient();
  const mayEditLinkedOAuthApp = useCanEditLinkedOAuthApp();
  const revealedOAuthAppId = useConnectorsStore((s) => s.revealedOAuthAppId);
  const isProfileInitialized = useUserStore(selectIsProfileInitialized);
  const frontendPublicUrl = useFrontendPublicUrl();
  const {
    connectorSchema,
    panelConnector,
    panelConnectorId,
    connectorConfig,
    registryConnectors,
    selectedAuthType,
    isAuthTypeImmutable: _isAuthTypeImmutable,
    formData,
    formErrors,
    conditionalDisplay,
    instanceName,
    instanceNameError,
    setAuthFormValue,
    setInstanceName,
    setInstanceNameError,
    setSelectedAuthType,
    oauthCredentialBaselineTick,
    connectionCheck,
  } = useConnectorsStore();

  const { t } = useTranslation();

  const disableCredentialEditWhenLinked = useConnectorsStore(
    (s) => s.disableCredentialEditWhenLinked
  );

  const isCreateMode = !panelConnectorId;
  const connectorTypeName =
    registryConnectors.find((connector) => connector.type === panelConnector?.type)?.name ??
    panelConnector?.name ??
    '';

  const connectorInfoText = useMemo(() => {
    const ty = panelConnector?.type;
    if (!ty) return null;
    const fromRegistry = registryConnectors.find((c) => c.type === ty);
    return getConnectorInfoText(fromRegistry ?? panelConnector);
  }, [registryConnectors, panelConnector]);

  const personalConnectorType = useMemo(() => {
    const ty = panelConnector?.type;
    if (!ty) return null;
    const fromRegistry = registryConnectors.find((c) => c.type === ty);
    return getPersonalConnectorRedirectType(fromRegistry ?? panelConnector);
  }, [registryConnectors, panelConnector]);

  const currentSchemaFields = useMemo(
    () => resolveAuthFields(connectorSchema?.auth, selectedAuthType),
    [connectorSchema, selectedAuthType]
  );
  const { linkedOAuthAppId, oauthFieldVisibility } = useMemo(
    () => resolveOAuthFieldVisibility(
        formData.auth,
        connectorConfig,
        isCreateMode,
        { mayEditLinkedOAuthApp, mayEnterOAuthClient },
        disableCredentialEditWhenLinked
      ),
    [formData.auth, connectorConfig, isCreateMode, mayEditLinkedOAuthApp, mayEnterOAuthClient, disableCredentialEditWhenLinked]
  );

  const authFieldsForForm = useMemo(() => {
    if (selectedAuthType !== 'OAUTH') return currentSchemaFields;
    return currentSchemaFields.filter((f) => f.name !== 'oauthConfigId');
  }, [currentSchemaFields, selectedAuthType]);

  const visibleAuthFields = useMemo(() => {
    return authFieldsForForm.filter((field) => {
      if (selectedAuthType === 'OAUTH') {
        if (!shouldRenderOAuthAuthSchemaField(field.name, oauthFieldVisibility)) {
          return false;
        }
      }
      if (conditionalDisplay[field.name] !== undefined) {
        return conditionalDisplay[field.name];
      }
      return true;
    });
  }, [authFieldsForForm, selectedAuthType, oauthFieldVisibility, conditionalDisplay]);

  const oauthCredentialFieldNames = useMemo(() => {
    const auth = connectorSchema?.auth;
    if (selectedAuthType !== 'OAUTH' || !auth) return [];
    return resolveAuthFields(auth, 'OAUTH')
      .map((f) => f.name)
      .filter((n) => n !== 'oauthConfigId');
  }, [connectorSchema, selectedAuthType]);

  const oauthCredentialHydratedKeyRef = useRef<string | null>(null);
  const oauthBaselineTickSeenRef = useRef(oauthCredentialBaselineTick);

  useEffect(() => {
    if (oauthCredentialBaselineTick !== oauthBaselineTickSeenRef.current) {
      oauthCredentialHydratedKeyRef.current = null;
      oauthBaselineTickSeenRef.current = oauthCredentialBaselineTick;
    }

    const connectorType = panelConnector?.type;
    if (
      !connectorType ||
      isCreateMode ||
      selectedAuthType !== 'OAUTH' ||
      !linkedOAuthAppId ||
      !panelConnectorId
    ) {
      oauthCredentialHydratedKeyRef.current = null;
      useConnectorsStore.getState().setOAuthCredentialBaseline(null);
      return;
    }

    if (disableCredentialEditWhenLinked) {
      oauthCredentialHydratedKeyRef.current = null;
      useConnectorsStore.getState().setOAuthCredentialBaseline(null);
      return;
    }

    const key = `${panelConnectorId}:${linkedOAuthAppId}`;
    if (oauthCredentialHydratedKeyRef.current === key) return;
    if (!oauthCredentialFieldNames.length) {
      oauthCredentialHydratedKeyRef.current = key;
      const auth = useConnectorsStore.getState().formData.auth;
      useConnectorsStore.getState().setOAuthCredentialBaseline({
        key,
        values: snapshotOAuthCredentialFieldValues(auth, oauthCredentialFieldNames),
      });
      return;
    }

    let cancelled = false;

    const fillEmptyFromSources = (nestedRegistration: Record<string, unknown>) => {
      const cfgAuth = useConnectorsStore.getState().connectorConfig?.config?.auth as
        | Record<string, unknown>
        | undefined;
      const setVal = useConnectorsStore.getState().setAuthFormValue;
      for (const name of oauthCredentialFieldNames) {
        const cur = useConnectorsStore.getState().formData.auth[name];
        const empty =
          cur === undefined ||
          cur === null ||
          (typeof cur === 'string' && String(cur).trim() === '');
        if (!empty) continue;
        const fromConfig = readAuthValueFromFlatRecord(cfgAuth, name);
        if (fromConfig) {
          setVal(name, fromConfig);
          continue;
        }
        const fromReg = readRegistrationValueForAuthField(nestedRegistration, name);
        if (fromReg) setVal(name, fromReg);
      }
    };

    void (async () => {
      let nested: Record<string, unknown> = {};
      try {
        const full = (await ConnectorsApi.getOAuthConfig(
          connectorType,
          linkedOAuthAppId
        )) as Record<string, unknown>;
        if (!cancelled && full && typeof full === 'object') {
          nested = nestedConfigFromOAuthRegistrationDoc(full);
        }
      } catch {
        /* list fallback */
      }

      if (!cancelled && Object.keys(nested).length === 0) {
        try {
          const res = await ConnectorsApi.listOAuthConfigs(connectorType, 1, 200);
          const apps = (res.oauthConfigs ?? []) as { _id: string; config?: Record<string, unknown> }[];
          const app = apps.find((a) => a._id === linkedOAuthAppId);
          if (app?.config && typeof app.config === 'object') {
            nested = app.config;
          }
        } catch {
          /* ignore */
        }
      }

      if (cancelled) return;
      fillEmptyFromSources(nested);
      oauthCredentialHydratedKeyRef.current = key;
      const auth = useConnectorsStore.getState().formData.auth;
      useConnectorsStore.getState().setOAuthCredentialBaseline({
        key,
        values: snapshotOAuthCredentialFieldValues(auth, oauthCredentialFieldNames),
      });
    })();

    return () => {
      cancelled = true;
    };
  }, [
    isCreateMode,
    selectedAuthType,
    linkedOAuthAppId,
    panelConnectorId,
    panelConnector?.type,
    oauthCredentialFieldNames,
    oauthCredentialBaselineTick,
    disableCredentialEditWhenLinked,
  ]);

  // Above the early return below: hooks must run on every render, including while the drawer is closing.
  const emailVisibilityDocUrl = useMemo(() => {
    if (!panelConnector || (panelConnector.type !== 'Confluence' && panelConnector.type !== 'Jira')) {
      return null;
    }
    const fromRegistry = registryConnectors.find((c) => c.type === panelConnector.type);
    const baseUrl = getConnectorDocumentationUrl(
      fromRegistry ?? panelConnector,
      connectorSchema?.documentationLinks ?? []
    );
    if (!baseUrl) return null;
    return `${baseUrl}#prerequisite-email-visibility`;
  }, [panelConnector, registryConnectors, connectorSchema?.documentationLinks]);

  if (!connectorSchema || !panelConnector) {
    return null;
  }

  const authConfig = connectorSchema.auth;
  const supportedAuthTypes = authConfig?.supportedAuthTypes ?? [];
  const showAuthTypeSelector = isCreateMode && supportedAuthTypes.length > 1;

  const isCheckingConnection = connectionCheck.status === 'checking';
  // Locked while a check runs, so what gets saved is what was tested.
  const authFieldsDisabled =
    // A person may change the OAuth client of their own personal connector: it is their own app.
    (isProfileInitialized &&
      !isCreateMode &&
      (selectedAuthType === 'OAUTH' ? mayEnterOAuthClient === false : isAdmin === false)) ||
    isCheckingConnection;

  const redirectPath =
    (authConfig?.schemas?.[selectedAuthType] as { redirectUri?: string } | undefined)?.redirectUri ||
    (authConfig as { redirectUri?: string } | undefined)?.redirectUri;
  const displayRedirect =
    (authConfig?.schemas?.[selectedAuthType] as { displayRedirectUri?: boolean } | undefined)
      ?.displayRedirectUri ?? authConfig?.displayRedirectUri;
  const callbackUrl =
    redirectPath && frontendPublicUrl ? joinRedirectUri(frontendPublicUrl, redirectPath) : null;

  const docLinks = connectorSchema.documentationLinks ?? [];

  const showOAuthConnectionCard =
    isOAuthType(selectedAuthType) &&
    (selectedAuthType === 'OAUTH' || (Boolean(callbackUrl) && displayRedirect !== false));

  const mergeOAuthCredentialSurface = showOAuthConnectionCard && visibleAuthFields.length > 0;

  const oauthConnectionCardInner = (
    <>
      {callbackUrl && displayRedirect !== false && (
        <Flex direction="column" gap="2" style={{ width: '100%', minWidth: 0 }}>
          <Flex direction="column" gap="1">
            <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
              {t('workspace.connectors.authTab.redirectCallbackUrlLabel')}
            </Text>
            <Text size="1" style={{ color: 'var(--text-secondary)', lineHeight: 1.55 }}>
              {t('workspace.connectors.authTab.redirectUrlDescription')}
            </Text>
          </Flex>
          <CopyField
            value={callbackUrl}
            aria-label={t('workspace.connectors.authTab.redirectCallbackUrlLabel')}
            copyLabel={t('workspace.connectors.authTab.copyRedirectCallbackUrl')}
          />
        </Flex>
      )}

      {callbackUrl && displayRedirect !== false && selectedAuthType === 'OAUTH' ? (
        <Separator size="4" />
      ) : null}

      {selectedAuthType === 'OAUTH' && (
        <>
          <OAuthAppSelector />
          <Text size="1" style={{ color: 'var(--text-secondary)', lineHeight: 1.55 }}>
            {isCreateMode
              ? mayEnterOAuthClient === true
                ? t('workspace.connectors.authTab.oauthCreateHelperAdmin')
                : t('workspace.connectors.authTab.oauthCreateHelperNonAdmin')
              : mayEnterOAuthClient === true
                ? t('workspace.connectors.authTab.oauthEditHelperAdmin')
                : t('workspace.connectors.authTab.oauthEditHelperNonAdmin')}
          </Text>
        </>
      )}

      {selectedAuthType !== 'OAUTH' && callbackUrl && displayRedirect !== false && (
        <Text size="1" style={{ color: 'var(--text-secondary)', lineHeight: 1.55 }}>
          {t('workspace.connectors.authTab.redirectUrlHelperNonOauth')}
        </Text>
      )}
    </>
  );

  const credentialsSubtext = (() => {
    if (isOAuthType(selectedAuthType) && isProfileInitialized) {
      if (mayEnterOAuthClient === true) {
        return t('workspace.connectors.authTab.oauthCredentialsSubtextAdmin', {
          name: panelConnector.name,
        });
      }
      if (mayEnterOAuthClient === false || mayEnterOAuthClient === null) {
        return t('workspace.connectors.authTab.oauthCredentialsSubtextNonAdmin');
      }
    }
    return t('workspace.connectors.authTab.credentialsSubtext', { name: panelConnector.name });
  })();

  const authCredentialBlockInner =
    visibleAuthFields.length === 0 ? null : (
      <>
        <Flex direction="column" gap="1">
          <Text size="3" weight="medium" style={{ color: 'var(--text-primary)' }}>
            {t('workspace.connectors.authTab.credentialsHeading', {
              name: formatAuthTypeName(selectedAuthType),
            })}
          </Text>
          <Text size="1" style={{ color: 'var(--text-secondary)', lineHeight: 1.55 }}>
            {credentialsSubtext}
          </Text>
        </Flex>

        {connectorSchema.supportsConnectionCheck && (
          <EgressIpNotice connectorName={connectorTypeName} />
        )}

        <Flex direction="column" gap="5">
          {visibleAuthFields.map((field) => (
            <SchemaFormField
              key={field.name}
              field={field}
              value={formData.auth[field.name]}
              onChange={setAuthFormValue}
              error={formErrors[field.name]}
              disabled={authFieldsDisabled}
              revealed={Boolean(linkedOAuthAppId) && revealedOAuthAppId === linkedOAuthAppId}
            />
          ))}
        </Flex>
      </>
    );

  return (
    <Flex direction="column" gap="6" style={{ padding: 'var(--space-1) 0' }}>
      {connectorInfoText ? (
        <ConnectorInfoNotice
          text={connectorInfoText}
          emailVisibilityDocUrl={emailVisibilityDocUrl}
          personalConnectorType={personalConnectorType}
        />
      ) : null}

      {docLinks.length > 0 && (
        <DocumentationSection links={docLinks} connectorType={panelConnector.type} />
      )}

      {isCreateMode && connectorSchema && (
        <Box data-ph-connector-instance-name>
          <FormField
            label={t('workspace.actions.instanceName')}
            required
            error={instanceNameError ?? undefined}
          >
            <LabeledTextField
              data-ph-connector-instance-name
              value={instanceName}
              disabled={isCheckingConnection}
              onChange={(e) => setInstanceName(e.target.value)}
              onBlur={() => {
                if (!instanceName.trim()) {
                  // Shown once the press that left the field is over, so the press still lands.
                  whenPressEnds(() => setInstanceNameError(t('workspace.actions.errors.instanceNameRequired')));
                }
              }}
              placeholder={t('workspace.connectors.authTab.instanceNamePlaceholder', { name: connectorTypeName })}
            />
          </FormField>
        </Box>
      )}

      {showAuthTypeSelector && (
        <SettingsSection
          title="Authentication method"
          description={`Choose how this connector instance will authenticate to ${panelConnector.name}.`}
        >
          <Select.Root
            value={supportedAuthTypes.includes(selectedAuthType) ? selectedAuthType : undefined}
            onValueChange={setSelectedAuthType}
            disabled={isCheckingConnection}
          >
            <Select.Trigger
              aria-label="Authentication method"
              placeholder={t('workspace.connectors.authTab.methodPlaceholder')}
            />
            <Select.Content
              position="popper"
              style={{ zIndex: WORKSPACE_DRAWER_POPPER_Z_INDEX }}
              container={panelBodyPortal ?? undefined}
            >
              {supportedAuthTypes.map((type) => (
                <Select.Item key={type} value={type}>
                  {formatAuthTypeName(type)}
                </Select.Item>
              ))}
            </Select.Content>
          </Select.Root>
        </SettingsSection>
      )}

      {mergeOAuthCredentialSurface ? (
        <Card surface="subtle">
          <Flex direction="column" gap="4">
            {oauthConnectionCardInner}
            <Separator size="4" />
            {authCredentialBlockInner}
          </Flex>
        </Card>
      ) : (
        <>
          {showOAuthConnectionCard && (
            <Card surface="subtle">
              <Flex direction="column" gap="4">
                {oauthConnectionCardInner}
              </Flex>
            </Card>
          )}

          {visibleAuthFields.length > 0 &&
            (isOAuthType(selectedAuthType) ? (
              <Card surface="subtle">
                <Flex direction="column" gap="4">
                  {authCredentialBlockInner}
                </Flex>
              </Card>
            ) : (
              <Flex direction="column" gap="5">
                {authCredentialBlockInner}
              </Flex>
            ))}
        </>
      )}

      {connectionCheck.status === 'failed' && connectionCheck.message && (
        <ConnectionCheckError connectorName={connectorTypeName} message={connectionCheck.message} />
      )}

      {isNoneAuthType(selectedAuthType) && (
        <Notice tone="success">{t('workspace.connectors.authTab.noAuthRequired')}</Notice>
      )}
    </Flex>
  );
}
