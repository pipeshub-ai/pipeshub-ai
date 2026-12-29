'use client';

import { CardGridSkeleton } from '@/app/components/data-display/page-skeletons';
import React, { Suspense, useCallback, useEffect, useState } from 'react';
import { Box, Flex, Grid } from '@radix-ui/themes';
import { NoResults } from '@/app/components/ui/empty-state';
import { useTranslation } from 'react-i18next';
import {
  useUserStore,
  selectIsAdmin,
  selectIsProfileInitialized,
} from '@/lib/store/user-store';
import { PAGE_INSET } from '@/app/components/ui/responsive';
import { EntityEmptyState, EntityPageHeader, EntityPagination } from '../../components';
import { LoadFailed } from '../../components/load-failed';
import { WorkspaceDocsButton } from '../../components/workspace-docs-button';
import { loadFailureText } from '@/app/(main)/workspace/components/load-failure-text';
import { Oauth2Api } from './api';
import type { OAuthClient, OAuthClientsPagination } from './types';
import { CreateOAuthApplicationPanel } from './components/create-oauth-application-panel';
import { ManageOAuthApplicationPanel } from './components/manage-oauth-application-panel';
import { OAuthApplicationCard } from './components/oauth-application-card';
import { PAGE_PADDING_TOP } from '@/app/(main)/workspace/components/settings-page-container';

const GRID_COLUMNS = { initial: '1', sm: '2', lg: '3' } as const;

function Oauth2PageContent() {
  const { t } = useTranslation();
  const isProfileInitialized = useUserStore(selectIsProfileInitialized);
  const isAdmin = useUserStore(selectIsAdmin);

  const [clients, setClients] = useState<OAuthClient[]>([]);
  const [pagination, setPagination] = useState<OAuthClientsPagination | null>(null);
  const [page, setPage] = useState(1);
  const [limit, setLimit] = useState(20);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState('');
  const [debouncedSearchQuery, setDebouncedSearchQuery] = useState('');
  const [createPanelOpen, setCreatePanelOpen] = useState(false);
  const [managePanelOpen, setManagePanelOpen] = useState(false);
  const [manageClientId, setManageClientId] = useState<string | null>(null);

  useEffect(() => {
    const handle = window.setTimeout(() => {
      setPage(1);
      setDebouncedSearchQuery(searchQuery.trim());
    }, 400);

    return () => {
      window.clearTimeout(handle);
    };
  }, [searchQuery]);

  const fetchClients = useCallback(async () => {
    setIsLoading(true);
    setError(null);
    try {
      const data = await Oauth2Api.listOAuthClients({
        page,
        limit,
        search: debouncedSearchQuery || undefined,
      });
      setClients(data.data ?? []);
      setPagination(
        data.pagination ?? {
          page,
          limit,
          total: data.data?.length ?? 0,
          totalPages: 1,
        }
      );
    } catch (err: unknown) {
      setError(loadFailureText(t('workspace.oauth2.errorGeneric'), err));
    } finally {
      setIsLoading(false);
    }
  }, [page, limit, debouncedSearchQuery, t]);

  useEffect(() => {
    if (!isProfileInitialized) return;
    void fetchClients();
  }, [isProfileInitialized, fetchClients]);

  const handleNewApplication = useCallback(() => {
    setCreatePanelOpen(true);
  }, []);

  const handleLimitChange = useCallback((next: number) => {
    setPage(1);
    setLimit(next);
  }, []);

  const handleManageClient = useCallback((client: OAuthClient) => {
    setManageClientId(client.id);
    setManagePanelOpen(true);
  }, []);

  const handleManagePanelOpenChange = useCallback((open: boolean) => {
    setManagePanelOpen(open);
    if (!open) {
      setManageClientId(null);
    }
  }, []);

  const hasSearchQuery = debouncedSearchQuery.length > 0;
  const noSearchResults =
    !isLoading &&
    !error &&
    pagination !== null &&
    pagination.total === 0 &&
    hasSearchQuery;

  if (!isProfileInitialized) {
    return null;
  }

  const totalCount = pagination?.total ?? 0;

  const isEmpty =
    !isLoading && !error && pagination !== null && pagination.total === 0 && !hasSearchQuery;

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
        title={t('workspace.oauth2.title')}
        subtitle={t(isAdmin ? 'workspace.oauth2.subtitleAdmin' : 'workspace.oauth2.subtitle')}
        searchPlaceholder={t('workspace.oauth2.searchPlaceholder')}
        searchValue={searchQuery}
        onSearchChange={setSearchQuery}
        additionalActions={<WorkspaceDocsButton href="https://docs.pipeshub.com/developer/oauth2" />}
        ctaLabel={t('workspace.oauth2.newApplication')}
        ctaIcon="add"
        onCtaClick={handleNewApplication}
      />

      {isLoading ? (
        <CardGridSkeleton variant="oauth" columns={GRID_COLUMNS} />
      ) : error ? (
        <LoadFailed title={error} onRetry={() => void fetchClients()} />
      ) : isEmpty ? (
        <EntityEmptyState
          icon="vpn_key"
          title={t('workspace.oauth2.emptyTitle')}
          description={t('workspace.oauth2.emptyDescription')}
          ctaLabel={t('workspace.oauth2.newApplication')}
          ctaIcon="add"
          onCtaClick={handleNewApplication}
        />
      ) : (
        <Flex direction="column" gap="4" flexGrow="1" minHeight="0">
          <Box flexGrow="1" minHeight="0" overflow="auto">
            {noSearchResults ? (
              <NoResults title={t('workspace.oauth2.noSearchResults')} description={null} />
            ) : (
              <Grid columns={GRID_COLUMNS} gap="4" className="stagger">
                {clients.map((client) => (
                  <OAuthApplicationCard key={client.id} client={client} onManage={handleManageClient} />
                ))}
              </Grid>
            )}
          </Box>
          <EntityPagination
            page={page}
            limit={limit}
            totalCount={totalCount}
            onPageChange={setPage}
            onLimitChange={handleLimitChange}
          />
        </Flex>
      )}

      <CreateOAuthApplicationPanel
        open={createPanelOpen}
        onOpenChange={setCreatePanelOpen}
        onCreated={() => void fetchClients()}
        onOpenManage={(applicationId) => {
          setManageClientId(applicationId);
          setManagePanelOpen(true);
        }}
      />

      <ManageOAuthApplicationPanel
        open={managePanelOpen}
        onOpenChange={handleManagePanelOpenChange}
        clientId={manageClientId}
        onSaved={() => void fetchClients()}
      />
    </Flex>
  );
}

export default function Oauth2Page() {
  return (
    <Suspense fallback={null}>
      <Oauth2PageContent />
    </Suspense>
  );
}
