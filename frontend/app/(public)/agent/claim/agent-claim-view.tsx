'use client';

import { asArray } from '@/lib/utils/safe';
import { useEffect, useMemo, useState } from 'react';
import { useRouter, useSearchParams } from 'next/navigation';
import { Flex, Text, TextField } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Notice } from '@/app/components/ui/notice';
import { StatusPage } from '@/app/components/feedback/status-page';
import { useTranslation } from 'react-i18next';

import { apiClient } from '@/lib/api';
import { oauthErrorMessage } from '@/lib/api/caught-api-error';
import { useAuthStore } from '@/config';
import { LoadingScreen } from '@/app/components/ui/auth-guard';
import { DecisionPage, ScopeList } from '../../components/decision-page';

const AGENT_CLAIM_PATH = '/agent/claim';
const VERIFY_API = '/api/v1/agent/identity/claim/verify';
const COMPLETE_API = '/api/v1/agent/identity/claim/complete';

interface ClaimContext {
  scopes: Array<{ name: string; description?: string }>;
  user: { email: string };
}

export function AgentClaimView() {
  const { t } = useTranslation();
  const router = useRouter();
  const searchParams = useSearchParams();
  const isHydrated = useAuthStore((s) => s.isHydrated);
  const isAuthenticated = useAuthStore((s) => s.isAuthenticated);

  const attemptToken = searchParams.get('claim_attempt_token') ?? '';
  const [context, setContext] = useState<ClaimContext | null>(null);
  const [userCode, setUserCode] = useState('');
  const [loading, setLoading] = useState(Boolean(attemptToken));
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState(attemptToken ? '' : t('agentClaim.missingLink'));
  const [done, setDone] = useState<'approve' | 'deny' | null>(null);

  const returnToPath = useMemo(() => {
    const q = searchParams.toString();
    return q ? `${AGENT_CLAIM_PATH}?${q}` : AGENT_CLAIM_PATH;
  }, [searchParams]);

  useEffect(() => {
    if (isHydrated && !isAuthenticated) {
      router.replace(`/login?returnTo=${encodeURIComponent(returnToPath)}`);
    }
  }, [isHydrated, isAuthenticated, router, returnToPath]);

  useEffect(() => {
    if (!isHydrated || !isAuthenticated || !attemptToken) return;
    apiClient
      .post<ClaimContext>(VERIFY_API, { claim_attempt_token: attemptToken }, { suppressErrorToast: true })
      .then(({ data }) => setContext(data))
      .catch((err) => setError(oauthErrorMessage(err, t('common.errorOccurred'))))
      .finally(() => setLoading(false));
  }, [isHydrated, isAuthenticated, attemptToken]);

  const decide = async (action: 'approve' | 'deny') => {
    setSubmitting(true);
    setError('');
    try {
      await apiClient.post(
        COMPLETE_API,
        {
          claim_attempt_token: attemptToken,
          user_code: userCode.trim(),
          action,
          // What this page showed: the approval records exactly these, or is refused if they changed since.
          scopes: asArray(context?.scopes).map((scope) => scope.name),
        },
        { suppressErrorToast: true },
      );
      setDone(action);
    } catch (err) {
      setError(oauthErrorMessage(err, t('common.errorOccurred')));
    } finally {
      setSubmitting(false);
    }
  };

  if (!isHydrated || !isAuthenticated) return <LoadingScreen />;

  if (done) {
    const approved = done === 'approve';
    return (
      <StatusPage
        icon={approved ? 'check' : 'block'}
        tone={approved ? 'success' : 'neutral'}
        title={t(approved ? 'agentClaim.doneTitle' : 'agentClaim.deniedTitle')}
      >
        {t(approved ? 'agentClaim.doneLine' : 'agentClaim.deniedLine')}
      </StatusPage>
    );
  }

  if (loading) return <StatusPage loading title={t('agentClaim.loading')} />;

  if (!context) {
    return (
      <StatusPage icon="link_off" tone="danger" title={t('agentClaim.title')}>
        {error}
      </StatusPage>
    );
  }

  return (
    <DecisionPage
      title={t('agentClaim.title')}
      actions={
        <>
          <Button size="lg" intent="secondary" disabled={submitting} onClick={() => decide('deny')}>
            {t('oauthConsent.deny')}
          </Button>
          <Button size="lg" loading={submitting} disabled={userCode.length !== 6} onClick={() => decide('approve')}>
            {t('agentClaim.approve')}
          </Button>
        </>
      }
    >
      <Text as="p" size="2" style={{ color: 'var(--text-secondary)', overflowWrap: 'anywhere' }}>
        {t('oauthConsent.signedInAs', { display: context.user.email })}
      </Text>
      <Notice tone="warning">{t('agentClaim.intro')}</Notice>
      <Flex direction="column" gap="2">
        <Text as="p" size="2" weight="medium">
          {t('agentClaim.scopesHeading')}
        </Text>
        <ScopeList scopes={asArray(context.scopes)} />
      </Flex>
      <TextField.Root
        size="3"
        inputMode="numeric"
        maxLength={6}
        placeholder="123456"
        value={userCode}
        onChange={(e) => setUserCode(e.target.value.replace(/\D/g, ''))}
        aria-label={t('agentClaim.codeLabel')}
        style={{ letterSpacing: '0.2em', fontVariantNumeric: 'tabular-nums' }}
      />
      {error && <Notice tone="danger" role="alert">{error}</Notice>}
    </DecisionPage>
  );
}
