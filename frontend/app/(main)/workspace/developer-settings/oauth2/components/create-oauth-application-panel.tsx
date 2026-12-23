'use client';

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Box,
  Button,
  Checkbox,
  Flex,
  IconButton,
  Tabs,
  Text,
  TextField,
} from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import type { CheckedState } from '@radix-ui/react-checkbox';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import {
  KnowledgeLimitChoice,
  isKnowledgeLimitValid,
  knowledgeLimitForApi,
  type KnowledgeLimitValue,
} from '@/app/components/knowledge-limit';
import { ClientCredentialsKnowledgeLimitField, clientCredentialsKnowledgeLimit } from '@/config';
import {
  FormField,
  FormFieldTextArea,
  LabeledTextField,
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
import { SecretTextField } from '@/app/components/ui/secret-text-field';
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

const INPUT_STYLE: React.CSSProperties = {
  width: '100%',
  minHeight: 32,
  padding: '6px 8px',
  backgroundColor: 'var(--color-surface)',
  border: '1px solid var(--slate-a5)',
  borderRadius: 'var(--radius-2)',
  fontSize: 14,
  lineHeight: '20px',
  fontFamily: 'var(--default-font-family)',
  color: 'var(--slate-12)',
  outline: 'none',
  boxSizing: 'border-box',
};

const CARD_STYLE: React.CSSProperties = {
  backgroundColor: 'var(--olive-2)',
  border: '1px solid var(--olive-3)',
  borderRadius: 'var(--radius-2)',
  padding: 'var(--space-4)',
};

const MAX_REDIRECT_URIS = 10;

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

const CREDENTIAL_MONO: React.CSSProperties = {
  fontFamily:
    'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace',
};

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
  const [showClientSecret, setShowClientSecret] = useState(false);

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

  const allScopesSelected =
    totalScopeCount > 0 && selectedScopeCount === totalScopeCount;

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
      setShowClientSecret(false);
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
  }, [open, t, applyLoadedScopes]);

  const handleClose = useCallback(() => {
    onOpenChange(false);
  }, [onOpenChange]);

  const copyToClipboard = useCallback(
    async (text: string) => {
      try {
        await navigator.clipboard.writeText(text);
        addToast({
          variant: 'success',
          title: t('workspace.oauth2.manageApplication.copySuccessTitle'),
          description: t(
            'workspace.oauth2.manageApplication.copySuccessDescription'
          ),
          duration: 2500,
        });
      } catch {
        // eslint-disable-next-line api-errors/no-toast-without-error -- a clipboard write failed in the browser, not an API call
        addToast({
          variant: 'error',
          title: t('workspace.oauth2.manageApplication.copyErrorTitle'),
          duration: 4000,
        });
      }
    },
    [addToast, t]
  );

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
      setShowClientSecret(false);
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
      variant="outline"
      color="gray"
      size="1"
      style={{ cursor: 'pointer', gap: 4 }}
      onClick={() =>
        window.open('https://docs.pipeshub.com/developer/oauth2', '_blank')
      }
    >
      <MaterialIcon name="open_in_new" size={14} color="var(--slate-11)" />
      {t('workspace.oauth2.create.documentation')}
    </Button>
  );

  const toggleScope = useCallback((scopeName: string, checked: boolean) => {
    setSelectedScopes((prev) => {
      const next = new Set(prev);
      if (checked) next.add(scopeName);
      else next.delete(scopeName);
      return next;
    });
  }, []);

  const toggleCategory = useCallback(
    (items: OAuthScopeItem[], checked: CheckedState) => {
      setSelectedScopes((prev) => {
        const next = new Set(prev);
        if (checked === true) {
          items.forEach((i) => next.add(i.name));
        } else {
          items.forEach((i) => next.delete(i.name));
        }
        return next;
      });
    },
    []
  );

  const toggleSelectAllScopes = useCallback(() => {
    if (allScopesSelected) {
      setSelectedScopes(new Set());
    } else {
      setSelectedScopes(new Set(allScopeNames));
    }
  }, [allScopesSelected, allScopeNames]);

  return (
    <WorkspaceRightPanel
      open={open}
      onOpenChange={onOpenChange}
      title={
        createdCredentials
          ? t('workspace.oauth2.create.successPanelTitle')
          : t('workspace.oauth2.create.panelTitle')
      }
      icon={<MaterialIcon name="vpn_key" size={20} color="var(--slate-12)" />}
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
        <Box style={CARD_STYLE}>
          <Flex direction="column" gap="4">
            <Flex align="start" gap="3">
              <Box
                style={{
                  width: 40,
                  height: 40,
                  borderRadius: 'var(--radius-2)',
                  backgroundColor: 'var(--accent-9)',
                  flexShrink: 0,
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                }}
              >
                <MaterialIcon name="check" size={22} color="white" />
              </Box>
              <Flex direction="column" gap="1" style={{ minWidth: 0 }}>
                <Text
                  size="4"
                  weight="bold"
                  style={{ color: 'var(--slate-12)' }}
                >
                  {t('workspace.oauth2.create.successScreenTitle')}
                </Text>
                <Text size="2" style={{ color: 'var(--slate-11)' }}>
                  {t('workspace.oauth2.create.successScreenSubtitle')}
                </Text>
              </Flex>
            </Flex>

            <Flex direction="column" gap="2">
              <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
                {t('workspace.oauth2.create.clientIdLabel')}
              </Text>
              <Flex align="center" gap="2" style={{ width: '100%' }}>
                <TextField.Root
                  size="2"
                  readOnly
                  value={createdCredentials.clientId}
                  style={{ flex: 1, minWidth: 0, ...CREDENTIAL_MONO }}
                />
                <IconButton
                  type="button"
                  variant="soft"
                  color="gray"
                  size="2"
                  aria-label={t('workspace.oauth2.manageApplication.copyClientIdAria')}
                  onClick={() =>
                    void copyToClipboard(createdCredentials.clientId)
                  }
                  style={{ flexShrink: 0, cursor: 'pointer' }}
                >
                  <MaterialIcon
                    name="content_copy"
                    size={18}
                    color="var(--slate-11)"
                  />
                </IconButton>
              </Flex>
            </Flex>

            {createdCredentials.clientSecret ? (
              <Flex direction="column" gap="2">
                <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
                  {t('workspace.oauth2.create.clientSecretLabel')}
                </Text>
                <Flex align="center" gap="2" style={{ width: '100%' }}>
                  <SecretTextField
                    size="2"
                    readOnly
                    masked={!showClientSecret}
                    value={createdCredentials.clientSecret}
                    style={{ flex: 1, minWidth: 0, ...CREDENTIAL_MONO }}
                  />
                  <IconButton
                    type="button"
                    variant="soft"
                    color="gray"
                    size="2"
                    aria-label={
                      showClientSecret
                        ? t('workspace.oauth2.create.hideSecretAria')
                        : t('workspace.oauth2.create.showSecretAria')
                    }
                    onClick={() => setShowClientSecret((v) => !v)}
                    style={{ flexShrink: 0, cursor: 'pointer' }}
                  >
                    <MaterialIcon
                      name={showClientSecret ? 'visibility_off' : 'visibility'}
                      size={18}
                      color="var(--slate-11)"
                    />
                  </IconButton>
                  <IconButton
                    type="button"
                    variant="soft"
                    color="gray"
                    size="2"
                    aria-label={t('workspace.oauth2.manageApplication.copySecretAria')}
                    onClick={() =>
                      void copyToClipboard(createdCredentials.clientSecret!)
                    }
                    style={{ flexShrink: 0, cursor: 'pointer' }}
                  >
                    <MaterialIcon
                      name="content_copy"
                      size={18}
                      color="var(--slate-11)"
                    />
                  </IconButton>
                </Flex>
              </Flex>
            ) : null}
          </Flex>
        </Box>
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
              borderBottom: '1px solid var(--olive-3)',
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
              <Box style={CARD_STYLE}>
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
              </Box>

              <Box style={CARD_STYLE}>
                <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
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
                        <Text size="2" style={{ color: 'var(--slate-12)' }}>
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
                    style={{ color: 'var(--slate-11)', marginTop: 'var(--space-2)' }}
                  >
                    {t('workspace.oauth2.create.clientCredentialsAdminOnly')}
                  </Text>
                )}
                {grantTypes.has('client_credentials') && (
                  <Box style={{ marginTop: 'var(--space-3)' }}>
                    <Flex direction="column" gap="1">
                      <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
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
                      <Text size="1" style={{ color: 'var(--slate-11)' }}>
                        {t('workspace.oauth2.create.serviceAccountHelper')}
                      </Text>
                    </Flex>

                    {serviceAccountsError !== null ? (
                      <Box
                        style={{
                          marginTop: 'var(--space-2)',
                          backgroundColor: 'var(--amber-2)',
                          border: '1px solid var(--amber-6)',
                          borderRadius: 'var(--radius-2)',
                          padding: 'var(--space-3)',
                        }}
                      >
                        <Text size="2" style={{ color: 'var(--amber-11)' }}>
                          {serviceAccountsError}
                        </Text>
                        <Button
                          size="1"
                          variant="soft"
                          type="button"
                          onClick={retryServiceAccounts}
                          style={{ marginTop: 'var(--space-2)' }}
                        >
                          {t('workspace.oauth2.create.serviceAccountRetry')}
                        </Button>
                      </Box>
                    ) : serviceAccounts === null ? (
                      <Text size="1" style={{ color: 'var(--slate-11)' }}>
                        {t('workspace.oauth2.create.serviceAccountLoading')}
                      </Text>
                    ) : serviceAccounts.length === 0 ? (
                      <Box
                        style={{
                          marginTop: 'var(--space-2)',
                          backgroundColor: 'var(--amber-2)',
                          border: '1px solid var(--amber-6)',
                          borderRadius: 'var(--radius-2)',
                          padding: 'var(--space-3)',
                        }}
                      >
                        <Text size="2" style={{ color: 'var(--amber-11)' }}>
                          {t('workspace.oauth2.create.serviceAccountNone')}
                        </Text>
                      </Box>
                    ) : (
                      <select
                        value={serviceAccountId}
                        onChange={(e) => setServiceAccountId(e.target.value)}
                        aria-label={t(
                          'workspace.oauth2.create.serviceAccountHeading'
                        )}
                        style={{
                          marginTop: 'var(--space-2)',
                          width: '100%',
                          padding: 'var(--space-2)',
                          borderRadius: 'var(--radius-2)',
                          border: '1px solid var(--slate-7)',
                          background: 'var(--color-surface)',
                          color: 'var(--slate-12)',
                        }}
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
              </Box>

              {usesAuthorizationCode && (
                <Box style={CARD_STYLE}>
                  <Flex direction="column" gap="1">
                    <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
                      {t('workspace.oauth2.create.redirectHeading')}
                      <Text
                        as="span"
                        weight="medium"
                        style={{ color: 'var(--red-a11)', marginLeft: 2 }}
                        aria-hidden
                      >
                        *
                      </Text>
                    </Text>
                    <Text size="1" style={{ color: 'var(--slate-11)' }}>
                      {t('workspace.oauth2.create.redirectHelper')}
                    </Text>
                  </Flex>
                  {validation.errorFor('redirectUris') && (
                    <Text
                      id="oauth-redirect-error"
                      role="alert"
                      size="1"
                      style={{ color: 'var(--red-a11)', marginTop: 4 }}
                    >
                      {validation.errorFor('redirectUris')}
                    </Text>
                  )}
                  <Flex direction="column" gap="2" style={{ marginTop: 'var(--space-3)' }}>
                    {redirectUris.map((uri, index) => (
                      <Flex key={index} align="center" gap="2">
                        <TextField.Root
                          size="2"
                          color={validation.errorFor('redirectUris') ? 'red' : undefined}
                          aria-invalid={validation.errorFor('redirectUris') ? true : undefined}
                          aria-describedby={
                            validation.errorFor('redirectUris') ? 'oauth-redirect-error' : undefined
                          }
                          aria-label={t('workspace.oauth2.create.redirectHeading')}
                          onBlur={() => validation.touch('redirectUris')}
                          placeholder={t(
                            'workspace.oauth2.create.redirectPlaceholder'
                          )}
                          value={uri}
                          onChange={(e) => {
                            const next = [...redirectUris];
                            next[index] = e.target.value;
                            setRedirectUris(next);
                          }}
                          style={{ flex: 1, minWidth: 0 }}
                        />
                        <IconButton
                          type="button"
                          variant="ghost"
                          color="gray"
                          size="2"
                          disabled={redirectUris.length <= 1}
                          aria-label={t('workspace.oauth2.create.removeRedirectAria')}
                          onClick={() => {
                            if (redirectUris.length <= 1) return;
                            setRedirectUris(redirectUris.filter((_, i) => i !== index));
                          }}
                          style={{ flexShrink: 0 }}
                        >
                          <MaterialIcon name="close" size={18} color="var(--slate-11)" />
                        </IconButton>
                      </Flex>
                    ))}
                  </Flex>
                  {redirectUris.length >= MAX_REDIRECT_URIS ? (
                    <Text
                      size="1"
                      style={{ color: 'var(--amber-11)', marginTop: 'var(--space-2)' }}
                    >
                      {t('workspace.oauth2.create.redirectUriLimitNote')}
                    </Text>
                  ) : (
                    <Button
                      type="button"
                      variant="ghost"
                      size="2"
                      style={{ marginTop: 'var(--space-2)', cursor: 'pointer' }}
                      onClick={() => setRedirectUris([...redirectUris, ''])}
                    >
                      <MaterialIcon name="add" size={16} color="var(--accent-11)" />
                      {t('workspace.oauth2.create.addRedirectUri')}
                    </Button>
                  )}
                </Box>
              )}

              <Box style={CARD_STYLE}>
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
                      style={INPUT_STYLE}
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
                      style={INPUT_STYLE}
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
                      style={INPUT_STYLE}
                    />
                  </FormField>
                </Flex>
              </Box>
            </Flex>
          </Tabs.Content>

          <Tabs.Content value="scopes">
            <Flex direction="column" gap="3">
              <Flex align="start" justify="between" gap="3" wrap="wrap">
                <Flex direction="column" gap="1" style={{ minWidth: 0, flex: 1 }}>
                  <Text size="3" weight="medium" style={{ color: 'var(--slate-12)' }}>
                    {t('workspace.oauth2.create.permissionsHeading')}
                  </Text>
                  <Text size="2" style={{ color: 'var(--slate-11)' }}>
                    {t('workspace.oauth2.create.permissionsSummary', {
                      selected: selectedScopeCount,
                      total: totalScopeCount,
                    })}
                  </Text>
                  {totalScopeCount > 0 && selectedScopeCount === 0 && (
                    <Text size="2" style={{ color: 'var(--amber-11)', marginTop: 4 }}>
                      {t('workspace.oauth2.create.errorScopeRequired')}
                    </Text>
                  )}
                </Flex>
                <Button
                  type="button"
                  variant="outline"
                  color="gray"
                  size="2"
                  disabled={totalScopeCount === 0 || scopesLoading}
                  onClick={toggleSelectAllScopes}
                  style={{ flexShrink: 0, cursor: 'pointer' }}
                >
                  {allScopesSelected
                    ? t('workspace.oauth2.create.clearAllScopes')
                    : t('workspace.oauth2.create.selectAllScopes')}
                </Button>
              </Flex>

              {scopesLoading && (
                <Text size="2" style={{ color: 'var(--slate-11)' }}>
                  {t('workspace.oauth2.create.scopesLoading')}
                </Text>
              )}

              {scopesError && !scopesLoading && (
                <Flex direction="column" gap="2" align="start">
                  <Text size="2" style={{ color: 'var(--red-11)' }}>
                    {scopesError}
                  </Text>
                  <Button
                    size="2"
                    variant="soft"
                    onClick={() => {
                      setScopesError(null);
                      setScopesLoading(true);
                      void Oauth2Api.getScopes()
                        .then((data) => applyLoadedScopes(data.scopes ?? {}))
                        .catch((err: unknown) =>
                          setScopesError(loadFailureText(t('workspace.oauth2.create.scopesLoadError'), err))
                        )
                        .finally(() => setScopesLoading(false));
                    }}
                  >
                    {t('workspace.oauth2.create.scopesRetry')}
                  </Button>
                </Flex>
              )}

              {!scopesLoading &&
                !scopesError &&
                sortedCategories.map(([category, items]) => {
                  const selectedInCat = items.filter((i) =>
                    selectedScopes.has(i.name)
                  ).length;
                  const totalInCat = items.length;
                  const groupChecked: CheckedState =
                    selectedInCat === totalInCat
                      ? true
                      : selectedInCat === 0
                        ? false
                        : 'indeterminate';

                  return (
                    <Box
                      key={category}
                      style={{
                        ...CARD_STYLE,
                        padding: 'var(--space-3)',
                      }}
                    >
                      <Flex align="center" justify="between" gap="3" wrap="wrap">
                        <Flex align="center" gap="2" style={{ minWidth: 0 }} asChild>
                          <label style={{ cursor: 'pointer' }}>
                            <Checkbox
                              checked={groupChecked}
                              onCheckedChange={(c) =>
                                toggleCategory(items, c as CheckedState)
                              }
                            />
                            <Text
                              size="2"
                              weight="medium"
                              style={{ color: 'var(--slate-12)' }}
                            >
                              {category}
                            </Text>
                          </label>
                        </Flex>
                        <Text size="2" style={{ color: 'var(--slate-11)' }}>
                          {selectedInCat}/{totalInCat}
                        </Text>
                      </Flex>
                      <Flex direction="column" gap="2" style={{ marginTop: 'var(--space-3)' }}>
                        {items.map((scope) => (
                          <Flex
                            key={scope.name}
                            align="start"
                            gap="2"
                            style={{
                              padding: 'var(--space-2)',
                              borderRadius: 'var(--radius-2)',
                              border: '1px solid var(--olive-4)',
                            }}
                            asChild
                          >
                            <label style={{ cursor: 'pointer' }}>
                              <Checkbox
                                checked={selectedScopes.has(scope.name)}
                                onCheckedChange={(c) =>
                                  toggleScope(scope.name, Boolean(c))
                                }
                                style={{ marginTop: 2 }}
                              />
                              <Flex direction="column" gap="1" style={{ minWidth: 0 }}>
                                <Text
                                  size="2"
                                  weight="medium"
                                  style={{
                                    fontFamily:
                                      'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace',
                                    color: 'var(--slate-12)',
                                  }}
                                >
                                  {scope.name}
                                </Text>
                                <Text size="2" style={{ color: 'var(--slate-11)' }}>
                                  {scope.description}
                                </Text>
                                {scope.requiresUserConsent && (
                                  <Text size="1" style={{ color: 'var(--slate-11)' }}>
                                    {t('workspace.oauth2.create.requiresConsent')}
                                  </Text>
                                )}
                              </Flex>
                            </label>
                          </Flex>
                        ))}
                      </Flex>
                    </Box>
                  );
                })}
            </Flex>
          </Tabs.Content>

          <Tabs.Content value="granular">
            <Box style={CARD_STYLE}>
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
            </Box>
          </Tabs.Content>
        </Tabs.Root>
      )}
    </WorkspaceRightPanel>
  );
}
