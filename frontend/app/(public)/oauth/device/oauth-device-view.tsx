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
import { KnowledgeLimitNotice } from '@/app/components/knowledge-limit/knowledge-limit-summary';
import type { KnowledgeLimit } from '@/app/components/knowledge-limit/knowledge-limit';

const OAUTH_DEVICE_PATH = '/oauth/device';
const VERIFY_API = '/api/v1/oauth2/device/verify';
const CONSENT_API = '/api/v1/oauth2/device/consent';

interface ScopeInfo {
  name: string;
  description: string;
  category: string;
}

interface ConsentData {
  app: { name: string; description?: string; isDynamic?: boolean; knowledgeLimit?: KnowledgeLimit };
  scopes: ScopeInfo[];
  user: { email: string; name?: string };
}

export function OAuthDeviceView() {
  const { t } = useTranslation();
  const router = useRouter();
  const searchParams = useSearchParams();
  const isHydrated = useAuthStore((s) => s.isHydrated);
  const isAuthenticated = useAuthStore((s) => s.isAuthenticated);

  const initialCode = searchParams.get('user_code') ?? '';
  const [userCode, setUserCode] = useState(initialCode);
  const [loading, setLoading] = useState(Boolean(initialCode));
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');
  const [consentData, setConsentData] = useState<ConsentData | null>(null);
  const [done, setDone] = useState<'granted' | 'denied' | null>(null);

  const returnToPath = useMemo(() => {
    const q = searchParams.toString();
    return q ? `${OAUTH_DEVICE_PATH}?${q}` : OAUTH_DEVICE_PATH;
  }, [searchParams]);

  useEffect(() => {
    if (!isHydrated) return;
    if (!isAuthenticated) {
      router.replace(`/login?returnTo=${encodeURIComponent(returnToPath)}`);
    }
  }, [isHydrated, isAuthenticated, router, returnToPath]);

  const lookup = async (code: string) => {
    setLoading(true);
    setError('');
    try {
      const { data } = await apiClient.post<{
        requiresConsent?: boolean;
        consentData?: ConsentData;
      }>(
        VERIFY_API,
        { user_code: code },
        { suppressErrorToast: true },
      );
      if (data.requiresConsent && data.consentData) {
        setConsentData(data.consentData);
      } else {
        setError(t('oauthConsent.noData'));
      }
    } catch (err) {
      setError(oauthErrorMessage(err, t('common.errorOccurred')));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (!isHydrated || !isAuthenticated || !initialCode) {
      if (!initialCode) setLoading(false);
      return;
    }
    void lookup(initialCode);
    // lookup on first authenticated landing with a code in the URL
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isHydrated, isAuthenticated, initialCode]);

  const handleConsent = async (consent: 'granted' | 'denied') => {
    setSubmitting(true);
    setError('');
    try {
      await apiClient.post(
        CONSENT_API,
        { user_code: userCode, consent },
        { suppressErrorToast: true },
      );
      setDone(consent);
    } catch (err) {
      setError(oauthErrorMessage(err, t('common.errorOccurred')));
    } finally {
      setSubmitting(false);
    }
  };

  if (!isHydrated || !isAuthenticated) {
    return <LoadingScreen />;
  }

  if (done) {
    const granted = done === 'granted';
    return (
      <StatusPage
        icon={granted ? 'check' : 'block'}
        tone={granted ? 'success' : 'neutral'}
        title={t(granted ? 'oauthDevice.doneTitle' : 'oauthDevice.deniedTitle')}
      >
        {t(granted ? 'oauthDevice.doneLine' : 'oauthDevice.deniedLine')}
      </StatusPage>
    );
  }

  if (loading) return <StatusPage loading title={t('oauthDevice.loading')} />;

  if (!consentData) {
    return (
      <DecisionPage key="code" title={t('oauthDevice.title')}>
        <Text as="p" size="2" style={{ color: 'var(--text-secondary)' }}>
          {t('oauthDevice.codeLabel')}
        </Text>
        <Notice tone="warning">{t('oauthDevice.phishingWarning')}</Notice>
        <TextField.Root
          size="3"
          placeholder={t('oauthDevice.codePlaceholder')}
          value={userCode}
          onChange={(e) => setUserCode(e.target.value)}
          aria-label={t('oauthDevice.codeLabel')}
          style={{ letterSpacing: '0.1em' }}
        />
        {error && <Notice tone="danger" role="alert">{error}</Notice>}
        <Button size="lg" onClick={() => lookup(userCode)} disabled={!userCode.trim()} style={{ width: '100%' }}>
          {t('oauthDevice.continue')}
        </Button>
      </DecisionPage>
    );
  }

  return (
    <DecisionPage
      key="consent"
      title={consentData.app.name}
      actions={
        <>
          <Button size="lg" intent="secondary" disabled={submitting} onClick={() => handleConsent('denied')}>
            {t('oauthConsent.deny')}
          </Button>
          <Button size="lg" loading={submitting} onClick={() => handleConsent('granted')}>
            {t('oauthConsent.allow')}
          </Button>
        </>
      }
    >
      <Notice tone="warning" title={consentData.app.isDynamic ? t('oauthConsent.unreviewedApp') : undefined}>
        {t('oauthDevice.phishingWarning')}
      </Notice>
      <Flex direction="column" gap="2">
        <Text as="p" size="2" weight="medium">
          {t('oauthConsent.requestHeading')}
        </Text>
        <ScopeList scopes={asArray(consentData.scopes)} />
      </Flex>
      <KnowledgeLimitNotice appName={consentData.app.name} limit={consentData.app.knowledgeLimit} />
      {error && <Notice tone="danger" role="alert">{error}</Notice>}
    </DecisionPage>
  );
}
