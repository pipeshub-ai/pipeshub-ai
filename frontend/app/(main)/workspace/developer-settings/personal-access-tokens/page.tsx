'use client';

import React, { Suspense, useCallback, useEffect, useRef, useState } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { IconButton } from '@/app/components/ui/icon-button';
import { useTranslation } from 'react-i18next';
import { useUserStore, selectIsProfileInitialized } from '@/lib/store/user-store';
import { Card } from '@/app/components/ui/card';
import { KnowledgeLimitSummary } from '@/app/components/knowledge-limit';
import {
  ConfirmationDialog,
  EntityDataTable,
  EntityEmptyState,
  EntityPageHeader,
  EntityTableFrame,
  type ColumnConfig,
} from '../../components';
import { LoadFailed } from '../../components/load-failed';
import { useToastStore } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { loadFailureText } from '@/app/(main)/workspace/components/load-failure-text';
import { asArray } from '@/lib/utils/safe';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { PAGE_INSET } from '@/app/components/ui/responsive';
import { PAGE_PADDING_TOP } from '../../components/settings-page-container';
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
  const tokenDates = (token: PatListItem) => [
    {
      key: 'created',
      label: t('workspace.personalAccessTokens.columnCreated'),
      value: formatDate(token.createdAt, i18n.language),
    },
    {
      key: 'expires',
      label: t('workspace.personalAccessTokens.columnExpires'),
      value: formatExpiry(token.expiresAt, i18n.language, t('workspace.personalAccessTokens.neverExpires')),
    },
    {
      key: 'lastUsed',
      label: t('workspace.personalAccessTokens.columnLastUsed'),
      value: token.lastUsedAt
        ? formatDate(token.lastUsedAt, i18n.language)
        : t('workspace.personalAccessTokens.neverUsed'),
    },
  ];

  const dateColumn = (key: 'created' | 'expires' | 'lastUsed', label: string): ColumnConfig<PatListItem> => ({
    key,
    label,
    width: '130px',
    render: (token) => (
      <Text size="2" className="figures" style={{ color: 'var(--text-secondary)' }}>
        {tokenDates(token).find((date) => date.key === key)?.value}
      </Text>
    ),
  });

  const columns: ColumnConfig<PatListItem>[] = [
    {
      key: 'name',
      label: t('workspace.personalAccessTokens.columnName'),
      minWidth: '220px',
      render: (token) => (
        <Flex direction="column" style={{ minWidth: 0 }}>
          <Text size="2" weight="medium" truncate title={token.name} style={{ color: 'var(--text-primary)' }}>
            {token.name}
          </Text>
          <KnowledgeLimitSummary limit={token.knowledgeLimit} />
        </Flex>
      ),
    },
    {
      key: 'scopes',
      label: t('workspace.personalAccessTokens.columnScopes'),
      width: '160px',
      render: (token) => (
        <Text size="2" truncate style={{ color: 'var(--text-secondary)' }}>
          {scopeSummary(token)}
        </Text>
      ),
    },
    dateColumn('created', t('workspace.personalAccessTokens.columnCreated')),
    dateColumn('expires', t('workspace.personalAccessTokens.columnExpires')),
    dateColumn('lastUsed', t('workspace.personalAccessTokens.columnLastUsed')),
  ];

  return (
    <Flex
      direction="column"
      style={{
        height: '100%',
        width: '100%',
        paddingInline: PAGE_INSET,
        // Same gap below the table frame as above the page title
        paddingBottom: PAGE_PADDING_TOP,
        boxSizing: 'border-box',
        minWidth: 0,
      }}
    >
      <EntityPageHeader
        title={t('workspace.personalAccessTokens.title')}
        subtitle={t('workspace.personalAccessTokens.subtitle')}
        ctaLabel={t('workspace.personalAccessTokens.newToken')}
        ctaIcon="add"
        onCtaClick={() => setCreatePanelOpen(true)}
      />

      {!isLoading && error ? (
        <LoadFailed title={error} onRetry={() => void fetchTokens()} />
      ) : !isLoading && tokens.length === 0 ? (
        <EntityEmptyState
          icon="vpn_key"
          title={t('workspace.personalAccessTokens.emptyTitle')}
          description={t('workspace.personalAccessTokens.emptyDescription')}
          ctaLabel={t('workspace.personalAccessTokens.newToken')}
          ctaIcon="add"
          onCtaClick={() => setCreatePanelOpen(true)}
        />
      ) : isMobile && !isLoading ? (
        <Flex direction="column" gap="3" className="enter-fade" style={{ minHeight: 0, overflow: 'auto' }}>
          {tokens.map((token) => (
            <Card key={token.id} style={{ flexShrink: 0 }}>
              <Flex direction="column" gap="2">
                <Flex direction="column" style={{ minWidth: 0 }}>
                  <Text size="2" weight="medium" style={{ color: 'var(--text-primary)', overflowWrap: 'anywhere' }}>
                    {token.name}
                  </Text>
                  <KnowledgeLimitSummary limit={token.knowledgeLimit} />
                </Flex>
                <Text size="1" style={{ color: 'var(--text-secondary)' }}>
                  {scopeSummary(token)}
                </Text>
                <Flex gap="4" wrap="wrap">
                  {tokenDates(token).map(({ key, label, value }) => (
                    <Text key={key} size="1" style={{ color: 'var(--text-secondary)' }}>
                      {label} {value}
                    </Text>
                  ))}
                </Flex>
                <Flex gap="2" wrap="wrap" mt="1">
                  <Button
                    intent="secondary"
                    type="button"
                    aria-label={t('workspace.personalAccessTokens.access.rowActionAria', { name: token.name })}
                    onClick={() => setAccessTargetId(token.id)}
                  >
                    {t('workspace.personalAccessTokens.access.rowAction')}
                  </Button>
                  <Button
                    intent="dangerQuiet"
                    type="button"
                    aria-label={t('workspace.personalAccessTokens.revokeAria', { name: token.name })}
                    onClick={() => setRevokeTarget(token)}
                  >
                    {t('workspace.personalAccessTokens.revoke.confirmButton')}
                  </Button>
                </Flex>
              </Flex>
            </Card>
          ))}
        </Flex>
      ) : (
        <EntityTableFrame fit>
          <EntityDataTable<PatListItem>
            columns={columns}
            data={tokens}
            getItemId={(token) => token.id}
            selectable={false}
            isLoading={isLoading}
            ariaLabel={t('workspace.personalAccessTokens.title')}
            renderRowActions={(token) => (
              <>
                <IconButton
                  icon="tune"
                  type="button"
                  tooltip={t('workspace.personalAccessTokens.access.rowActionTooltip')}
                  aria-label={t('workspace.personalAccessTokens.access.rowActionAria', { name: token.name })}
                  onClick={() => setAccessTargetId(token.id)}
                />
                <IconButton
                  intent="dangerGhost"
                  icon="delete"
                  type="button"
                  tooltip={t('workspace.personalAccessTokens.revoke.confirmButton')}
                  aria-label={t('workspace.personalAccessTokens.revokeAria', { name: token.name })}
                  onClick={() => setRevokeTarget(token)}
                />
              </>
            )}
          />
        </EntityTableFrame>
      )}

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
