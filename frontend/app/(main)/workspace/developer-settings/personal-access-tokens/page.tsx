'use client';

import { ListTableSkeleton } from '@/app/components/data-display/page-skeletons';
import React, { Suspense, useCallback, useEffect, useRef, useState } from 'react';
import { Button, Flex, Heading, IconButton, Text, Tooltip } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { useUserStore, selectIsProfileInitialized } from '@/lib/store/user-store';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { KnowledgeLimitSummary } from '@/app/components/knowledge-limit';
import { EntityEmptyState, ConfirmationDialog } from '../../components';
import { useToastStore } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { loadFailureText } from '@/app/(main)/workspace/components/load-failure-text';
import { asArray } from '@/lib/utils/safe';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { pagePaddingX } from '@/app/components/ui/responsive';
import { PAGE_PADDING_TOP, usePagePaddingTop } from '../../components/settings-page-container';
import { PatApi } from './api';
import type { PatListItem } from './types';
import { CreatePatPanel } from './components/create-pat-panel';
import { EditPatAccessPanel } from './components/edit-pat-access-panel';
import { AgentSignIns } from './components/agent-sign-ins';

function formatDate(value: string, locale?: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleDateString(locale, {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
  });
}

// The backend stores "never expires" as a ~100-year expiry (OAuthAccessToken.expiresAt
// is required and TTL-indexed, so there's no literal null option). Anything decades out
// is that sentinel, not a real expiry a human picked.
const NEVER_EXPIRES_THRESHOLD_YEARS = 50;

function formatExpiry(value: string, locale: string | undefined, neverLabel: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const yearsOut = (date.getTime() - Date.now()) / (365.25 * 24 * 60 * 60 * 1000);
  if (yearsOut > NEVER_EXPIRES_THRESHOLD_YEARS) return neverLabel;
  return formatDate(value, locale);
}

