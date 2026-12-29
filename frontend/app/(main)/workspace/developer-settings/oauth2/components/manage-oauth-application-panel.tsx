'use client';

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Box, Checkbox, Flex, Select, Tabs, Text } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { Notice } from '@/app/components/ui/notice';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import {
  KnowledgeLimitChoice,
  isKnowledgeLimitValid,
  knowledgeLimitForApi,
  sameKnowledgeLimit,
  selectionFromLimit,
  type KnowledgeLimitValue,
} from '@/app/components/knowledge-limit';
import { ClientCredentialsKnowledgeLimitField, clientCredentialsKnowledgeLimit } from '@/config';
import {
  CopyField,
  DestructiveTypedConfirmationDialog,
  FormField,
  FormFieldTextArea,
  FormFieldTextField,
  ScopePicker,
  SettingsItem,
  SettingsSection,
  WorkspaceRightPanel,
} from '../../../components';
import { useToastStore } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { LoadFailed } from '@/app/(main)/workspace/components/load-failed';
import { loadFailureText } from '@/app/(main)/workspace/components/load-failure-text';
import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';
import { Oauth2Api } from '../api';
import { ServiceAccountsApi } from '../../../service-accounts/api';
import type { OAuthClient, OAuthGrantTypeValue, OAuthScopeItem } from '../types';
import {
  isValidHttpUrl,
  isValidOAuthRedirectUri,
  redirectUriProblemMessage,
} from '../redirect-uri-validation';
import { RedirectUrisField } from './redirect-uris-field';
import { AnimatedTabsList } from '@/app/components/ui/animated-tabs-list';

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

const VALID_GRANTS = new Set<string>([
  'authorization_code',
  'refresh_token',
  'client_credentials',
]);

/** Wraps what only an app's creator may change, so one `disabled` switches every control in it off. */
const EDITABLE_FIELDSET_STYLE: React.CSSProperties = {
  border: 0,
  margin: 0,
  padding: 0,
  minWidth: 0,
  display: 'flex',
  flexDirection: 'column',
  gap: 'var(--space-4)',
};


function optionalUrlOrEmpty(s: string): string | undefined {
  const t = s.trim();
  if (!t) return undefined;
  return t;
}

function oauthUrlFromDetail(raw: string | null | undefined): string {
  return raw?.trim() ?? '';
}

function tokenLifetimesFromClient(d: OAuthClient): {
  accessTokenLifetime: number;
  refreshTokenLifetime: number;
} {
  return {
    accessTokenLifetime:
      typeof d.accessTokenLifetime === 'number' &&
        Number.isFinite(d.accessTokenLifetime)
        ? d.accessTokenLifetime
        : 3600,
    refreshTokenLifetime:
      typeof d.refreshTokenLifetime === 'number' &&
        Number.isFinite(d.refreshTokenLifetime)
        ? d.refreshTokenLifetime
        : 2_592_000,
  };
}

function parseGrantTypesFromDetail(
  raw: string[] | undefined
): Set<OAuthGrantTypeValue> {
  const picked = (raw ?? []).filter((g): g is OAuthGrantTypeValue =>
    VALID_GRANTS.has(g)
  );
  if (picked.length > 0) {
    return new Set(picked);
  }
  return new Set<OAuthGrantTypeValue>(['authorization_code', 'refresh_token']);
}

interface FormSnapshot {
  name: string;
  description: string;
  grantsKey: string;
  redirectKey: string;
  scopesKey: string;
  homepageUrl: string;
  privacyPolicyUrl: string;
  termsOfServiceUrl: string;
  limitKey: string;
}

function buildSnapshot(params: {
  name: string;
  description: string;
  grantTypes: Set<OAuthGrantTypeValue>;
  redirectUris: string[];
  selectedScopes: Set<string>;
  homepageUrl: string;
  privacyPolicyUrl: string;
  termsOfServiceUrl: string;
  knowledgeLimit: KnowledgeLimitValue;
}): FormSnapshot {
  const limit = knowledgeLimitForApi(params.knowledgeLimit);
  const useAuthCode = params.grantTypes.has('authorization_code');
  const redirectForKey = useAuthCode
    ? params.redirectUris.map((u) => u.trim()).filter(Boolean)
    : [];
  return {
    name: params.name.trim(),
    description: params.description.trim(),
    grantsKey: Array.from(params.grantTypes).sort().join(','),
    redirectKey: JSON.stringify(redirectForKey),
    scopesKey: Array.from(params.selectedScopes).sort().join(','),
    homepageUrl: params.homepageUrl.trim(),
    privacyPolicyUrl: params.privacyPolicyUrl.trim(),
    termsOfServiceUrl: params.termsOfServiceUrl.trim(),
    limitKey: limit
      ? JSON.stringify([limit.apps, limit.recordGroups, limit.records].map((ids) => [...ids].sort()))
      : '',
  };
}

function snapshotsEqual(a: FormSnapshot, b: FormSnapshot): boolean {
  return (
    a.name === b.name &&
    a.description === b.description &&
    a.grantsKey === b.grantsKey &&
    a.redirectKey === b.redirectKey &&
    a.scopesKey === b.scopesKey &&
    a.homepageUrl === b.homepageUrl &&
    a.privacyPolicyUrl === b.privacyPolicyUrl &&
    a.termsOfServiceUrl === b.termsOfServiceUrl &&
    a.limitKey === b.limitKey
  );
}

export interface ManageOAuthApplicationPanelProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Mongo-style application id for API routes */
  clientId: string | null;
  onSaved?: () => void;
}

