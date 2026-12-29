'use client';

import { asArray } from '@/lib/utils/safe';
import { isSafeRedirectUrl } from '@/lib/utils/safe-redirect-url';
import { useEffect, useMemo, useRef, useState } from 'react';
import { useRouter, useSearchParams } from 'next/navigation';
import axios from 'axios';
import { Box, Checkbox, Flex, Separator, Text } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { IconTile } from '@/app/components/ui/icon-tile';
import { Notice } from '@/app/components/ui/notice';
import { StatusPage } from '@/app/components/feedback/status-page';
import type { CheckedState } from '@radix-ui/react-checkbox';
import { useTranslation } from 'react-i18next';

import { apiClient } from '@/lib/api';
import { apiErrorBody, oauthErrorMessage } from '@/lib/api/caught-api-error';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useAuthStore, switchToSignedInWorkspace } from '@/config';
import { LoadingScreen } from '@/app/components/ui/auth-guard';
import { KnowledgeLimitNotice } from '@/app/components/knowledge-limit/knowledge-limit-summary';
import type { KnowledgeLimit } from '@/app/components/knowledge-limit/knowledge-limit';
import { DecisionPage } from '@/app/(public)/components/decision-page';
import { Fold } from '@/app/components/ui/fold';

const OAUTH_AUTHORIZE_PATH = '/oauth/authorize';
const AUTHORIZE_API = '/api/v1/oauth2/authorize';

interface ScopeInfo {
  name: string;
  description: string;
  category: string;
}

interface AppInfo {
  name: string;
  description?: string;
  logoUrl?: string;
  homepageUrl?: string;
  privacyPolicyUrl?: string;
  isDynamic?: boolean;
  clientIdHost?: string;
  /** Who registered an app that was not dynamically registered. */
  registeredBy?: string;
  knowledgeLimit?: KnowledgeLimit;
}

interface ConsentData {
  app: AppInfo;
  scopes: ScopeInfo[];
  notGrantedScopes?: ScopeInfo[];
  user: {
    email: string;
    name?: string;
  };
  workspace?: {
    name: string;
  };
  redirectUri: string;
  state?: string;
}

interface AuthorizeResponse {
  requiresConsent?: boolean;
  consentData?: ConsentData;
  codeChallenge?: string;
  codeChallengeMethod?: string;
  redirectUrl?: string;
  error?: string;
  error_description?: string;
}

// OIDC needs openid for the ID token and /userinfo, so the person cannot untick it.
const REQUIRED_SCOPES = new Set<string>(['openid']);

function normalizeScopeForPost(scopeFromUrl: string | null): string {
  if (!scopeFromUrl) return '';
  return scopeFromUrl.replace(/\+/g, ' ').trim();
}

/** Extract OAuth error code from an Axios error response (e.g. "invalid_scope"). */
function extractOAuthErrorCode(data: unknown): string | null {
  if (
    typeof data === 'object' &&
    data !== null &&
    'error' in data &&
    typeof (data as { error?: string }).error === 'string'
  ) {
    return (data as { error: string }).error;
  }
  return null;
}

/** Extract the OAuth error code from an error, if present. */
function errorCodeFromUnknown(raw: unknown): string | null {
  return extractOAuthErrorCode(apiErrorBody(raw));
}

/** The workspace that owns the app, sent when this tab's workspace is a different one. */
function appOrgIdFromUnknown(raw: unknown): string | null {
  const data = apiErrorBody(raw);
  if (
    typeof data === 'object' &&
    data !== null &&
    'org_id' in data &&
    typeof (data as { org_id?: string }).org_id === 'string'
  ) {
    return (data as { org_id: string }).org_id;
  }
  return null;
}

/** Parse OAuth error params from a redirect URL, if any. */
function extractErrorFromRedirectUrl(
  url: string
): { code: string; description: string } | null {
  try {
    const parsed = new URL(url);
    const error = parsed.searchParams.get('error');
    if (!error) return null;
    const description =
      parsed.searchParams.get('error_description') || error;
    return { code: error, description };
  } catch {
    return null;
  }
}

type ConsentOutcome =
  | { type: 'idle' }
  | { type: 'success'; redirectUrl: string; consent: 'granted' | 'denied' }
  | { type: 'error'; message: string };

