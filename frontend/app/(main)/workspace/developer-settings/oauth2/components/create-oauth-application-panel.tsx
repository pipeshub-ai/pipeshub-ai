'use client';

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Box, Checkbox, Flex, Tabs, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { Notice } from '@/app/components/ui/notice';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import {
  KnowledgeLimitChoice,
  isKnowledgeLimitValid,
  knowledgeLimitForApi,
  type KnowledgeLimitValue,
} from '@/app/components/knowledge-limit';
import { ClientCredentialsKnowledgeLimitField, clientCredentialsKnowledgeLimit } from '@/config';
import {
  CopyField,
  FormField,
  FormFieldTextArea,
  LabeledTextField,
  ScopePicker,
  WorkspaceRightPanel,
  useFormValidation,
} from '../../../components';
import { useToastStore } from '@/lib/store/toast-store';
import { useUserStore, selectRefreshedIsAdmin } from '@/lib/store/user-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { loadFailureText } from '@/app/(main)/workspace/components/load-failure-text';
import { Oauth2Api } from '../api';
import { ServiceAccountsApi } from '../../../service-accounts/api';
import type {
  OAuthGrantTypeValue,
  OAuthScopeItem,
} from '../types';
import {
  isValidHttpUrl,
  redirectUriProblemMessage,
} from '../redirect-uri-validation';
import { RedirectUrisField } from './redirect-uris-field';
import { AnimatedTabsList } from '@/app/components/ui/animated-tabs-list';

// ========================================
// Constants
// ========================================

const GRANT_OPTIONS: { value: OAuthGrantTypeValue; labelKey: string }[] = [
  {
    value: 'authorization_code',
    labelKey: 'workspace.oauth2.create.grantAuthorizationCode',
  },
  {
    value: 'refresh_token',
    labelKey: 'workspace.oauth2.create.grantRefreshToken',
  },
  {
    value: 'client_credentials',
    labelKey: 'workspace.oauth2.create.grantClientCredentials',
  },
];

type GeneralField =
  | 'name'
  | 'grants'
  | 'redirectUris'
  | 'serviceAccount'
  | 'homepageUrl'
  | 'privacyPolicyUrl'
  | 'termsUrl';
const GENERAL_FIELDS: readonly GeneralField[] = [
  'name',
  'grants',
  'redirectUris',
  'serviceAccount',
  'homepageUrl',
  'privacyPolicyUrl',
  'termsUrl',
];

// ========================================
// Helpers
// ========================================

function optionalUrlOrEmpty(s: string): string | undefined {
  const t = s.trim();
  if (!t) return undefined;
  return t;
}

// ========================================
// Props
// ========================================

export interface CreateOAuthApplicationPanelProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onCreated?: () => void;
  /** After create success, user can open Manage for the new app (Mongo id). */
  onOpenManage?: (applicationId: string) => void;
}

// ========================================
// Component
// ========================================

type CreateTab = 'general' | 'scopes' | 'granular';

/**
 * Ticked when the form opens: the least an MCP client needs to search and
 * chat, with or without an agent. Search needs semantic:write, not read: the
 * Python route it forwards to requires write. Scopes the instance does not
 * offer this user are dropped.
 */
export const DEFAULT_SELECTED_SCOPES = [
  'offline_access',
  'kb:read',
  'connector:read',
  'semantic:write',
  'conversation:chat',
  'agent:read',
  'agent:execute',
] as const;

function defaultScopeSelection(
  scopes: Record<string, OAuthScopeItem[]>
): Set<string> {
  const offered = new Set(
    Object.values(scopes).flatMap((items) => items.map((i) => i.name))
  );
  return new Set(DEFAULT_SELECTED_SCOPES.filter((name) => offered.has(name)));
}