export function ManageOAuthApplicationPanel({
  open,
  onOpenChange,
  clientId,
  onSaved,
}: ManageOAuthApplicationPanelProps) {
  const { t } = useTranslation();
  const addToast = useToastStore((s) => s.addToast);
  const isAdmin = useUserStore(selectIsAdmin);
  const currentUserId = useUserStore((s) => s.profile?.userId);

  const [activeTab, setActiveTab] = useState<
    'general' | 'scopes' | 'granular' | 'advanced'
  >('general');
  const [knowledgeLimit, setKnowledgeLimit] = useState<KnowledgeLimitValue>(null);
  const [detail, setDetail] = useState<OAuthClient | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [loadAttempt, setLoadAttempt] = useState(0);

  const [baseline, setBaseline] = useState<FormSnapshot | null>(null);

  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  // The service account this app's tokens act as, as last loaded. Empty means
  // it has none and they act as whoever created it.
  const [tokenIdentityUserId, setTokenIdentityUserId] = useState<string>('');
  const [serviceAccounts, setServiceAccounts] = useState<
    { id: string; fullName: string; email: string }[] | null
  >(null);
  const [serviceAccountsError, setServiceAccountsError] = useState<string | null>(
    null
  );
  const [chosenServiceAccountId, setChosenServiceAccountId] = useState<string>('');
  const [bindingIdentity, setBindingIdentity] = useState(false);
  // Counts each opening on an app, so an answer that comes after the panel has moved on changes nothing in it.
  const openingRef = useRef(0);
  useEffect(() => {
    openingRef.current += 1;
    setBindingIdentity(false);
    setChosenServiceAccountId('');
  }, [open, clientId]);
  const [grantTypes, setGrantTypes] = useState<Set<OAuthGrantTypeValue>>(
    () => new Set()
  );
  const grantTypesRef = useRef(grantTypes);
  grantTypesRef.current = grantTypes;

  const usesAuthorizationCode = grantTypes.has('authorization_code');

  const [redirectUris, setRedirectUris] = useState<string[]>(['']);
  const [homepageUrl, setHomepageUrl] = useState('');
  const [privacyPolicyUrl, setPrivacyPolicyUrl] = useState('');
  const [termsOfServiceUrl, setTermsOfServiceUrl] = useState('');

  const [generalErrors, setGeneralErrors] = useState<{
    name?: string;
    redirectUris?: string;
    grants?: string;
    optionalUrls?: string;
  }>({});

  const [scopesByCategory, setScopesByCategory] = useState<Record<
    string,
    OAuthScopeItem[]
  > | null>(null);
  const [selectedScopes, setSelectedScopes] = useState<Set<string>>(
    () => new Set()
  );

  const [newClientSecret, setNewClientSecret] = useState<string | null>(null);
  const [regeneratingSecret, setRegeneratingSecret] = useState(false);
  const [isSaving, setIsSaving] = useState(false);

  const [regenerateDialogOpen, setRegenerateDialogOpen] = useState(false);
  const [revokeDialogOpen, setRevokeDialogOpen] = useState(false);
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [suspendDialogOpen, setSuspendDialogOpen] = useState(false);
  const [isRevokingTokens, setIsRevokingTokens] = useState(false);
  const [isDeletingApp, setIsDeletingApp] = useState(false);
  const [statusActionLoading, setStatusActionLoading] = useState(false);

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


  const oauthAppDisplayName = useMemo(() => {
    const n = detail?.name?.trim();
    return n && n.length > 0
      ? n
      : t('workspace.oauth2.manageApplication.typedConfirmFallbackName');
  }, [detail?.name, t]);

  const typedConfirmKeywordFromAppName = useMemo(() => {
    const n = detail?.name?.trim();
    return n && n.length > 0 ? n : null;
  }, [detail?.name]);

  const regenerateConfirmationKeyword = typedConfirmKeywordFromAppName ?? 'GENERATE';
  const revokeConfirmationKeyword = typedConfirmKeywordFromAppName ?? 'REVOKE';
  const deleteConfirmationKeyword = typedConfirmKeywordFromAppName ?? 'DELETE';
  const OAUTH_SUSPEND_CONFIRMATION_KEYWORD = typedConfirmKeywordFromAppName ?? 'SUSPEND';


  // An admin can open anyone's app but only suspend, activate or delete it;
  // the server refuses every change to an app someone else created. Until both
  // ids are known, show it read-only rather than offer edits the server refuses.
  const isCreator =
    !!detail?.createdBy && !!currentUserId && detail.createdBy === currentUserId;

  const needsServiceAccount =
    grantTypes.has('client_credentials') && !tokenIdentityUserId;
  // Listing service accounts and binding one are both administrator-only, so
  // asking for the list as a member earns a refusal and nothing else. An
  // administrator may bind one for any app, their own or not.
  const canBindServiceAccount = needsServiceAccount && isAdmin === true;

  useEffect(() => {
    if (!open || !canBindServiceAccount) return;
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
        setServiceAccountsError(
          loadFailureText(t('workspace.oauth2.create.serviceAccountLoadError'), err)
        );
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [open, canBindServiceAccount, serviceAccounts, serviceAccountsError, t]);

  const retryServiceAccounts = useCallback(() => {
    setServiceAccountsError(null);
    setServiceAccounts(null);
  }, []);

  const bindServiceAccount = useCallback(async () => {
    if (!clientId || !chosenServiceAccountId) return;
    const opening = openingRef.current;
    setBindingIdentity(true);
    try {
      const updated = await Oauth2Api.setOAuthClientTokenIdentity(
        clientId,
        chosenServiceAccountId
      );
      // Read from the response, not from what we sent: the server is what
      // decides, and a fallback here would hide it failing to come back.
      if (openingRef.current === opening) {
        setTokenIdentityUserId(updated.tokenIdentityUserId ?? '');
        setChosenServiceAccountId('');
      }
      addToast({
        variant: 'success',
        title: t('workspace.oauth2.manageApplication.identityBound'),
      });
      onSaved?.();
    } catch (err: unknown) {
      toastApiFailure(err, t('workspace.oauth2.manageApplication.identityBindFailed'));
    } finally {
      if (openingRef.current === opening) setBindingIdentity(false);
    }
  }, [clientId, chosenServiceAccountId, addToast, t, onSaved]);

  const applyDetailToForm = useCallback((d: OAuthClient) => {
    setName(d.name ?? '');
    setDescription(String(d.description ?? ''));
    setGrantTypes(parseGrantTypesFromDetail(d.allowedGrantTypes));
    const uris = d.redirectUris?.length ? [...d.redirectUris] : [''];
    setRedirectUris(uris);
    setSelectedScopes(new Set(d.allowedScopes ?? []));
    setHomepageUrl(oauthUrlFromDetail(d.homepageUrl));
    setPrivacyPolicyUrl(oauthUrlFromDetail(d.privacyPolicyUrl));
    setTermsOfServiceUrl(oauthUrlFromDetail(d.termsOfServiceUrl));
    setKnowledgeLimit(selectionFromLimit(d.knowledgeLimit));
    setTokenIdentityUserId(d.tokenIdentityUserId ?? '');
  }, []);

  useEffect(() => {
    if (!open) {
      setActiveTab('general');
      setDetail(null);
      setBaseline(null);
      setDetailError(null);
      setDetailLoading(false);
      setName('');
      setDescription('');
      setGrantTypes(new Set());
      setTokenIdentityUserId('');
      setServiceAccounts(null);
      setServiceAccountsError(null);
      setChosenServiceAccountId('');
      setBindingIdentity(false);
      setRedirectUris(['']);
      setHomepageUrl('');
      setPrivacyPolicyUrl('');
      setTermsOfServiceUrl('');
      setGeneralErrors({});
      setScopesByCategory(null);
      setSelectedScopes(new Set());
      setNewClientSecret(null);
      setRegeneratingSecret(false);
      setIsSaving(false);
      setRegenerateDialogOpen(false);
      setRevokeDialogOpen(false);
      setDeleteDialogOpen(false);
      setSuspendDialogOpen(false);
      setIsRevokingTokens(false);
      setIsDeletingApp(false);
      setStatusActionLoading(false);
      return;
    }

    if (!clientId) {
      return;
    }

    let cancelled = false;
    setDetailLoading(true);
    setDetailError(null);
    setNewClientSecret(null);

    void (async () => {
      try {
        const [d, scopesData] = await Promise.all([
          Oauth2Api.getOAuthClient(clientId),
          Oauth2Api.getScopes(),
        ]);
        if (cancelled) return;
        setDetail(d);
        applyDetailToForm(d);
        setBaseline(
          buildSnapshot({
            name: d.name ?? '',
            description:
              typeof d.description === 'string'
                ? d.description
                : d.description ?? '',
            grantTypes: parseGrantTypesFromDetail(d.allowedGrantTypes),
            redirectUris: d.redirectUris?.length ? [...d.redirectUris] : [''],
            selectedScopes: new Set(d.allowedScopes ?? []),
            homepageUrl: oauthUrlFromDetail(d.homepageUrl),
            privacyPolicyUrl: oauthUrlFromDetail(d.privacyPolicyUrl),
            termsOfServiceUrl: oauthUrlFromDetail(d.termsOfServiceUrl),
            knowledgeLimit: selectionFromLimit(d.knowledgeLimit),
          })
        );
        setScopesByCategory(scopesData.scopes ?? {});
      } catch (err: unknown) {
        if (!cancelled) {
          setDetailError(loadFailureText(t('workspace.oauth2.manageApplication.loadError'), err));
          setDetail(null);
          setBaseline(null);
        }
      } finally {
        if (!cancelled) setDetailLoading(false);
      }
    })();

    return () => {
      cancelled = true;
    };
  }, [open, clientId, applyDetailToForm, t, loadAttempt]);

  useEffect(() => {
    if (usesAuthorizationCode) return;
    setGeneralErrors((prev) => {
      if (!prev.redirectUris) return prev;
      const next = { ...prev };
      delete next.redirectUris;
      return next;
    });
  }, [usesAuthorizationCode]);

  const handleClose = useCallback(() => {
    onOpenChange(false);
  }, [onOpenChange]);

  const currentSnapshot = useMemo(
    () =>
      buildSnapshot({
        name,
        description,
        grantTypes,
        redirectUris,
        selectedScopes,
        homepageUrl,
        privacyPolicyUrl,
        termsOfServiceUrl,
        knowledgeLimit,
      }),
    [
      name,
      description,
      grantTypes,
      redirectUris,
      selectedScopes,
      homepageUrl,
      privacyPolicyUrl,
      termsOfServiceUrl,
      knowledgeLimit,
    ]
  );

  const isDirty =
    baseline !== null && !snapshotsEqual(currentSnapshot, baseline);

  const toggleGrant = useCallback(
    (value: OAuthGrantTypeValue, checked: boolean) => {
      if (checked) {
        setGrantTypes((prev) => new Set(prev).add(value));
        return;
      }
      if (grantTypesRef.current.size <= 1) {
        addToast({
          variant: 'error',
          title: t('workspace.oauth2.create.grantRequiredTitle'),
          description: t('workspace.oauth2.create.grantRequiredDescription'),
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

  const validateForm = useCallback((): boolean => {
    const errors: typeof generalErrors = {};
    if (!name.trim()) {
      errors.name = t('workspace.oauth2.create.errorNameRequired');
    }

    if (usesAuthorizationCode) {
      const uris = redirectUris.map((u) => u.trim()).filter(Boolean);
      if (uris.length === 0) {
        errors.redirectUris = t('workspace.oauth2.create.errorRedirectRequired');
      } else {
        const problem = redirectUriProblemMessage(uris, t);
        if (problem) errors.redirectUris = problem;
      }
    }

    if (grantTypes.size === 0) {
      errors.grants = t('workspace.oauth2.create.errorGrantRequired');
    }

    const optFields = [homepageUrl, privacyPolicyUrl, termsOfServiceUrl];
    for (const v of optFields) {
      const o = optionalUrlOrEmpty(v);
      if (o && !isValidHttpUrl(o)) {
        errors.optionalUrls = t('workspace.oauth2.create.errorOptionalUrlInvalid');
        break;
      }
    }

    setGeneralErrors(errors);
    return Object.keys(errors).length === 0;
  }, [
    name,
    redirectUris,
    grantTypes,
    usesAuthorizationCode,
    homepageUrl,
    privacyPolicyUrl,
    termsOfServiceUrl,
    t,
  ]);

  const trimmedRedirectUris = useMemo(
    () => redirectUris.map((u) => u.trim()).filter(Boolean),
    [redirectUris]
  );
  const hasValidRedirect = trimmedRedirectUris.some((u) =>
    isValidOAuthRedirectUri(u)
  );

  const baseGeneralValid =
    Boolean(name.trim()) &&
    grantTypes.size > 0 &&
    (!usesAuthorizationCode || hasValidRedirect);

  const scopesRequirementMet =
    totalScopeCount === 0 || selectedScopes.size > 0;

  const usesClientCredentials = grantTypes.has('client_credentials');
  const limitProblem = usesClientCredentials
    ? clientCredentialsKnowledgeLimit.problem(knowledgeLimit, {
        limit: detail?.knowledgeLimit,
        hadClientCredentials:
          !!detail && parseGrantTypesFromDetail(detail.allowedGrantTypes).has('client_credentials'),
      })
    : isKnowledgeLimitValid(knowledgeLimit)
      ? null
      : 'knowledgeLimit.pickOne';
  const limitValid = limitProblem === null;

  const formStructurallyValid = baseGeneralValid && scopesRequirementMet && limitValid;

  const primaryDisabled =
    detailLoading ||
    !detail ||
    !clientId ||
    !formStructurallyValid ||
    !isDirty ||
    isSaving;

  const primaryTooltip = useMemo(() => {
    if (detailLoading || !detail || !clientId || isSaving) return undefined;
    if (!formStructurallyValid) {
      if (baseGeneralValid && !scopesRequirementMet) {
        return t('workspace.oauth2.create.errorScopeRequired');
      }
      if (baseGeneralValid && limitProblem) {
        return t(limitProblem);
      }
      return t('workspace.oauth2.manageApplication.saveDisabledInvalid');
    }
    if (!isDirty) {
      return t('workspace.oauth2.manageApplication.saveDisabledNoChanges');
    }
    return undefined;
  }, [
    detailLoading,
    detail,
    clientId,
    isSaving,
    formStructurallyValid,
    baseGeneralValid,
    scopesRequirementMet,
    limitProblem,
    isDirty,
    t,
  ]);

  const handleSave = useCallback(async () => {
    if (!clientId || !detail) return;
    if (totalScopeCount > 0 && selectedScopes.size === 0) {
      setActiveTab('scopes');
      return;
    }
    if (!validateForm()) {
      setActiveTab('general');
      return;
    }
    setIsSaving(true);
    try {
      const redirectUrisClean = usesAuthorizationCode
        ? redirectUris.map((u) => u.trim()).filter(Boolean)
        : [];
      const limitToSend = knowledgeLimitForApi(knowledgeLimit);
      const payload = {
        name: name.trim(),
        description: description.trim() || undefined,
        redirectUris: redirectUrisClean,
        allowedGrantTypes: Array.from(grantTypes) as OAuthGrantTypeValue[],
        allowedScopes: Array.from(selectedScopes),
        ...tokenLifetimesFromClient(detail),
        homepageUrl: optionalUrlOrEmpty(homepageUrl),
        privacyPolicyUrl: optionalUrlOrEmpty(privacyPolicyUrl),
        termsOfServiceUrl: optionalUrlOrEmpty(termsOfServiceUrl),
        isConfidential: detail.isConfidential ?? true,
        // Left out when unchanged: a stored limit the API would now refuse
        // (one naming nothing) must not stop an edit to another field.
        ...(!sameKnowledgeLimit(limitToSend, detail.knowledgeLimit) && {
          knowledgeLimit: limitToSend ?? null,
        }),
      };

      await Oauth2Api.updateOAuthClient(clientId, payload);
      const next = await Oauth2Api.getOAuthClient(clientId);

      setDetail(next);
      applyDetailToForm(next);
      setBaseline(
        buildSnapshot({
          name: next.name ?? '',
          description:
            typeof next.description === 'string'
              ? next.description
              : next.description ?? '',
          grantTypes: parseGrantTypesFromDetail(next.allowedGrantTypes),
          redirectUris: next.redirectUris?.length ? [...next.redirectUris] : [''],
          selectedScopes: new Set(next.allowedScopes ?? []),
          homepageUrl: oauthUrlFromDetail(next.homepageUrl),
          privacyPolicyUrl: oauthUrlFromDetail(next.privacyPolicyUrl),
          termsOfServiceUrl: oauthUrlFromDetail(next.termsOfServiceUrl),
          knowledgeLimit: selectionFromLimit(next.knowledgeLimit),
        })
      );

      addToast({
        variant: 'success',
        title: t('workspace.oauth2.manageApplication.saveSuccessTitle'),
        description: t('workspace.oauth2.manageApplication.saveSuccessDescription'),
        duration: 4000,
      });
      onSaved?.();
      onOpenChange(false);
    } catch (err: unknown) {
      toastApiFailure(err, t('workspace.oauth2.manageApplication.saveErrorTitle'));
    } finally {
      setIsSaving(false);
    }
  }, [
    clientId,
    detail,
    validateForm,
    redirectUris,
    name,
    description,
    grantTypes,
    selectedScopes,
    homepageUrl,
    privacyPolicyUrl,
    termsOfServiceUrl,
    applyDetailToForm,
    addToast,
    t,
    onSaved,
    onOpenChange,
    usesAuthorizationCode,
    totalScopeCount,
    knowledgeLimit,
  ]);

  const handleRegenerateSecret = useCallback(async () => {
    if (!clientId) return;
    setRegeneratingSecret(true);
    try {
      const res = await Oauth2Api.regenerateOAuthClientSecret(clientId);
      setNewClientSecret(res.clientSecret);
      setRegenerateDialogOpen(false);
      addToast({
        variant: 'success',
        title: t('workspace.oauth2.manageApplication.regenerateSuccessTitle'),
        description: res.message,
        duration: 6000,
      });
    } catch (err: unknown) {
      toastApiFailure(err, t('workspace.oauth2.manageApplication.regenerateErrorTitle'));
    } finally {
      setRegeneratingSecret(false);
    }
  }, [clientId, addToast, t]);

  const handleConfirmRevokeTokens = useCallback(async () => {
    if (!clientId) return;
    setIsRevokingTokens(true);
    try {
      await Oauth2Api.revokeOAuthClientTokens(clientId);
      setRevokeDialogOpen(false);
      addToast({
        variant: 'success',
        title: t('workspace.oauth2.manageApplication.revokeSuccessTitle'),
        description: t('workspace.oauth2.manageApplication.revokeSuccessDescription'),
        duration: 5000,
      });
      onSaved?.();
    } catch (err: unknown) {
      toastApiFailure(err, t('workspace.oauth2.manageApplication.revokeErrorTitle'));
    } finally {
      setIsRevokingTokens(false);
    }
  }, [clientId, addToast, t, onSaved]);

  const handleConfirmDeleteApp = useCallback(async () => {
    if (!clientId) return;
    setIsDeletingApp(true);
    try {
      await Oauth2Api.deleteOAuthClient(clientId);
      setDeleteDialogOpen(false);
      addToast({
        variant: 'success',
        title: t('workspace.oauth2.manageApplication.deleteSuccessTitle'),
        description: t('workspace.oauth2.manageApplication.deleteSuccessDescription'),
        duration: 5000,
      });
      onOpenChange(false);
      onSaved?.();
    } catch (err: unknown) {
      toastApiFailure(err, t('workspace.oauth2.manageApplication.deleteErrorTitle'));
    } finally {
      setIsDeletingApp(false);
    }
  }, [clientId, addToast, t, onOpenChange, onSaved]);

  const handleActivateApplication = useCallback(async () => {
    if (!clientId || !detail || detail.status !== 'suspended') return;
    setStatusActionLoading(true);
    try {
      await Oauth2Api.activateOAuthClient(clientId);
      const next = await Oauth2Api.getOAuthClient(clientId);
      setDetail(next);
      addToast({
        variant: 'success',
        title: t('workspace.oauth2.manageApplication.activateSuccessTitle'),
        duration: 5000,
      });
      onSaved?.();
    } catch (err: unknown) {
      toastApiFailure(err, t('workspace.oauth2.manageApplication.activateErrorTitle'));
    } finally {
      setStatusActionLoading(false);
    }
  }, [clientId, detail, addToast, t, onSaved]);

  const handleConfirmSuspend = useCallback(async () => {
    if (!clientId || !detail || detail.status === 'suspended') return;
    setStatusActionLoading(true);
    try {
      await Oauth2Api.suspendOAuthClient(clientId);
      setSuspendDialogOpen(false);
      const next = await Oauth2Api.getOAuthClient(clientId);
      setDetail(next);
      addToast({
        variant: 'success',
        title: t('workspace.oauth2.manageApplication.suspendSuccessTitle'),
        duration: 5000,
      });
      onSaved?.();
    } catch (err: unknown) {
      toastApiFailure(err, t('workspace.oauth2.manageApplication.suspendErrorTitle'));
    } finally {
      setStatusActionLoading(false);
    }
  }, [clientId, detail, addToast, t, onSaved]);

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

  const oauthClientIdDisplay = detail?.clientId ?? '';

  // Outside the creator-only fieldset for anyone else: a disabled fieldset would switch the picker off too.
  const unboundIdentity = needsServiceAccount && (
      <Notice tone="warning" mt="3">
        <Flex direction="column" gap="2" align="start">
          <Text size="2">{t('workspace.oauth2.manageApplication.identityUnboundNote')}</Text>
          {!canBindServiceAccount ? (
            <Text size="2">{t('workspace.oauth2.manageApplication.identityAdminOnly')}</Text>
          ) : serviceAccountsError !== null ? (
            <Flex align="center" gap="2" wrap="wrap" role="alert">
              <Text size="2">{serviceAccountsError}</Text>
              <Button intent="secondary" size="sm" type="button" onClick={retryServiceAccounts}>
                {t('workspace.oauth2.create.serviceAccountRetry')}
              </Button>
            </Flex>
          ) : serviceAccounts === null ? (
            <Text size="1">{t('workspace.oauth2.create.serviceAccountLoading')}</Text>
          ) : serviceAccounts.length === 0 ? (
            <Text size="2">{t('workspace.oauth2.create.serviceAccountNone')}</Text>
          ) : (
            <Flex align="center" gap="2" wrap="wrap">
              <Select.Root value={chosenServiceAccountId} onValueChange={setChosenServiceAccountId}>
                <Select.Trigger
                  placeholder={t('workspace.oauth2.create.serviceAccountPlaceholder')}
                  aria-label={t('workspace.oauth2.create.serviceAccountHeading')}
                />
                <Select.Content>
                  {serviceAccounts.map((a) => (
                    <Select.Item key={a.id} value={a.id}>
                      {a.fullName} ({a.email})
                    </Select.Item>
                  ))}
                </Select.Content>
              </Select.Root>
              <Button
                type="button"
                loading={bindingIdentity}
                disabled={!chosenServiceAccountId}
                onClick={() => void bindServiceAccount()}
              >
                {t('workspace.oauth2.manageApplication.identityBindAction')}
              </Button>
            </Flex>
          )}
          {canBindServiceAccount && (
            <Text size="1">
              {t('workspace.oauth2.manageApplication.identityBindRevokes')}{' '}
              {t('workspace.oauth2.manageApplication.identityBindHolder')}
            </Text>
          )}
        </Flex>
      </Notice>
  );

  return (
    <>
      <WorkspaceRightPanel
        open={open && Boolean(clientId)}
        onOpenChange={onOpenChange}
        title={t('workspace.oauth2.manageApplication.panelTitle')}
        icon={<MaterialIcon name="vpn_key" size={20} color="var(--text-primary)" />}
        headerActions={documentationAction}
        hideFooter={activeTab === 'advanced' || !isCreator}
        primaryLabel={t('workspace.oauth2.manageApplication.saveChanges')}
        secondaryLabel={t('workspace.oauth2.create.cancel')}
        primaryDisabled={primaryDisabled}
        primaryLoading={isSaving}
        primaryTooltip={primaryTooltip}
        onPrimaryClick={() => void handleSave()}
        onSecondaryClick={handleClose}
      >
        {detailLoading && (
          <ListSkeleton
            variant="two-line"
            count={4}
            statusLabel={t('workspace.oauth2.manageApplication.loadingDetail')}
          />
        )}

        {!detailLoading && detailError && <LoadFailed title={detailError} onRetry={() => setLoadAttempt((n) => n + 1)} />}

        {!detailLoading && !detailError && detail && (
          <Tabs.Root
            value={activeTab}
            onValueChange={(v) =>
              setActiveTab(v as 'general' | 'scopes' | 'granular' | 'advanced')
            }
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
              <Tabs.Trigger value="advanced">
                {t('workspace.oauth2.manageApplication.tabAdvanced')}
              </Tabs.Trigger>
            </AnimatedTabsList>

            {!isCreator && (
              <Text as="p" size="2" style={{ color: 'var(--text-secondary)', marginBottom: 'var(--space-3)' }}>
                {t(
                  canBindServiceAccount
                    ? 'workspace.oauth2.manageApplication.creatorOnlyNoticeAccount'
                    : 'workspace.oauth2.manageApplication.creatorOnlyNotice'
                )}
              </Text>
            )}

            <Tabs.Content value="general">
              <Flex direction="column" gap="4">
                <Card surface="subtle">
                  <Flex direction="column" gap="2">
                    <Text
                      size="2"
                      weight="medium"
                      style={{ color: 'var(--text-primary)' }}
                    >
                      {t('workspace.oauth2.manageApplication.aboutHeading')}
                    </Text>
                    <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                      {t('workspace.oauth2.manageApplication.aboutHelper')}
                    </Text>
                    <CopyField
                      value={oauthClientIdDisplay}
                      aria-label={t('workspace.oauth2.manageApplication.aboutHeading')}
                      copyLabel={t('workspace.oauth2.manageApplication.copyClientIdAria')}
                    />
                  </Flex>
                </Card>

                {isCreator && (
                  <Card surface="subtle">
                    <Flex direction="column" gap="2">
                      <Text
                        size="2"
                        weight="medium"
                        style={{ color: 'var(--text-primary)' }}
                      >
                        {t('workspace.oauth2.manageApplication.clientSecretsHeading')}
                      </Text>
                      <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                        {t('workspace.oauth2.manageApplication.clientSecretsHelper')}
                      </Text>
                      <Button
                        intent="secondary"
                        type="button"
                        icon="refresh"
                        loading={regeneratingSecret}
                        loadingLabel={t('workspace.oauth2.manageApplication.generatingSecret')}
                        style={{ alignSelf: 'flex-start' }}
                        onClick={() => setRegenerateDialogOpen(true)}
                      >
                        {t('workspace.oauth2.manageApplication.generateSecret')}
                      </Button>
                      {newClientSecret && (
                        <Flex direction="column" gap="1" style={{ marginTop: 'var(--space-2)' }}>
                          <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
                            {t('workspace.oauth2.manageApplication.newSecretLabel')}
                          </Text>
                          <CopyField
                            value={newClientSecret}
                            aria-label={t('workspace.oauth2.manageApplication.newSecretLabel')}
                            copyLabel={t('workspace.oauth2.manageApplication.copySecretAria')}
                          />
                        </Flex>
                      )}
                    </Flex>
                  </Card>
                )}

                {!isCreator && unboundIdentity}

                <fieldset disabled={!isCreator} style={EDITABLE_FIELDSET_STYLE}>
                  <Card surface="subtle">
                    <FormField
                      label={t('workspace.oauth2.create.appNameLabel')}
                      required
                      error={generalErrors.name}
                    >
                      <FormFieldTextField
                        size="2"
                        placeholder={t('workspace.oauth2.create.appNamePlaceholder')}
                        value={name}
                        onChange={(e) => setName(e.target.value)}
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
                    {generalErrors.grants && (
                      <Text
                        size="1"
                        style={{ color: 'var(--red-a11)', marginTop: 4 }}
                      >
                        {generalErrors.grants}
                      </Text>
                    )}
                    <Flex wrap="wrap" gap="3" style={{ marginTop: 'var(--space-2)' }}>
                      {GRANT_OPTIONS.map((opt) => (
                        <Flex key={opt.value} align="center" gap="2" asChild>
                          <label style={{ cursor: 'pointer' }}>
                            <Checkbox
                              checked={grantTypes.has(opt.value)}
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
                    {grantTypes.has('client_credentials') && !needsServiceAccount && (
                      <Notice mt="3">{t('workspace.oauth2.manageApplication.identityBoundNote')}</Notice>
                    )}
                    {isCreator && unboundIdentity}
                  </Card>

                  {usesAuthorizationCode && (
                    <RedirectUrisField
                      uris={redirectUris}
                      onChange={setRedirectUris}
                      error={generalErrors.redirectUris}
                    />
                  )}

                  <Card surface="subtle">
                    <Flex direction="column" gap="3">
                      {generalErrors.optionalUrls && (
                        <Text size="1" style={{ color: 'var(--red-a11)' }}>
                          {generalErrors.optionalUrls}
                        </Text>
                      )}
                      <FormField
                        label={t('workspace.oauth2.create.homepageLabel')}
                        optional
                      >
                        <FormFieldTextField
                          size="2"
                          type="url"
                          placeholder={t('workspace.oauth2.create.urlPlaceholder')}
                          value={homepageUrl}
                          onChange={(e) => setHomepageUrl(e.target.value)}
                          style={{ width: '100%' }}
                        />
                      </FormField>
                      <FormField
                        label={t('workspace.oauth2.create.privacyLabel')}
                        optional
                      >
                        <FormFieldTextField
                          size="2"
                          type="url"
                          placeholder={t('workspace.oauth2.create.urlPlaceholder')}
                          value={privacyPolicyUrl}
                          onChange={(e) => setPrivacyPolicyUrl(e.target.value)}
                          style={{ width: '100%' }}
                        />
                      </FormField>
                      <FormField
                        label={t('workspace.oauth2.create.termsLabel')}
                        optional
                      >
                        <FormFieldTextField
                          size="2"
                          type="url"
                          placeholder={t('workspace.oauth2.create.urlPlaceholder')}
                          value={termsOfServiceUrl}
                          onChange={(e) => setTermsOfServiceUrl(e.target.value)}
                          style={{ width: '100%' }}
                        />
                      </FormField>
                    </Flex>
                  </Card>
                </fieldset>
              </Flex>
            </Tabs.Content>

            <Tabs.Content value="scopes">
              <fieldset disabled={!isCreator} style={EDITABLE_FIELDSET_STYLE}>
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
                  loadingLabel={t('workspace.oauth2.create.scopesLoading')}
                />
              </fieldset>
            </Tabs.Content>

            <Tabs.Content value="granular">
              <fieldset disabled={!isCreator} style={EDITABLE_FIELDSET_STYLE}>
                <Card surface="subtle">
                  {usesClientCredentials ? (
                    <ClientCredentialsKnowledgeLimitField
                      appName={name.trim() || t('knowledgeLimit.app.thisApp')}
                      value={knowledgeLimit}
                      onChange={setKnowledgeLimit}
                      idPrefix="oauth-app-manage"
                      serviceAccountId={tokenIdentityUserId || undefined}
                    />
                  ) : (
                    <KnowledgeLimitChoice
                      appName={name.trim() || t('knowledgeLimit.app.thisApp')}
                      value={knowledgeLimit}
                      onChange={setKnowledgeLimit}
                      idPrefix="oauth-app-manage"
                      forApp
                    />
                  )}
                </Card>
              </fieldset>
            </Tabs.Content>

            <Tabs.Content value="advanced">
              <Flex direction="column" gap="4">
                <SettingsSection title={t('workspace.oauth2.manageApplication.advancedSectionTitle')}>
                  <SettingsItem title={t('workspace.oauth2.manageApplication.statusLabel')}>
                    <Badge tone={detail.status === 'suspended' ? 'warning' : 'success'}>
                      {detail.status === 'suspended'
                        ? t('workspace.oauth2.manageApplication.statusSuspended')
                        : t('workspace.oauth2.manageApplication.statusActive')}
                    </Badge>
                    <Button
                      intent="secondary"
                      type="button"
                      loading={statusActionLoading}
                      loadingLabel={t('workspace.oauth2.manageApplication.statusActionPending')}
                      onClick={() => {
                        if (detail.status === 'suspended') {
                          void handleActivateApplication();
                        } else {
                          setSuspendDialogOpen(true);
                        }
                      }}
                    >
                      {detail.status === 'suspended'
                        ? t('workspace.oauth2.manageApplication.activateApplicationButton')
                        : t('workspace.oauth2.manageApplication.suspendApplicationButton')}
                    </Button>
                  </SettingsItem>
                </SettingsSection>

                <SettingsSection gap="2" title={t('workspace.oauth2.manageApplication.dangerZoneLabel')}>
                  <SettingsItem
                    title={t('workspace.oauth2.manageApplication.revokeTokensTitle')}
                    description={t('workspace.oauth2.manageApplication.revokeTokensDescription')}
                  >
                    <Button intent="dangerQuiet" type="button" onClick={() => setRevokeDialogOpen(true)}>
                      {t('workspace.oauth2.manageApplication.revokeTokensButton')}
                    </Button>
                  </SettingsItem>
                  <SettingsItem
                    title={t('workspace.oauth2.manageApplication.deleteApplicationTitle')}
                    description={t('workspace.oauth2.manageApplication.deleteApplicationDescription')}
                  >
                    <Button intent="danger" type="button" onClick={() => setDeleteDialogOpen(true)}>
                      {t('workspace.oauth2.manageApplication.deleteApplicationButton')}
                    </Button>
                  </SettingsItem>
                </SettingsSection>
              </Flex>
            </Tabs.Content>
          </Tabs.Root>
        )}
      </WorkspaceRightPanel>

      <DestructiveTypedConfirmationDialog
        open={regenerateDialogOpen}
        onOpenChange={setRegenerateDialogOpen}
        heading={t('workspace.oauth2.manageApplication.generateSecret')}
        body={
          <>
            <Text size="2" style={{ color: 'var(--text-primary)', lineHeight: '20px' }}>
              {t('workspace.oauth2.manageApplication.regenerateTypedConfirmBodyLine1', {
                name: oauthAppDisplayName,
              })}
            </Text>
            <Text size="2" style={{ color: 'var(--text-primary)', lineHeight: '20px' }}>
              {t('workspace.oauth2.manageApplication.regenerateTypedConfirmBodyLine2')}
            </Text>
          </>
        }
        confirmationKeyword={regenerateConfirmationKeyword}
        confirmInputLabel={t('workspace.oauth2.manageApplication.typeKeywordToConfirm', {
          keyword: regenerateConfirmationKeyword,
        })}
        primaryButtonText={t('workspace.oauth2.manageApplication.regenerateConfirmAction')}
        cancelLabel={t('workspace.oauth2.create.cancel')}
        isLoading={regeneratingSecret}
        confirmLoadingLabel={t('workspace.oauth2.manageApplication.generatingSecret')}
        onConfirm={() => void handleRegenerateSecret()}
      />

      <DestructiveTypedConfirmationDialog
        open={revokeDialogOpen}
        onOpenChange={setRevokeDialogOpen}
        heading={t('workspace.oauth2.manageApplication.revokeTypedConfirmTitle')}
        body={
          <>
            <Text size="2" style={{ color: 'var(--text-primary)', lineHeight: '20px' }}>
              {t('workspace.oauth2.manageApplication.revokeTypedConfirmBodyLine1', {
                name: oauthAppDisplayName,
              })}
            </Text>
            <Text size="2" style={{ color: 'var(--text-primary)', lineHeight: '20px' }}>
              {t('workspace.oauth2.manageApplication.revokeTypedConfirmBodyLine2')}
            </Text>
          </>
        }
        confirmationKeyword={revokeConfirmationKeyword}
        confirmInputLabel={t('workspace.oauth2.manageApplication.typeKeywordToConfirm', {
          keyword: revokeConfirmationKeyword,
        })}
        primaryButtonText={t('workspace.oauth2.manageApplication.revokeConfirmAction')}
        cancelLabel={t('workspace.oauth2.create.cancel')}
        isLoading={isRevokingTokens}
        confirmLoadingLabel={t('workspace.oauth2.manageApplication.revoking')}
        onConfirm={() => void handleConfirmRevokeTokens()}
      />

      <DestructiveTypedConfirmationDialog
        open={deleteDialogOpen}
        onOpenChange={setDeleteDialogOpen}
        heading={t('workspace.oauth2.manageApplication.deleteTypedConfirmTitle')}
        body={
          <>
            <Text size="2" style={{ color: 'var(--text-primary)', lineHeight: '20px' }}>
              {t('workspace.oauth2.manageApplication.deleteTypedConfirmBodyLine1', {
                name: oauthAppDisplayName,
              })}
            </Text>
            <Text size="2" style={{ color: 'var(--text-primary)', lineHeight: '20px' }}>
              {t('workspace.oauth2.manageApplication.deleteTypedConfirmBodyLine2')}
            </Text>
            <Text size="2" style={{ color: 'var(--text-primary)', lineHeight: '20px' }}>
              {t('workspace.oauth2.manageApplication.deleteTypedConfirmBodyLine3')}
            </Text>
          </>
        }
        confirmationKeyword={deleteConfirmationKeyword}
        confirmInputLabel={t('workspace.oauth2.manageApplication.typeKeywordToConfirm', {
          keyword: deleteConfirmationKeyword,
        })}
        primaryButtonText={t('workspace.oauth2.manageApplication.deleteConfirmAction')}
        cancelLabel={t('workspace.oauth2.create.cancel')}
        isLoading={isDeletingApp}
        confirmLoadingLabel={t('workspace.oauth2.manageApplication.deletingApp')}
        onConfirm={() => void handleConfirmDeleteApp()}
      />

      <DestructiveTypedConfirmationDialog
        open={suspendDialogOpen}
        onOpenChange={setSuspendDialogOpen}
        heading={t('workspace.oauth2.manageApplication.suspendTypedConfirmTitle')}
        body={
          <>
            <Text size="2" style={{ color: 'var(--text-primary)', lineHeight: '20px' }}>
              {t('workspace.oauth2.manageApplication.suspendTypedConfirmBodyLine1', {
                name: oauthAppDisplayName,
              })}
            </Text>
            <Text size="2" style={{ color: 'var(--text-primary)', lineHeight: '20px' }}>
              {t('workspace.oauth2.manageApplication.suspendTypedConfirmBodyLine2')}
            </Text>
          </>
        }
        confirmationKeyword={OAUTH_SUSPEND_CONFIRMATION_KEYWORD}
        confirmInputLabel={t('workspace.oauth2.manageApplication.typeKeywordToConfirm', {
          keyword: OAUTH_SUSPEND_CONFIRMATION_KEYWORD,
        })}
        primaryButtonText={t('workspace.oauth2.manageApplication.suspendTypedConfirmAction')}
        cancelLabel={t('workspace.oauth2.create.cancel')}
        isLoading={statusActionLoading}
        confirmLoadingLabel={t('workspace.oauth2.manageApplication.suspendTypedConfirmSuspending')}
        onConfirm={() => void handleConfirmSuspend()}
      />
    </>
  );
}
