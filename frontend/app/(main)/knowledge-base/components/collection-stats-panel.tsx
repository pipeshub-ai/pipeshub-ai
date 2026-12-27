'use client';

import React, { useCallback, useState, useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import { useRouter } from 'next/navigation';
import { WorkspaceRightPanel } from '@/app/(main)/workspace/components/workspace-right-panel';
import { MaterialIcon } from '@/app/components/ui';
import { IndexingStatsPanel } from '@/app/components/indexing-stats/indexing-stats-panel';
import { useKnowledgeBaseStore } from '../store';
import { KnowledgeBaseApi } from '../api';
import { refusalMessage } from '@/lib/api/api-error';
import { kbSessionToken } from '../utils/kb-session';
import { useToastStore } from '@/lib/store/toast-store';
import { usePollWhile } from '@/lib/hooks/use-poll-while';
import type { IndexingStatus } from '../types';

export function CollectionStatsPanel() {
  const { t } = useTranslation();
  const router = useRouter();
  const collectionStatsPanel = useKnowledgeBaseStore((s) => s.collectionStatsPanel);
  const closeCollectionStatsPanel = useKnowledgeBaseStore((s) => s.closeCollectionStatsPanel);
  const collectionStats = useKnowledgeBaseStore((s) => s.collectionStats);
  const setCollectionStats = useKnowledgeBaseStore((s) => s.setCollectionStats);
  const setCollectionStatsLoading = useKnowledgeBaseStore((s) => s.setCollectionStatsLoading);
  const collectionStatsLoading = useKnowledgeBaseStore((s) => s.collectionStatsLoading);
  const addToast = useToastStore((s) => s.addToast);

  const [isRefreshBusy, setIsRefreshBusy] = useState(false);
  const [isReindexFailedBusy, setIsReindexFailedBusy] = useState(false);
  const [isManualIndexBusy, setIsManualIndexBusy] = useState(false);
  const [isRetryClassificationBusy, setIsRetryClassificationBusy] = useState(false);
  const [isRetryEntitiesBusy, setIsRetryEntitiesBusy] = useState(false);

  const collectionId = collectionStatsPanel.collectionId;
  const collectionName = collectionStatsPanel.collectionName;
  const stats = collectionId ? collectionStats[collectionId] : null;

  const fetchStats = useCallback(
    async (force = false) => {
      if (!collectionId) return;
      const existingStats = collectionStats[collectionId];
      if (!force && existingStats) return;
      const stillSignedIn = kbSessionToken();
      try {
        setCollectionStatsLoading(true);
        const response = await KnowledgeBaseApi.getCollectionStats(collectionId);
        if (!stillSignedIn()) return;
        if (response.success && response.data) {
          setCollectionStats(collectionId, response.data);
        }
      } catch (error) {
        if (!stillSignedIn()) return;
        console.error('Failed to fetch collection stats', { collectionId, error });
        addToast({
          variant: 'error',
          title: t('collections.stats.fetchError', { defaultValue: 'Failed to load indexing stats' }),
        });
      } finally {
        if (stillSignedIn()) setCollectionStatsLoading(false);
      }
    },
    [collectionId, collectionStats, setCollectionStats, setCollectionStatsLoading, addToast, t]
  );

  const inFlight = [stats?.stats.indexingStatus, stats?.stats.extractionStatus, stats?.stats.entitiesStatus].some(
    (counts) => (counts?.QUEUED ?? 0) + (counts?.IN_PROGRESS ?? 0) > 0
  );
  const watchStats = usePollWhile(collectionStatsPanel.open && inFlight, async () => {
    if (!collectionId) return;
    const stillSignedIn = kbSessionToken();
    const response = await KnowledgeBaseApi.getCollectionStats(collectionId, { suppressErrorToast: true });
    if (stillSignedIn() && response.success && response.data) setCollectionStats(collectionId, response.data);
  });

  useEffect(() => {
    if (collectionStatsPanel.open && collectionId) {
      void fetchStats(true);
    }
  }, [collectionStatsPanel.open, collectionId]);

  const handleRefresh = useCallback(async () => {
    if (!collectionId || isRefreshBusy) return;
    try {
      setIsRefreshBusy(true);
      await fetchStats(true);
      addToast({
        variant: 'success',
        title: t('collections.stats.refreshSuccess'),
      });
    } catch (error) {
      console.error('Failed to refresh stats', { collectionId, error });
      addToast({
        variant: 'error',
        title: t('collections.stats.refreshError'),
      });
    } finally {
      setIsRefreshBusy(false);
    }
  }, [collectionId, isRefreshBusy, fetchStats, addToast, t]);

  const handleReindexFailed = useCallback(async () => {
    if (!collectionId || isReindexFailedBusy) return;
    try {
      setIsReindexFailedBusy(true);
      await KnowledgeBaseApi.reindexKnowledgeBase(collectionId, ['FAILED']);
      watchStats();
      addToast({
        variant: 'success',
        title: t('collections.stats.reindexFailedStart'),
      });
      await fetchStats(true);
    } catch (error) {
      console.error('Failed to reindex failed records', { collectionId, error });
      addToast({
        variant: 'error',
        title: refusalMessage(error) ?? t('collections.stats.reindexFailedError'),
      });
    } finally {
      setIsReindexFailedBusy(false);
    }
  }, [collectionId, isReindexFailedBusy, fetchStats, watchStats, addToast, t]);

  const handleManualIndex = useCallback(async () => {
    if (!collectionId || isManualIndexBusy) return;
    try {
      setIsManualIndexBusy(true);
      await KnowledgeBaseApi.reindexKnowledgeBase(collectionId, ['AUTO_INDEX_OFF']);
      watchStats();
      addToast({
        variant: 'success',
        title: t('collections.stats.manualIndexStart'),
      });
      await fetchStats(true);
    } catch (error) {
      console.error('Failed to start manual indexing', { collectionId, error });
      addToast({
        variant: 'error',
        title: refusalMessage(error) ?? t('collections.stats.manualIndexError'),
      });
    } finally {
      setIsManualIndexBusy(false);
    }
  }, [collectionId, isManualIndexBusy, fetchStats, watchStats, addToast, t]);

  const handleRetryFailedClassification = useCallback(async () => {
    if (!collectionId || isRetryClassificationBusy) return;
    try {
      setIsRetryClassificationBusy(true);
      await KnowledgeBaseApi.reindexKnowledgeBase(collectionId, ['FAILED'], ['classify']);
      watchStats();
      addToast({
        variant: 'success',
        title: t('collections.stats.retryClassificationStart'),
      });
      await fetchStats(true);
    } catch (error) {
      console.error('Failed to retry classification', { collectionId, error });
      addToast({
        variant: 'error',
        title: refusalMessage(error) ?? t('collections.stats.retryClassificationError'),
      });
    } finally {
      setIsRetryClassificationBusy(false);
    }
  }, [collectionId, isRetryClassificationBusy, fetchStats, watchStats, addToast, t]);

  const handleRetryFailedEntities = useCallback(async () => {
    if (!collectionId || isRetryEntitiesBusy) return;
    try {
      setIsRetryEntitiesBusy(true);
      await KnowledgeBaseApi.reindexKnowledgeBase(collectionId, ['FAILED'], ['entities']);
      watchStats();
      addToast({
        variant: 'success',
        title: t('collections.stats.retryEntitiesStart'),
      });
      await fetchStats(true);
    } catch (error) {
      console.error('Failed to retry entity extraction', { collectionId, error });
      addToast({
        variant: 'error',
        title: refusalMessage(error) ?? t('collections.stats.retryEntitiesError'),
      });
    } finally {
      setIsRetryEntitiesBusy(false);
    }
  }, [collectionId, isRetryEntitiesBusy, fetchStats, watchStats, addToast, t]);

  const handleNavigateToRecords = useCallback(
    (indexingStatuses?: IndexingStatus[]) => {
      if (!collectionId) return;

      const params = new URLSearchParams();
      params.set('view', 'all-records');
      // A collection is an App, so it filters through connectorIds; no route
      // accepts `kbIds`.
      params.set('connectorIds', collectionId);
      if (indexingStatuses && indexingStatuses.length > 0) {
        params.set('indexingStatus', indexingStatuses.join(','));
      }

      closeCollectionStatsPanel();
      router.push(`/knowledge-base?${params.toString()}`);
    },
    [collectionId, closeCollectionStatsPanel, router]
  );

  return (
    <WorkspaceRightPanel
      open={collectionStatsPanel.open}
      onOpenChange={(open) => {
        if (!open) closeCollectionStatsPanel();
      }}
      title={collectionName || t('collections.stats.title', { defaultValue: 'Analytics' })}
      icon={<MaterialIcon name="analytics" size={20} color="var(--emerald-11)" />}
      hideFooter
    >
      <IndexingStatsPanel
        stats={stats}
        loading={collectionStatsLoading}
        onRefresh={handleRefresh}
        onReindexFailed={handleReindexFailed}
        onManualIndex={handleManualIndex}
        onRetryFailedClassification={handleRetryFailedClassification}
        onRetryFailedEntities={handleRetryFailedEntities}
        onNavigateToRecords={handleNavigateToRecords}
        showSyncActions={true}
        isRefreshBusy={isRefreshBusy}
        isReindexFailedBusy={isReindexFailedBusy}
        isManualIndexBusy={isManualIndexBusy}
        isRetryClassificationBusy={isRetryClassificationBusy}
        isRetryEntitiesBusy={isRetryEntitiesBusy}
      />
    </WorkspaceRightPanel>
  );
}