export function CreateOAuthApplicationPanel({
  open,
  onOpenChange,
  onCreated,
  onOpenManage,
}: CreateOAuthApplicationPanelProps) {
  const { t } = useTranslation();
  const addToast = useToastStore((s) => s.addToast);
  // The server refuses a client_credentials app from anyone but an administrator,
  // and only they may list the service accounts it must name. Until the role is
  // known (null), treat the person as a member rather than offer a refusal.
  const isAdmin = useUserStore(selectRefreshedIsAdmin) === true;

  const [activeTab, setActiveTab] = useState<CreateTab>('general');
  const [knowledgeLimit, setKnowledgeLimit] = useState<KnowledgeLimitValue>(null);
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [grantTypes, setGrantTypes] = useState<Set<OAuthGrantTypeValue>>(
    () =>
      new Set<OAuthGrantTypeValue>(['authorization_code', 'refresh_token'])
  );
  const grantTypesRef = useRef(grantTypes);
  grantTypesRef.current = grantTypes;

  const [redirectUris, setRedirectUris] = useState<string[]>(['']);
  const [homepageUrl, setHomepageUrl] = useState('');
  const [privacyPolicyUrl, setPrivacyPolicyUrl] = useState('');
  const [termsUrl, setTermsUrl] = useState('');

  /**
   * The service account a client-credentials application acts as.
   *
   * Required for that grant, because its tokens carry no person. Without one
   * the application would act as whoever created it, which for an
   * administrator means administrator rights for as long as it exists.
   */
  const [serviceAccountId, setServiceAccountId] = useState<string>('');
  const [serviceAccounts, setServiceAccounts] = useState<
    { id: string; fullName: string; email: string }[] | null
  >(null);
  const [serviceAccountsError, setServiceAccountsError] = useState<string | null>(
    null
  );

  const [scopesByCategory, setScopesByCategory] = useState<Record<
    string,
    OAuthScopeItem[]
  > | null>(null);
  const [scopesLoading, setScopesLoading] = useState(false);
  const [scopesAttempt, setScopesAttempt] = useState(0);
  const [scopesError, setScopesError] = useState<string | null>(null);
  const [selectedScopes, setSelectedScopes] = useState<Set<string>>(
    () => new Set()
  );
  // Once per opening: the list reloads when `t` changes (a language switch),
  // and that must not undo the user's edits.
  const defaultsAppliedRef = useRef(false);

  const applyLoadedScopes = useCallback(
    (scopes: Record<string, OAuthScopeItem[]>) => {
      setScopesByCategory(scopes);
      if (defaultsAppliedRef.current) return;
      defaultsAppliedRef.current = true;
      setSelectedScopes(defaultScopeSelection(scopes));
    },
    []
  );

  const [isCreating, setIsCreating] = useState(false);

  const [createdCredentials, setCreatedCredentials] = useState<{
    applicationId: string;
    clientId: string;
    clientSecret: string | null;
  } | null>(null);

  const usesAuthorizationCode = grantTypes.has('authorization_code');

  const sortedCategories = useMemo(() => {
    if (!scopesByCategory) return [] as [string, OAuthScopeItem[]][];
    return Object.entries(scopesByCategory).sort(([a], [b]) =>
      a.localeCompare(b)
    );
  }, [scopesByCategory]);

  const allScopeNames = useMemo(() => {
    return sortedCategories.flatMap(([, items]) => items.map((i) => i.name));
  }, [sortedCategories]);

  const totalScopeCount = allScopeNames.length;
  const selectedScopeCount = useMemo(() => {
    return allScopeNames.filter((n) => selectedScopes.has(n)).length;
  }, [allScopeNames, selectedScopes]);


  useEffect(() => {
    if (!open) {
      setActiveTab('general');
      setKnowledgeLimit(null);
      setName('');
      setDescription('');
      setGrantTypes(
        new Set<OAuthGrantTypeValue>(['authorization_code', 'refresh_token'])
      );
      setRedirectUris(['']);
      setHomepageUrl('');
      setPrivacyPolicyUrl('');
      setTermsUrl('');
      // Cleared with the rest, so reopening cannot carry over a selection, or
      // a list fetched when a different person was signed in.
      setServiceAccountId('');
      setServiceAccounts(null);
      setServiceAccountsError(null);
      resetValidation();
      setScopesByCategory(null);
      setScopesError(null);
      setSelectedScopes(new Set());
      defaultsAppliedRef.current = false;
      setIsCreating(false);
      setCreatedCredentials(null);
    }
  }, [open]);

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setScopesLoading(true);
    setScopesError(null);

    const loadScopes = async () => {
      try {
        const data = await Oauth2Api.getScopes();
        if (!cancelled) applyLoadedScopes(data.scopes ?? {});
      } catch (err: unknown) {
        if (!cancelled) {
          setScopesError(loadFailureText(t('workspace.oauth2.create.scopesLoadError'), err));
        }
      } finally {
        if (!cancelled) setScopesLoading(false);
      }
    };

    void loadScopes();

    return () => {
      cancelled = true;
    };
  }, [open, t, applyLoadedScopes, scopesAttempt]);

  const handleClose = useCallback(() => {
    onOpenChange(false);
  }, [onOpenChange]);

  const toggleGrant = useCallback(
    (value: OAuthGrantTypeValue, checked: boolean) => {
      if (checked) {
        setGrantTypes((prev) => new Set(prev).add(value));
        return;
      }
      // Read latest grants in the event handler — never call addToast inside setState updaters.
      if (grantTypesRef.current.size <= 1) {
        addToast({
          variant: 'error',
          title: t('workspace.oauth2.create.grantRequiredTitle'),
          description: t(
            'workspace.oauth2.create.grantRequiredDescription'
          ),
          duration: 4000,
        });
        return;
      }
      setGrantTypes((prev) => {
        const next = new Set(prev);
        next.delete(value);
        return next;
      });
    },
    [addToast, t]
  );

  // One rule per field, checked as the form is edited. Each message shows under
  // its field once the person leaves it, and Next stays disabled until none is left.
  const cleanRedirectUris = redirectUris.map((u) => u.trim()).filter(Boolean);
  const optionalUrlProblem = (value: string) => {
    const o = optionalUrlOrEmpty(value);
    return o && !isValidHttpUrl(o)
      ? t('workspace.oauth2.create.errorOptionalUrlInvalid')
      : undefined;
  };
  const validation = useFormValidation<GeneralField>({
    name: name.trim() ? undefined : t('workspace.oauth2.create.errorNameRequired'),
    grants:
      grantTypes.size === 0 ? t('workspace.oauth2.create.errorGrantRequired') : undefined,
    redirectUris: !usesAuthorizationCode
      ? undefined
      : cleanRedirectUris.length === 0
        ? t('workspace.oauth2.create.errorRedirectRequired')
        : redirectUriProblemMessage(cleanRedirectUris, t),
    serviceAccount:
      grantTypes.has('client_credentials') && !serviceAccountId
        ? t('workspace.oauth2.create.errorServiceAccountRequired')
        : undefined,
    homepageUrl: optionalUrlProblem(homepageUrl),
    privacyPolicyUrl: optionalUrlProblem(privacyPolicyUrl),
    termsUrl: optionalUrlProblem(termsUrl),
  });
  const { touchAll, reset: resetValidation } = validation;

  /** False, with every problem now showing, when the General tab is not ready. */
  const validateGeneral = useCallback((): boolean => {
    if (validation.isValid) return true;
    touchAll(GENERAL_FIELDS);
    return false;
  }, [validation.isValid, touchAll]);

  /**
   * Two states, and no flag for "in flight".
   *
   * A loading flag set inside this effect is also a dependency of it, so
   * setting it re-runs the effect, the cleanup cancels the request that was
   * just started, and the flag never clears — the panel waits for a response
   * it has already thrown away. The two states below say everything needed
   * without that: `serviceAccounts` is null until a list arrives, and
   * `serviceAccountsError` is set only when asking failed.
   *
   * A failure leaves the list null and the error set, so this stops rather
   * than retrying in a loop. Clearing the error is what asks again, which is
   * what the retry button does.
   */
  useEffect(() => {
    if (!isAdmin || !grantTypes.has('client_credentials')) return;
    if (serviceAccounts !== null) return;
    if (serviceAccountsError !== null) return;

    let cancelled = false;
    void (async () => {
      try {
        const { serviceAccounts: list } = await ServiceAccountsApi.list();
        if (cancelled) return;
        setServiceAccounts(
          list
            .filter((a) => !a.isDisabled)
            .map((a) => ({ id: a.id, fullName: a.fullName, email: a.email }))
        );
      } catch (err: unknown) {
        if (cancelled) return;
        // The list is left null, so "we could not ask" stays distinct from
        // "there are none" — only one of those means go and make one.
        setServiceAccountsError(
          loadFailureText(t('workspace.oauth2.create.serviceAccountLoadError'), err)
        );
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [isAdmin, grantTypes, serviceAccounts, serviceAccountsError, t]);

  const retryServiceAccounts = useCallback(() => {
    // Clearing the error is what re-arms the effect above.
    setServiceAccountsError(null);
    setServiceAccounts(null);
  }, []);


  const usesClientCredentials = grantTypes.has('client_credentials');
  // A pick made before choosing client_credentials is sent only as that grant allows.
  const effectiveKnowledgeLimit = usesClientCredentials
    ? clientCredentialsKnowledgeLimit.onCreate(knowledgeLimit)
    : knowledgeLimit;

  const buildPayload = useCallback(() => {
    const redirectUrisClean = usesAuthorizationCode
      ? redirectUris.map((u) => u.trim()).filter(Boolean)
      : [];
    return {
      name: name.trim(),
      description: description.trim() || undefined,
      redirectUris: redirectUrisClean,
      allowedGrantTypes: Array.from(grantTypes) as OAuthGrantTypeValue[],
      allowedScopes: Array.from(selectedScopes),
      homepageUrl: optionalUrlOrEmpty(homepageUrl),
      privacyPolicyUrl: optionalUrlOrEmpty(privacyPolicyUrl),
      termsOfServiceUrl: optionalUrlOrEmpty(termsUrl),
      isConfidential: true as const,
      knowledgeLimit: knowledgeLimitForApi(effectiveKnowledgeLimit),
      // Sent only where it means something; the server ignores it otherwise.
      tokenIdentityUserId: grantTypes.has('client_credentials')
        ? serviceAccountId
        : undefined,
    };
  }, [
    name,
    description,
    redirectUris,
    grantTypes,
    selectedScopes,
    homepageUrl,
    privacyPolicyUrl,
    termsUrl,
    usesAuthorizationCode,
    effectiveKnowledgeLimit,
    // Without this the form validates against the chosen account and then
    // submits whatever was selected at the last edit of another field —
    // an empty string, or the account chosen before.
    serviceAccountId,
  ]);

  const handleNext = useCallback(() => {
    if (!validateGeneral()) {
      return;
    }
    setActiveTab('scopes');
  }, [validateGeneral]);

  const handleCreate = useCallback(async () => {
    if (!validateGeneral()) {
      setActiveTab('general');
      return;
    }
    if (totalScopeCount > 0 && selectedScopeCount === 0) {
      setActiveTab('scopes');
      return;
    }
    if (!isKnowledgeLimitValid(effectiveKnowledgeLimit)) {
      setActiveTab('granular');
      return;
    }
    setIsCreating(true);
    try {
      const res = await Oauth2Api.createOAuthClient(buildPayload());
      const app = res?.app;
      if (!app?.id || !app.clientId) {
        addToast({
          variant: 'error',
          title: t('workspace.oauth2.create.errorCreateTitle'),
          duration: 5000,
        });
        return;
      }
      setCreatedCredentials({
        applicationId: app.id,
        clientId: app.clientId,
        clientSecret:
          typeof app.clientSecret === 'string' && app.clientSecret.length > 0
            ? app.clientSecret
            : null,
      });
      onCreated?.();
    } catch (err: unknown) {
      toastApiFailure(err, t('workspace.oauth2.create.errorCreateTitle'));
    } finally {
      setIsCreating(false);
    }
  }, [validateGeneral, buildPayload, addToast, t, onCreated, totalScopeCount, selectedScopeCount, effectiveKnowledgeLimit]);

  const onPrimaryClick = useCallback(() => {
    if (createdCredentials) {
      handleClose();
      return;
    }
    if (activeTab === 'general') {
      handleNext();
    } else if (activeTab === 'scopes') {
      setActiveTab('granular');
    } else {
      void handleCreate();
    }
  }, [createdCredentials, activeTab, handleNext, handleCreate, handleClose]);

  const onSecondaryPanelClick = useCallback(() => {
    if (createdCredentials) {
      onOpenManage?.(createdCredentials.applicationId);
      handleClose();
      return;
    }
    handleClose();
  }, [createdCredentials, onOpenManage, handleClose]);

  const primaryDisabledGeneral = !validation.isValid;

  const primaryTooltipGeneral = primaryDisabledGeneral
    ? t('workspace.oauth2.create.nextDisabledTooltip')
    : undefined;

  const primaryDisabledScopes =
    scopesLoading ||
    (totalScopeCount > 0 && selectedScopeCount === 0);

  const primaryTooltipScopes = primaryDisabledScopes
    ? scopesLoading
      ? undefined
      : t('workspace.oauth2.create.createDisabledScopesTooltip')
    : undefined;

  const primaryDisabledGranular =
    primaryDisabledScopes || !isKnowledgeLimitValid(effectiveKnowledgeLimit);

  const documentationAction = (
    <Button
      intent="secondary"
      size="sm"
      icon="open_in_new"
      onClick={() =>
        window.open('https://docs.pipeshub.com/developer/oauth2', '_blank')
      }
    >
      {t('workspace.oauth2.create.documentation')}
    </Button>
  );

  return (
    <WorkspaceRightPanel
      open={open}
      onOpenChange={onOpenChange}
      title={
        createdCredentials
          ? t('workspace.oauth2.create.successPanelTitle')
          : t('workspace.oauth2.create.panelTitle')
      }
      icon={<MaterialIcon name="vpn_key" size={20} color="var(--text-primary)" />}
      headerActions={createdCredentials ? undefined : documentationAction}
      primaryLabel={
        createdCredentials
          ? t('workspace.oauth2.create.returnToAppsButton')
          : activeTab === 'granular'
            ? t('workspace.oauth2.create.createApp')
            : t('workspace.oauth2.create.next')
      }
      secondaryLabel={
        createdCredentials
          ? t('workspace.oauth2.manage')
          : t('workspace.oauth2.create.cancel')
      }
      primaryDisabled={
        createdCredentials
          ? false
          : activeTab === 'general'
            ? primaryDisabledGeneral
            : activeTab === 'scopes'
              ? primaryDisabledScopes
              : primaryDisabledGranular
      }
      primaryLoading={createdCredentials ? false : isCreating}
      primaryTooltip={
        createdCredentials
          ? undefined
          : activeTab === 'general'
            ? primaryTooltipGeneral
            : primaryTooltipScopes
      }
      onPrimaryClick={onPrimaryClick}
      onSecondaryClick={onSecondaryPanelClick}
    >
      {createdCredentials ? (
        <Flex direction="column" gap="4">
          <Notice tone="success" title={t('workspace.oauth2.create.successScreenTitle')}>
            {t('workspace.oauth2.create.successScreenSubtitle')}
          </Notice>
          <FormField label={t('workspace.oauth2.create.clientIdLabel')}>
            <CopyField
              value={createdCredentials.clientId}
              copyLabel={t('workspace.oauth2.manageApplication.copyClientIdAria')}
            />
          </FormField>
          {createdCredentials.clientSecret && (
            <FormField label={t('workspace.oauth2.create.clientSecretLabel')}>
              <CopyField
                value={createdCredentials.clientSecret}
                copyLabel={t('workspace.oauth2.manageApplication.copySecretAria')}
                reveal={{
                  showLabel: t('workspace.oauth2.create.showSecretAria'),
                  hideLabel: t('workspace.oauth2.create.hideSecretAria'),
                }}
              />
            </FormField>
          )}
        </Flex>
      ) : (
        <Tabs.Root
          value={activeTab}
          onValueChange={(v) => {
            // Leaving General for a later step needs the same check as Next.
            if (v !== 'general' && !validateGeneral()) return;
            setActiveTab(v as CreateTab);
          }}
        >
          <AnimatedTabsList
            style={{
              borderBottom: '1px solid var(--border-subtle)',
              marginBottom: 'var(--space-3)',
            }}
          >
            <Tabs.Trigger value="general">
              {t('workspace.oauth2.create.tabGeneral')}
            </Tabs.Trigger>
            <Tabs.Trigger value="scopes">
              {t('workspace.oauth2.create.tabPermissions')}
            </Tabs.Trigger>
            <Tabs.Trigger value="granular">
              {t('workspace.oauth2.create.tabGranular')}
            </Tabs.Trigger>
          </AnimatedTabsList>

          <Tabs.Content value="general">
            <Flex direction="column" gap="4">
              <Card surface="subtle">
                <FormField
                  label={t('workspace.oauth2.create.appNameLabel')}
                  required
                  error={validation.errorFor('name')}
                >
                  <LabeledTextField
                    size="2"
                    placeholder={t('workspace.oauth2.create.appNamePlaceholder')}
                    value={name}
                    onChange={(e) => setName(e.target.value)}
                    onBlur={() => validation.touch('name')}
                    style={{ width: '100%' }}
                  />
                </FormField>
                <Box style={{ marginTop: 'var(--space-3)' }}>
                  <FormField
                    label={t('workspace.oauth2.create.descriptionLabel')}
                    optional
                  >
                    <FormFieldTextArea
                      size="2"
                      rows={2}
                      placeholder={t(
                        'workspace.oauth2.create.descriptionPlaceholder'
                      )}
                      value={description}
                      onChange={(e) => setDescription(e.target.value)}
                      style={{ width: '100%', minHeight: 64 }}
                    />
                  </FormField>
                </Box>
              </Card>

              <Card surface="subtle">
                <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
                  {t('workspace.oauth2.create.grantTypesHeading')}
                  <Text
                    as="span"
                    weight="medium"
                    style={{ color: 'var(--red-a11)', marginLeft: 2 }}
                    aria-hidden
                  >
                    *
                  </Text>
                </Text>
                {validation.errorFor('grants') && (
                  <Text
                    id="oauth-grants-error"
                    role="alert"
                    size="1"
                    style={{ color: 'var(--red-a11)', marginTop: 4 }}
                  >
                    {validation.errorFor('grants')}
                  </Text>
                )}
                <Flex wrap="wrap" gap="3" style={{ marginTop: 'var(--space-2)' }}>
                  {GRANT_OPTIONS.map((opt) => (
                    <Flex key={opt.value} align="center" gap="2" asChild>
                      <label style={{ cursor: 'pointer' }}>
                        <Checkbox
                          checked={grantTypes.has(opt.value)}
                          // Still removable if the role was lost after it was ticked.
                          disabled={
                            opt.value === 'client_credentials' && !isAdmin && !grantTypes.has(opt.value)
                          }
                          onCheckedChange={(c) =>
                            toggleGrant(opt.value, Boolean(c))
                          }
                        />
                        <Text size="2" style={{ color: 'var(--text-primary)' }}>
                          {t(opt.labelKey)}
                        </Text>
                      </label>
                    </Flex>
                  ))}
                </Flex>
                {!isAdmin && (
                  <Text
                    as="p"
                    size="1"
                    style={{ color: 'var(--text-secondary)', marginTop: 'var(--space-2)' }}
                  >
                    {t('workspace.oauth2.create.clientCredentialsAdminOnly')}
                  </Text>
                )}
                {grantTypes.has('client_credentials') && (
                  <Box style={{ marginTop: 'var(--space-3)' }}>
                    <Flex direction="column" gap="1">
                      <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
                        {t('workspace.oauth2.create.serviceAccountHeading')}
                        <Text
                          as="span"
                          weight="medium"
                          style={{ color: 'var(--red-a11)', marginLeft: 2 }}
                          aria-hidden
                        >
                          *
                        </Text>
                      </Text>
                      <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                        {t('workspace.oauth2.create.serviceAccountHelper')}
                      </Text>
                    </Flex>

                    {serviceAccountsError !== null ? (
                      <Notice
                        tone="warning"
                        role="alert"
                        mt="2"
                        action={
                          <Button intent="secondary" size="sm" type="button" onClick={retryServiceAccounts}>
                            {t('workspace.oauth2.create.serviceAccountRetry')}
                          </Button>
                        }
                      >
                        {serviceAccountsError}
                      </Notice>
                    ) : serviceAccounts === null ? (
                      <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                        {t('workspace.oauth2.create.serviceAccountLoading')}
                      </Text>
                    ) : serviceAccounts.length === 0 ? (
                      <Notice tone="warning" mt="2">
                        {t('workspace.oauth2.create.serviceAccountNone')}
                      </Notice>
                    ) : (
                      <select
                        style={{ width: '100%', marginTop: 'var(--space-2)' }}
                        value={serviceAccountId}
                        onChange={(e) => setServiceAccountId(e.target.value)}
                        aria-label={t('workspace.oauth2.create.serviceAccountHeading')}
                      >
                        <option value="">
                          {t('workspace.oauth2.create.serviceAccountPlaceholder')}
                        </option>
                        {serviceAccounts.map((a) => (
                          <option key={a.id} value={a.id}>
                            {a.fullName} — {a.email}
                          </option>
                        ))}
                      </select>
                    )}

                    {validation.errorFor('serviceAccount') && (
                      <Text role="alert" size="1" style={{ color: 'var(--red-a11)' }}>
                        {validation.errorFor('serviceAccount')}
                      </Text>
                    )}
                  </Box>
                )}
              </Card>

              {usesAuthorizationCode && (
                <RedirectUrisField
                  uris={redirectUris}
                  onChange={setRedirectUris}
                  onBlur={() => validation.touch('redirectUris')}
                  error={validation.errorFor('redirectUris')}
                />
              )}

              <Card surface="subtle">
                <Flex direction="column" gap="3">
                  <FormField
                    label={t('workspace.oauth2.create.homepageLabel')}
                    optional
                    error={validation.errorFor('homepageUrl')}
                  >
                    <LabeledTextField
                      onBlur={() => validation.touch('homepageUrl')}
                      type="url"
                      placeholder={t('workspace.oauth2.create.urlPlaceholder')}
                      value={homepageUrl}
                      onChange={(e) => setHomepageUrl(e.target.value)}
                    />
                  </FormField>
                  <FormField
                    label={t('workspace.oauth2.create.privacyLabel')}
                    optional
                    error={validation.errorFor('privacyPolicyUrl')}
                  >
                    <LabeledTextField
                      onBlur={() => validation.touch('privacyPolicyUrl')}
                      type="url"
                      value={privacyPolicyUrl}
                      onChange={(e) => setPrivacyPolicyUrl(e.target.value)}
                      placeholder={t('workspace.oauth2.create.urlPlaceholder')}
                    />
                  </FormField>
                  <FormField
                    label={t('workspace.oauth2.create.termsLabel')}
                    optional
                    error={validation.errorFor('termsUrl')}
                  >
                    <LabeledTextField
                      onBlur={() => validation.touch('termsUrl')}
                      type="url"
                      value={termsUrl}
                      onChange={(e) => setTermsUrl(e.target.value)}
                      placeholder={t('workspace.oauth2.create.urlPlaceholder')}
                    />
                  </FormField>
                </Flex>
              </Card>
            </Flex>
          </Tabs.Content>

          <Tabs.Content value="scopes">
            <ScopePicker
              heading={t('workspace.oauth2.create.permissionsHeading')}
              summary={t('workspace.oauth2.create.permissionsSummary', {
                selected: selectedScopeCount,
                total: totalScopeCount,
              })}
              emptyWarning={t('workspace.oauth2.create.errorScopeRequired')}
              groups={sortedCategories}
              selected={selectedScopes}
              onChange={setSelectedScopes}
              loading={scopesLoading}
              loadingLabel={t('workspace.oauth2.create.scopesLoading')}
              error={scopesError}
              onRetry={() => setScopesAttempt((n) => n + 1)}
            />
          </Tabs.Content>

          <Tabs.Content value="granular">
            <Card surface="subtle">
              {usesClientCredentials ? (
                <ClientCredentialsKnowledgeLimitField
                  appName={name.trim() || t('knowledgeLimit.app.thisApp')}
                  value={effectiveKnowledgeLimit}
                  onChange={setKnowledgeLimit}
                  idPrefix="oauth-app-create"
                  serviceAccountId={serviceAccountId || undefined}
                />
              ) : (
                <KnowledgeLimitChoice
                  appName={name.trim() || t('knowledgeLimit.app.thisApp')}
                  value={knowledgeLimit}
                  onChange={setKnowledgeLimit}
                  idPrefix="oauth-app-create"
                  forApp
                />
              )}
            </Card>
          </Tabs.Content>
        </Tabs.Root>
      )}
    </WorkspaceRightPanel>
  );
}