function PersonalAccessTokensPageContent() {
  const { t, i18n } = useTranslation();
  const isMobile = useIsMobile();
  const pagePaddingTop = usePagePaddingTop(PAGE_PADDING_TOP);
  const isProfileInitialized = useUserStore(selectIsProfileInitialized);
  const addToast = useToastStore((s) => s.addToast);

  const [tokens, setTokens] = useState<PatListItem[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [createPanelOpen, setCreatePanelOpen] = useState(false);
  const [revokeTarget, setRevokeTarget] = useState<PatListItem | null>(null);
  // The id, not a copy of the row: the open panel then follows every update to
  // the list (a save, an Undo or a reload) instead of showing a stale limit.
  const [accessTargetId, setAccessTargetId] = useState<string | null>(null);
  const accessTarget = tokens.find((tok) => tok.id === accessTargetId) ?? null;
  const [isRevoking, setIsRevoking] = useState(false);

  // Bumped by every change the server confirms. A list read that started
  // before one is older than the row that change put on screen, so it is read
  // again: dropping it would also drop what it saw, such as a revoked token.
  const listVersion = useRef(0);

  const readTokens = useCallback(async () => {
    for (;;) {
      const started = listVersion.current;
      const data = await PatApi.listTokens();
      if (listVersion.current === started) return data.tokens ?? [];
    }
  }, []);

  const fetchTokens = useCallback(async () => {
    setIsLoading(true);
    setError(null);
    try {
      setTokens(await readTokens());
    } catch (err: unknown) {
      setError(loadFailureText(t('workspace.personalAccessTokens.errorGeneric'), err));
    } finally {
      setIsLoading(false);
    }
  }, [t, readTokens]);

  // A quiet re-read that keeps the list on screen, for when a change's outcome is unknown.
  const reloadTokens = useCallback(async () => {
    setTokens(await readTokens());
  }, [readTokens]);

  useEffect(() => {
    if (!isProfileInitialized) return;
    void fetchTokens();
  }, [isProfileInitialized, fetchTokens]);

  const handleRevoke = useCallback(async () => {
    if (!revokeTarget) return;
    setIsRevoking(true);
    try {
      await PatApi.revokeToken(revokeTarget.id);
      addToast({
        variant: 'success',
        title: t('workspace.personalAccessTokens.revoke.successTitle'),
        duration: 3000,
      });
      setRevokeTarget(null);
      void fetchTokens();
    } catch (err: unknown) {
      toastApiFailure(err, t('workspace.personalAccessTokens.revoke.errorTitle'));
    } finally {
      setIsRevoking(false);
    }
  }, [revokeTarget, addToast, t, fetchTokens]);

  // The server's answer is the whole row. Merging it instead would keep the old
  // limit when the new answer has none ("everything").
  const handleAccessSaved = useCallback((updated: PatListItem) => {
    listVersion.current += 1;
    setTokens((prev) => prev.map((tok) => (tok.id === updated.id ? updated : tok)));
  }, []);

  if (!isProfileInitialized) {
    return null;
  }

  const scopeSummary = (token: PatListItem): string =>
    asArray(token.scopes).length === 1
      ? token.scopes[0]
      : t('workspace.personalAccessTokens.scopeCount', { count: asArray(token.scopes).length });

  /** Created, Expires, Last used: table cells on wide screens, labelled pairs on a phone card. */
  const tokenDates = (token: PatListItem): [string, string][] => [
    [t('workspace.personalAccessTokens.columnCreated'), formatDate(token.createdAt, i18n.language)],
    [
      t('workspace.personalAccessTokens.columnExpires'),
      formatExpiry(token.expiresAt, i18n.language, t('workspace.personalAccessTokens.neverExpires')),
    ],
    [
      t('workspace.personalAccessTokens.columnLastUsed'),
      token.lastUsedAt
        ? formatDate(token.lastUsedAt, i18n.language)
        : t('workspace.personalAccessTokens.neverUsed'),
    ],
  ];

  const isEmpty = !isLoading && !error && tokens.length === 0;

  return (
    <Flex
      direction="column"
      style={{
        height: '100%',
        width: '100%',
        paddingInline: pagePaddingX(40),
        boxSizing: 'border-box',
        minWidth: 0,
      }}
    >
      <Flex
        justify="between"
        align="start"
        wrap="wrap"
        gap="3"
        style={{ paddingTop: pagePaddingTop, paddingBottom: 'var(--space-5)' }}
      >
        <Flex direction="column" gap="2" style={{ flex: '1 1 240px', minWidth: 0 }}>
          <Heading size="5" weight="medium" style={{ color: 'var(--slate-12)' }}>
            {t('workspace.personalAccessTokens.title')}
          </Heading>
          <Text size="2" style={{ color: 'var(--slate-11)' }}>
            {t('workspace.personalAccessTokens.subtitle')}
          </Text>
        </Flex>
        <Button
          size="2"
          className="touch-hit"
          style={{ cursor: 'pointer' }}
          onClick={() => setCreatePanelOpen(true)}
        >
          <MaterialIcon name="add" size={16} color="white" />
          {t('workspace.personalAccessTokens.newToken')}
        </Button>
      </Flex>

      <Flex direction="column" style={{ flex: 1, minHeight: 0, width: '100%' }}>
        {isLoading && (
          <Flex direction="column" style={{ paddingTop: 'var(--space-2)', paddingBottom: 'var(--space-4)' }}>
            <ListTableSkeleton flex={[2, 2, 1, 1, 1]} actionsWidth={72} rows={8} />
          </Flex>
        )}

        {!isLoading && error && (
          <Flex
            direction="column"
            align="center"
            justify="center"
            gap="3"
            style={{ flex: 1, padding: 'var(--space-6)' }}
          >
            <Text size="2" style={{ color: 'var(--red-11)', textAlign: 'center' }}>
              {error}
            </Text>
            <Button size="2" variant="soft" color="gray" onClick={() => void fetchTokens()}>
              {t('workspace.personalAccessTokens.retry')}
            </Button>
          </Flex>
        )}

        {!isLoading && !error && isEmpty && (
          <Flex
            direction="column"
            style={{ flex: 1, minHeight: 'min(60vh, 560px)', width: '100%' }}
          >
            <EntityEmptyState
              icon="vpn_key"
              title={t('workspace.personalAccessTokens.emptyTitle')}
              description={t('workspace.personalAccessTokens.emptyDescription')}
              ctaLabel={t('workspace.personalAccessTokens.newToken')}
              ctaIcon="add"
              onCtaClick={() => setCreatePanelOpen(true)}
            />
          </Flex>
        )}

        {!isLoading && !error && !isEmpty && (
          <Flex
            direction="column"
            style={{
              flex: 1,
              minHeight: 0,
              overflow: 'auto',
              paddingTop: 'var(--space-2)',
              paddingBottom: 'var(--space-4)',
            }}
          >
            <Flex
              direction="column"
              style={{
                border: '1px solid var(--olive-3)',
                borderRadius: 'var(--radius-3)',
                // Keeps its full height, so the box around it scrolls instead of this one cutting rows off.
                flexShrink: 0,
                overflowX: 'auto',
                overflowY: 'hidden',
              }}
            >
              {isMobile ? (
                tokens.map((token) => (
                  <Flex
                    key={token.id}
                    direction="column"
                    gap="2"
                    style={{ padding: 'var(--space-3) var(--space-4)', borderBottom: '1px solid var(--olive-3)' }}
                  >
                    <Flex direction="column" style={{ minWidth: 0 }}>
                      <Text size="2" weight="medium" style={{ color: 'var(--slate-12)', overflowWrap: 'anywhere' }}>
                        {token.name}
                      </Text>
                      <KnowledgeLimitSummary limit={token.knowledgeLimit} />
                    </Flex>
                    <Text size="1" style={{ color: 'var(--slate-11)' }}>
                      {scopeSummary(token)}
                    </Text>
                    <Flex gap="4" wrap="wrap">
                      {tokenDates(token).map(([label, value]) => (
                        <Text key={label} size="1" style={{ color: 'var(--slate-11)' }}>
                          <span style={{ color: 'var(--slate-11)' }}>{label}</span> {value}
                        </Text>
                      ))}
                    </Flex>
                    <Flex gap="2" wrap="wrap" style={{ marginTop: 'var(--space-1)' }}>
                      <Button
                        type="button"
                        variant="soft"
                        color="gray"
                        size="2"
                        aria-label={t('workspace.personalAccessTokens.access.rowActionAria', { name: token.name })}
                        onClick={() => setAccessTargetId(token.id)}
                        style={{ cursor: 'pointer', minHeight: 44 }}
                      >
                        {t('workspace.personalAccessTokens.access.rowAction')}
                      </Button>
                      <Button
                        type="button"
                        variant="soft"
                        color="red"
                        size="2"
                        aria-label={t('workspace.personalAccessTokens.revokeAria', { name: token.name })}
                        onClick={() => setRevokeTarget(token)}
                        style={{ cursor: 'pointer', minHeight: 44 }}
                      >
                        {t('workspace.personalAccessTokens.revoke.confirmButton')}
                      </Button>
                    </Flex>
                  </Flex>
                ))
              ) : (
              <Flex direction="column" style={{ minWidth: 720 }}>
              <Flex
                style={{
                  padding: 'var(--space-3) var(--space-4)',
                  backgroundColor: 'var(--olive-2)',
                  borderBottom: '1px solid var(--olive-3)',
                }}
              >
                <Text size="1" weight="medium" style={{ color: 'var(--slate-11)', flex: 2 }}>
                  {t('workspace.personalAccessTokens.columnName')}
                </Text>
                <Text size="1" weight="medium" style={{ color: 'var(--slate-11)', flex: 2 }}>
                  {t('workspace.personalAccessTokens.columnScopes')}
                </Text>
                <Text size="1" weight="medium" style={{ color: 'var(--slate-11)', flex: 1 }}>
                  {t('workspace.personalAccessTokens.columnCreated')}
                </Text>
                <Text size="1" weight="medium" style={{ color: 'var(--slate-11)', flex: 1 }}>
                  {t('workspace.personalAccessTokens.columnExpires')}
                </Text>
                <Text size="1" weight="medium" style={{ color: 'var(--slate-11)', flex: 1 }}>
                  {t('workspace.personalAccessTokens.columnLastUsed')}
                </Text>
                <Text
                  size="1"
                  weight="medium"
                  style={{ color: 'var(--slate-11)', width: 'calc(var(--space-8) + var(--space-5))', textAlign: 'right' }}
                >
                  {' '}
                </Text>
              </Flex>

              {tokens.map((token) => (
                <Flex
                  key={token.id}
                  align="center"
                  style={{
                    padding: 'var(--space-3) var(--space-4)',
                    borderBottom: '1px solid var(--olive-3)',
                  }}
                >
                  <Flex direction="column" style={{ flex: 2, minWidth: 0 }}>
                    <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
                      {token.name}
                    </Text>
                    <KnowledgeLimitSummary limit={token.knowledgeLimit} />
                  </Flex>
                  <Text size="2" style={{ color: 'var(--slate-11)', flex: 2 }}>
                    {scopeSummary(token)}
                  </Text>
                  {tokenDates(token).map(([label, value]) => (
                    <Text key={label} size="2" style={{ color: 'var(--slate-11)', flex: 1 }}>
                      {value}
                    </Text>
                  ))}
                  <Flex gap="1" style={{ width: 'calc(var(--space-8) + var(--space-5))', justifyContent: 'flex-end' }}>
                    <Tooltip content={t('workspace.personalAccessTokens.access.rowActionTooltip')}>
                      <IconButton
                        type="button"
                        variant="ghost"
                        color="gray"
                        size="2"
                        aria-label={t('workspace.personalAccessTokens.access.rowActionAria', {
                          name: token.name,
                        })}
                        onClick={() => setAccessTargetId(token.id)}
                        style={{ cursor: 'pointer' }}
                      >
                        <MaterialIcon name="tune" size={18} color="var(--slate-11)" />
                      </IconButton>
                    </Tooltip>
                    <IconButton
                      type="button"
                      variant="ghost"
                      color="red"
                      size="2"
                      aria-label={t('workspace.personalAccessTokens.revokeAria', {
                        name: token.name,
                      })}
                      onClick={() => setRevokeTarget(token)}
                      style={{ cursor: 'pointer' }}
                    >
                      <MaterialIcon name="delete" size={18} color="var(--red-11)" />
                    </IconButton>
                  </Flex>
                </Flex>
              ))}
              </Flex>
              )}
            </Flex>
          </Flex>
        )}
      </Flex>

      <AgentSignIns />

      <EditPatAccessPanel
        token={accessTarget}
        onOpenChange={(open) => {
          if (!open) setAccessTargetId(null);
        }}
        onSaved={handleAccessSaved}
        onReload={reloadTokens}
      />

      <CreatePatPanel
        open={createPanelOpen}
        onOpenChange={setCreatePanelOpen}
        onCreated={() => void fetchTokens()}
      />

      <ConfirmationDialog
        open={revokeTarget !== null}
        onOpenChange={(open) => {
          if (!open) setRevokeTarget(null);
        }}
        title={t('workspace.personalAccessTokens.revoke.confirmTitle')}
        message={t('workspace.personalAccessTokens.revoke.confirmMessage', {
          name: revokeTarget?.name ?? '',
        })}
        confirmLabel={t('workspace.personalAccessTokens.revoke.confirmButton')}
        confirmVariant="danger"
        isLoading={isRevoking}
        confirmLoadingLabel={t('workspace.personalAccessTokens.revoke.confirmLoading')}
        onConfirm={() => void handleRevoke()}
      />
    </Flex>
  );
}

export default function PersonalAccessTokensPage() {
  return (
    <Suspense fallback={null}>
      <PersonalAccessTokensPageContent />
    </Suspense>
  );
}