export function OAuthAuthorizeView() {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const router = useRouter();
  const searchParams = useSearchParams();
  const isHydrated = useAuthStore((s) => s.isHydrated);
  const isAuthenticated = useAuthStore((s) => s.isAuthenticated);

  const [loading, setLoading] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');
  const [errorCode, setErrorCode] = useState('');
  const [outcome, setOutcome] = useState<ConsentOutcome>({ type: 'idle' });
  const [consentData, setConsentData] = useState<ConsentData | null>(null);
  const [codeChallenge, setCodeChallenge] = useState('');
  const [codeChallengeMethod, setCodeChallengeMethod] = useState('');
  const [reloadKey, setReloadKey] = useState(0);
  // Categories start collapsed; the count on each header shows what is ticked inside.
  const [openCategories, setOpenCategories] = useState<ReadonlySet<string>>(new Set());
  // Every requested scope starts ticked once the consent data loads; the person unticks what they don't want.
  const [ticked, setTicked] = useState<Set<string>>(() => new Set());
  const triedWorkspaceSwitchRef = useRef(false);

  const clientId = searchParams.get('client_id');
  const redirectUri = searchParams.get('redirect_uri');
  const scope = searchParams.get('scope');
  const state = searchParams.get('state');

  const queryParams = useMemo(() => {
    const p: Record<string, string> = {};
    searchParams.forEach((value, key) => {
      p[key] = value;
    });
    return p;
  }, [searchParams]);

  const returnToPath = useMemo(() => {
    const q = searchParams.toString();
    return q ? `${OAUTH_AUTHORIZE_PATH}?${q}` : OAUTH_AUTHORIZE_PATH;
  }, [searchParams]);

  // Redirect unauthenticated users to login with returnTo (canonical OAuth path)
  useEffect(() => {
    if (!isHydrated) return;
    if (!isAuthenticated) {
      router.replace(`/login?returnTo=${encodeURIComponent(returnToPath)}`);
    }
  }, [isHydrated, isAuthenticated, router, returnToPath]);

  // Load consent data when authenticated and params are valid
  useEffect(() => {
    if (!isHydrated || !isAuthenticated) return;

    if (!clientId || !redirectUri) {
      setError(t('oauthConsent.missingParams'));
      setLoading(false);
      return;
    }

    const controller = new AbortController();
    let cancelled = false;

    (async () => {
      let retrying = false;
      setLoading(true);
      setError('');
      try {
        const { data } = await apiClient.get<AuthorizeResponse>(AUTHORIZE_API, {
          params: queryParams,
          signal: controller.signal,
          suppressErrorToast: true,
        });

        if (cancelled) return;

        if (data.redirectUrl) {
          // Check if the redirect URL carries OAuth error params (e.g. invalid_scope).
          // Show them on the consent page instead of silently redirecting.
          const redirectError = extractErrorFromRedirectUrl(data.redirectUrl);
          if (redirectError) {
            setErrorCode(redirectError.code);
            setError(redirectError.description);
          } else if (!isSafeRedirectUrl(data.redirectUrl)) {
            setError(t('oauthConsent.noRedirect'));
          } else {
            window.location.href = data.redirectUrl;
          }
          return;
        }

        if (data.error) {
          setErrorCode(data.error);
          setError(data.error_description || data.error);
          return;
        }

        if (data.requiresConsent && data.consentData) {
          setConsentData(data.consentData);
          setTicked(new Set(asArray(data.consentData.scopes).map((s) => s.name)));
          setCodeChallenge(data.codeChallenge ?? '');
          setCodeChallengeMethod(data.codeChallengeMethod ?? '');
        } else {
          setError(t('oauthConsent.noData'));
        }
      } catch (err) {
        if (axios.isCancel(err)) return;
        if (cancelled) return;
        // A new tab starts in the person's first workspace, which may not own the app.
        const appOrgId = appOrgIdFromUnknown(err);
        if (
          appOrgId &&
          !triedWorkspaceSwitchRef.current &&
          switchToSignedInWorkspace(appOrgId)
        ) {
          triedWorkspaceSwitchRef.current = true;
          retrying = true;
          setReloadKey((k) => k + 1);
          return;
        }
        const code = errorCodeFromUnknown(err);
        if (code) setErrorCode(code);
        setError(oauthErrorMessage(err, t('common.errorOccurred')));
      } finally {
        if (!cancelled && !retrying) setLoading(false);
      }
    })();

    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [isHydrated, isAuthenticated, clientId, redirectUri, queryParams, t, reloadKey]);

  const successRedirectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    if (outcome.type !== 'success') return;
    const url = outcome.redirectUrl;
    successRedirectTimerRef.current = setTimeout(() => {
      successRedirectTimerRef.current = null;
      window.location.assign(url);
    }, 1000);
    return () => {
      if (successRedirectTimerRef.current) {
        clearTimeout(successRedirectTimerRef.current);
        successRedirectTimerRef.current = null;
      }
    };
  }, [outcome]);

  const listedScopes = asArray(consentData?.scopes).map((s) => s.name);
  const tickedScopes = listedScopes.filter((name) => ticked.has(name));
  const toggleScopes = (items: ScopeInfo[], on: boolean) => {
    setTicked((prev) => {
      const next = new Set(prev);
      for (const { name } of items) {
        if (on) next.add(name);
        else if (!REQUIRED_SCOPES.has(name)) next.delete(name);
      }
      return next;
    });
  };
  // Grouped and ordered like the OAuth app form, so the person sees the same layout.
  const scopeGroups = Object.entries(
    asArray(consentData?.scopes).reduce<Record<string, ScopeInfo[]>>((acc, s) => {
      (acc[s.category] ??= []).push(s);
      return acc;
    }, {})
  ).sort(([a], [b]) => a.localeCompare(b));

  const handleConsent = async (consent: 'granted' | 'denied') => {
    if (!clientId || !redirectUri) return;
    // The server re-checks these against the app, so the person can only narrow the request.
    const postedScope =
      consent === 'granted' && listedScopes.length > 0
        ? tickedScopes.join(' ')
        : normalizeScopeForPost(scope);

    setSubmitting(true);
    try {
      const cc =
        codeChallenge || searchParams.get('code_challenge') || undefined;
      const ccm =
        codeChallengeMethod ||
        searchParams.get('code_challenge_method') ||
        undefined;

      const { data } = await apiClient.post<{ redirectUrl?: string }>(
        AUTHORIZE_API,
        {
          client_id: clientId,
          redirect_uri: redirectUri,
          scope: postedScope,
          state: state ?? '',
          code_challenge: cc,
          code_challenge_method: ccm,
          consent,
        },
        { suppressErrorToast: true }
      );

      if (data.redirectUrl && isSafeRedirectUrl(data.redirectUrl)) {
        setOutcome({ type: 'success', redirectUrl: data.redirectUrl, consent });
        return;
      }
      setOutcome({ type: 'error', message: t('oauthConsent.noRedirect') });
    } catch (err) {
      setOutcome({ type: 'error', message: oauthErrorMessage(err, t('common.errorOccurred')) });
    } finally {
      setSubmitting(false);
    }
  };

  if (!isHydrated) {
    return <LoadingScreen />;
  }

  if (!isAuthenticated) {
    return <LoadingScreen />;
  }

  if (loading) return <StatusPage loading title={t('oauthConsent.loading')} />;

  if (error) {
    const errorTitle =
      (errorCode && t(`oauthConsent.errorTitles.${errorCode}`, { defaultValue: '' })) || t('oauthConsent.errorTitle');
    const errorHint = errorCode ? t(`oauthConsent.errorHints.${errorCode}`, { defaultValue: '' }) : '';

    return (
      <StatusPage
        icon="error_outline"
        tone="danger"
        title={errorTitle}
        action={errorHint && <Notice tone="neutral" icon="info" style={{ textAlign: 'start' }}>{errorHint}</Notice>}
      >
        <Flex direction="column" align="center" gap="2">
          {error}
          {errorCode && <Badge tone="danger">{errorCode}</Badge>}
        </Flex>
      </StatusPage>
    );
  }

  if (!consentData) return <StatusPage icon="error_outline" title={t('oauthConsent.noData')} />;

  if (outcome.type === 'success') {
    const granted = outcome.consent === 'granted';
    const key = granted ? 'outcomeAllowed' : 'outcomeDenied';
    return (
      <StatusPage
        icon={granted ? 'check' : 'block'}
        tone={granted ? 'success' : 'neutral'}
        title={t(`oauthConsent.${key}Title`)}
      >
        <p style={{ margin: 0 }}>{t(`oauthConsent.${key}Line1`)}</p>
        <p style={{ margin: 0 }}>{t(`oauthConsent.${key}Line2`)}</p>
      </StatusPage>
    );
  }

  if (outcome.type === 'error') {
    return (
      <StatusPage
        icon="error_outline"
        tone="danger"
        title={t('oauthConsent.outcomeErrorTitle')}
        action={
          <Button intent="secondary" icon="refresh" onClick={() => setOutcome({ type: 'idle' })}>
            {t('oauthConsent.tryAgain')}
          </Button>
        }
      >
        {outcome.message}
      </StatusPage>
    );
  }

  const appName = consentData.app.name;
  const notGrantedScopes = consentData.notGrantedScopes ?? [];

  return (
    <DecisionPage
      title={
        <Flex align="center" gap="3">
          {consentData.app.logoUrl ? (
            <img
              src={consentData.app.logoUrl}
              alt=""
              style={{ width: 40, height: 40, borderRadius: 'var(--radius-3)', objectFit: 'cover', flexShrink: 0 }}
            />
          ) : (
            <IconTile size="lg" icon="settings_applications" />
          )}
          <span style={{ minWidth: 0 }}>{appName}</span>
        </Flex>
      }
      actions={
        <>
          <Button size="lg" intent="secondary" type="button" disabled={submitting} onClick={() => handleConsent('denied')}>
            {t('oauthConsent.deny')}
          </Button>
          <Button
            size="lg"
            type="button"
            loading={submitting}
            disabled={listedScopes.length > 0 && tickedScopes.length === 0}
            loadingLabel={t('oauthConsent.submitting')}
            onClick={() => handleConsent('granted')}
          >
        {t('oauthConsent.allow')}
      </Button>
        </>
      }
    >
      {consentData.app.isDynamic ? (
        <Notice tone="warning">{t('oauthConsent.unreviewedApp')}</Notice>
      ) : null}

      <Flex direction="column" gap="1" style={{ color: 'var(--text-secondary)', overflowWrap: 'anywhere' }}>
        {consentData.app.clientIdHost ? (
          <Text as="p" size="2">
            {t('oauthConsent.clientIdHost', { host: consentData.app.clientIdHost })}
          </Text>
        ) : null}
        {consentData.app.registeredBy ? (
          <Text as="p" size="2">
            {t('oauthConsent.registeredBy', { name: consentData.app.registeredBy })}
          </Text>
        ) : null}
        {/* In full, port included: a loopback redirect may use any port, so the host alone would not show which program gets the code. */}
        <Text as="p" size="2">
          {t('oauthConsent.redirectTo', { uri: consentData.redirectUri })}
        </Text>
      </Flex>

      <Separator size="4" />

      <Text as="div" size="2" style={{ color: 'var(--text-secondary)', overflowWrap: 'anywhere' }}>
        {t('oauthConsent.signedInAs', {
          display:
            consentData.user.name && consentData.user.email
              ? `${consentData.user.name} (${consentData.user.email})`
              : consentData.user.name || consentData.user.email,
        })}
        {consentData.workspace ? (
          <div>{t('oauthConsent.workspace', { name: consentData.workspace.name })}</div>
        ) : null}
      </Text>

      <Separator size="4" />

      <Text as="p" size="3" weight="medium">
        {t('oauthConsent.requestHeading')}
      </Text>

      <Box
        style={{
          // On phones the page scrolls instead of nesting a second scroll area.
          maxHeight: isMobile ? undefined : 320,
          overflowY: 'auto',
          display: 'flex',
          flexDirection: 'column',
          gap: 'var(--space-2)',
        }}
      >
        {scopeGroups.map(([category, items], index) => {
          const tickedInGroup = items.filter((i) => ticked.has(i.name)).length;
          const groupChecked: CheckedState =
            tickedInGroup === items.length ? true : tickedInGroup === 0 ? false : 'indeterminate';
          const open = openCategories.has(category);
          const bodyId = `oauth-consent-scopes-${index}`;
          const toggleOpen = () =>
            setOpenCategories((prev) => {
              const next = new Set(prev);
              if (!next.delete(category)) next.add(category);
              return next;
            });
          return (
            <Box
              key={category}
              p="3"
              style={{
                borderRadius: 'var(--radius-2)',
                border: '1px solid var(--border-subtle)',
                background: 'var(--surface-subtle)',
              }}
            >
              <Flex align="center" gap="2">
                <Text as="label" className="touch-hit" style={{ display: 'inline-flex', cursor: 'pointer' }}>
                  <Checkbox
                    aria-label={category}
                    checked={groupChecked}
                    onCheckedChange={(c) => toggleScopes(items, c === true)}
                    disabled={submitting}
                  />
                </Text>
                <button
                  type="button"
                  aria-expanded={open}
                  aria-controls={bodyId}
                  onClick={toggleOpen}
                  className="hover-fill"
                  style={{
                    appearance: 'none',
                    margin: 0,
                    padding: '0 var(--space-2)',
                    borderRadius: 'var(--radius-2)',
                    font: 'inherit',
                    display: 'flex',
                    alignItems: 'center',
                    gap: 'var(--space-2)',
                    flex: 1,
                    minWidth: 0,
                    minHeight: 32,
                    border: 'none',
                    background: 'transparent',
                    color: 'var(--text-primary)',
                    cursor: 'pointer',
                    textAlign: 'left',
                  }}
                >
                  <Text size="2" weight="medium" style={{ flex: 1, minWidth: 0 }}>
                    {category}
                  </Text>
                  <Text size="2" color="gray">
                    {tickedInGroup}/{items.length}
                  </Text>
                  <span aria-hidden style={{ display: 'inline-flex' }}>
                    <MaterialIcon
                      name="expand_more"
                      size={20}
                      color="var(--text-secondary)"
                      style={{ transform: open ? 'rotate(180deg)' : undefined, transition: 'transform var(--motion-micro) var(--motion-ease)' }}
                    />
                  </span>
                </button>
              </Flex>
              <Fold open={open}>
                <Flex id={bodyId} direction="column" gap="2" mt="3">
                  {items.map((scopeItem) => (
                    <Text as="label" key={scopeItem.name} style={{ cursor: 'pointer' }}>
                      <Flex align="start" gap="2" p="2" className="hover-fill" style={{ borderRadius: 'var(--radius-2)' }}>
                        <Checkbox
                          mt="1"
                          checked={ticked.has(scopeItem.name)}
                          onCheckedChange={(c) => toggleScopes([scopeItem], c === true)}
                          disabled={submitting || REQUIRED_SCOPES.has(scopeItem.name)}
                        />
                        <Flex direction="column" gap="1" style={{ minWidth: 0, flex: 1 }}>
                          <Text as="div" size="2" weight="medium">
                            {scopeItem.name}
                          </Text>
                          <Text as="div" size="2" color="gray">
                            {scopeItem.description}
                          </Text>
                        </Flex>
                      </Flex>
                    </Text>
                  ))}
                </Flex>
              </Fold>
            </Box>
          );
        })}
      </Box>

      {notGrantedScopes.length > 0 ? (
        <Flex direction="column" gap="2" width="100%">
          <Text as="p" size="2" color="gray">
            {t('oauthConsent.notGrantedHeading')}
          </Text>
          <Box
            style={{
              maxHeight: isMobile ? undefined : 200,
              overflowY: 'auto',
              display: 'flex',
              flexDirection: 'column',
              gap: 'var(--space-2)',
            }}
          >
            {notGrantedScopes.map((scopeItem) => (
              <Flex
                key={scopeItem.name}
                direction="column"
                gap="1"
                align="start"
                p="3"
                width="100%"
                style={{
                  borderRadius: 'var(--radius-2)',
                  border: '1px dashed var(--border-subtle)',
                }}
              >
                <Text as="div" size="2" color="gray" style={{ width: '100%' }}>
                  {scopeItem.name}
                </Text>
                <Text as="div" size="1" color="gray" style={{ width: '100%' }}>
                  {scopeItem.description}
                </Text>
              </Flex>
            ))}
          </Box>
          {/* Dynamically registered apps are hidden from Developer Settings, so nobody can add scopes to them. */}
          {consentData.app.isDynamic ? null : (
            <Text as="p" size="2" color="gray">
              {t('oauthConsent.notGrantedOwnerHint')}
            </Text>
          )}
          {notGrantedScopes.some((s) => s.name === 'offline_access') ? (
            <Notice tone="warning">{t('oauthConsent.notGrantedOfflineAccess')}</Notice>
          ) : null}
        </Flex>
      ) : null}

      <KnowledgeLimitNotice appName={appName} limit={consentData.app.knowledgeLimit} />

      <Separator size="4" />

      <Text size="2" color="gray">
        {t('oauthConsent.legalNotice', { appName })}
        {consentData.app.privacyPolicyUrl &&
        isSafeRedirectUrl(consentData.app.privacyPolicyUrl) ? (
          <>
            {' '}
            <a
              href={consentData.app.privacyPolicyUrl}
              target="_blank"
              rel="noopener noreferrer"
            >
              {t('oauthConsent.privacyPolicy')}
            </a>
          </>
        ) : null}
      </Text>
    </DecisionPage>
  );
}
