'use client';

import { useEffect, useMemo, useState } from 'react';
import { useRouter, useSearchParams } from 'next/navigation';
import { Flex, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Notice } from '@/app/components/ui/notice';
import { StatusPage } from '@/app/components/feedback/status-page';
import { useTranslation } from 'react-i18next';

import { apiClient } from '@/lib/api';
import { apiErrorCode, oauthErrorMessage } from '@/lib/api/caught-api-error';
import { useAuthStore } from '@/config';
import { LoadingScreen } from '@/app/components/ui/auth-guard';
import { DecisionPage } from '../../components/decision-page';

const SLACK_LINK_PATH = '/slack/link';
const INSPECT_API = '/api/v1/configurationManager/slack-bot/identity-links/requests/inspect';
const DECIDE_API = '/api/v1/configurationManager/slack-bot/identity-links/requests/decide';

export interface SlackLinkContext {
  slack: { teamId: string; userId: string; name: string | null };
  botName: string | null;
  expiresAt: string;
  account: { email: string; fullName: string | null };
  alreadyLinkedToYou: boolean;
  linkedToAnotherAccount: boolean;
}

/** A link sent by another organisation's bot: said in the person's language (the server's words are the fallback). */
const OTHER_ORG_CODE = 'HTTP_SLACK_LINK_OTHER_ORG';

function errorMessageFromUnknown(err: unknown, t: (key: string) => string): string {
  if (apiErrorCode(err) === OTHER_ORG_CODE) return t('slackLink.otherOrg');
  return oauthErrorMessage(err, t('common.errorOccurred'));
}

/**
 * Where a Slack person, signed in to PipesHub, approves acting as their PipesHub account from Slack (ADR-SLACKID-01).
 * The page names both sides of the link before anything is bound.
 */
export function SlackLinkView() {
  const { t } = useTranslation();
  const router = useRouter();
  const searchParams = useSearchParams();
  const isHydrated = useAuthStore((s) => s.isHydrated);
  const isAuthenticated = useAuthStore((s) => s.isAuthenticated);

  const token = searchParams.get('token') ?? '';
  const [context, setContext] = useState<SlackLinkContext | null>(null);
  const [loading, setLoading] = useState(Boolean(token));
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState(token ? '' : t('slackLink.missingLink'));
  const [done, setDone] = useState<'approve' | 'deny' | null>(null);

  const returnToPath = useMemo(() => {
    const q = searchParams.toString();
    return q ? `${SLACK_LINK_PATH}?${q}` : SLACK_LINK_PATH;
  }, [searchParams]);

  useEffect(() => {
    if (isHydrated && !isAuthenticated) {
      router.replace(`/login?returnTo=${encodeURIComponent(returnToPath)}`);
    }
  }, [isHydrated, isAuthenticated, router, returnToPath]);

  useEffect(() => {
    if (!isHydrated || !isAuthenticated || !token) return;
    apiClient
      .post<SlackLinkContext>(INSPECT_API, { token }, { suppressErrorToast: true })
      .then(({ data }) => setContext(data))
      .catch((err) => setError(errorMessageFromUnknown(err, t)))
      .finally(() => setLoading(false));
  }, [isHydrated, isAuthenticated, token]);

  const decide = async (action: 'approve' | 'deny') => {
    setSubmitting(true);
    setError('');
    try {
      await apiClient.post(DECIDE_API, { token, action }, { suppressErrorToast: true });
      setDone(action);
    } catch (err) {
      setError(errorMessageFromUnknown(err, t));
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
        title={t(approved ? 'slackLink.doneTitle' : 'slackLink.deniedTitle')}
      >
        {t(approved ? 'slackLink.doneLine' : 'slackLink.deniedLine')}
      </StatusPage>
    );
  }

  if (loading) return <StatusPage loading title={t('slackLink.loading')} />;

  if (!context) {
    return (
      <StatusPage icon="link_off" tone="danger" title={t('slackLink.title')}>
        <span data-testid="slack-link-error">{error}</span>
      </StatusPage>
    );
  }

  const slackPerson = context.slack.name
    ? `${context.slack.name} (${context.slack.userId})`
    : context.slack.userId;
  const account = context.account.fullName
    ? `${context.account.fullName} (${context.account.email})`
    : context.account.email;

  return (
    <DecisionPage
      title={t('slackLink.title')}
      actions={
        <>
          <Button size="lg" intent="secondary" disabled={submitting} onClick={() => decide('deny')}>
            {t('slackLink.deny')}
          </Button>
          <Button size="lg" loading={submitting} onClick={() => decide('approve')}>
            {t('slackLink.approve')}
          </Button>
        </>
      }
    >
      <Flex direction="column" gap="2">
        <Text as="p" size="2" data-testid="slack-link-summary" style={{ overflowWrap: 'anywhere' }}>
          {t('slackLink.summary', { slackPerson, workspace: context.slack.teamId, account })}
        </Text>
        <Text as="p" size="2" style={{ color: 'var(--text-secondary)' }}>
          {t('slackLink.effect')}
        </Text>
      </Flex>
      <Notice tone="warning" title={context.linkedToAnotherAccount ? t('slackLink.replacesOther') : undefined}>
        {t('slackLink.onlyIfYou')}
      </Notice>
      {error && <Notice tone="danger" role="alert">{error}</Notice>}
    </DecisionPage>
  );
}
