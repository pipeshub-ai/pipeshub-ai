'use client';

import React, { useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex } from '@radix-ui/themes';
import { BetaBadge } from '@/app/components/ui/beta-badge';
import { EmptyState } from '@/app/components/ui/empty-state';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Notice } from '@/app/components/ui/notice';
import { SegmentedTabs } from '@/app/components/ui/segmented-tabs';
import { toast } from '@/lib/store/toast-store';
import { useFeatureFlagGuard } from '@/lib/hooks/use-feature-flag-guard';
import {
  selectAgentHarnessEnabled,
  selectAgentHarnessOn,
  useFeatureFlagsStore,
} from '@/lib/store/feature-flags-store';
import { LoadState } from '../../ai-accounts/components/load-state';
import { SettingsSection } from '../../components/settings-section';
import { SettingsPageContainer } from '../../components/settings-page-container';
import { SettingsPageHeader } from '../../components/settings-page-header';
import { isHarnessError, refusalText, toHarnessError } from '../../harness-ui/refusal';
import { MEMORY_REFUSALS, type MemoryFilter } from '../api';
import { useMemoriesStore } from '../store';
import { MemoryRow } from './memory-row';
import { RememberSwitch } from './remember-switch';

const FILTERS: readonly MemoryFilter[] = ['all', 'review', 'accepted'];

/**
 * "Memories" (P7.3): what the agent remembers about the reader, which only
 * they see; they edit or delete it, and accept or reject what waits for
 * review. Memory applies to durable runs only, but what is stored stays the
 * reader's to see and delete while new runs are stopped (UX3, R1 F17): the
 * page follows the org's harness (ADR-OPS-08), and says when nothing is saved.
 */
export function MyMemories() {
  const { t } = useTranslation();
  const { ready } = useFeatureFlagGuard(selectAgentHarnessOn);
  const saving = useFeatureFlagsStore(selectAgentHarnessEnabled);
  const { own, quotes, filter, loadOwn, loadRemember, editOwn, reviewOwn, removeOwn } = useMemoriesStore();

  useEffect(() => {
    if (!ready) return;
    void loadOwn();
    void loadRemember();
  }, [ready, loadOwn, loadRemember]);

  if (!ready) return null;

  /** A refused card shows why itself, unless the reload took it off the list (decided in another tab) or failed. */
  const decide = async (memoryId: string, work: Promise<void>) => {
    try {
      await work;
    } catch (failure) {
      const { own: now } = useMemoriesStore.getState();
      if (now.status !== 'ready' || !now.data.some((m) => m.memoryId === memoryId)) {
        toast.error(refusalText(t, MEMORY_REFUSALS, isHarnessError(failure) ? failure : toHarnessError(failure, true)));
      }
      throw failure;
    }
  };

  return (
    <Box style={{ height: '100%', overflowY: 'auto' }}>
      <SettingsPageContainer>
        <SettingsPageHeader title={t('memories.title')} badge={<BetaBadge />} subtitle={t('memories.subtitle')} />
        <Flex direction="column" gap="5">
          {!saving && (
            <Notice tone="warning" role="note">
              {t('memories.notSaving')}
            </Notice>
          )}
          <RememberSwitch />
          <SettingsSection
            title={t('memories.listTitle')}
            description={t('memories.listDescription')}
            rightAction={
              <SegmentedTabs
                value={filter}
                aria-label={t('memories.filterLabel')}
                onValueChange={(value: MemoryFilter) => void loadOwn(value)}
                items={FILTERS.map((value) => ({ value, label: t(`memories.filter.${value}`) }))}
              />
            }
          >
            <LoadState load={own} unavailableKey="memories.unavailable" onRetry={() => void loadOwn()}>
              {(memories) =>
                memories.length === 0 ? (
                  <EmptyState
                    icon={<MaterialIcon name="psychology" size={32} color="var(--text-tertiary)" />}
                    title={t(filter === 'review' ? 'memories.emptyReview' : 'memories.empty')}
                  />
                ) : (
                  <Flex direction="column" gap="2">
                    {memories.map((memory) => {
                      const head = memory.targetChanged?.currentMemoryId;
                      return (
                        <MemoryRow
                          key={memory.memoryId}
                          memory={memory}
                          currentVersion={
                            head ? (memories.find((m) => m.memoryId === head)?.content ?? quotes[head] ?? null) : null
                          }
                          actions={{
                            edit: (content) => decide(memory.memoryId, editOwn(memory.memoryId, content, head)),
                            review: (decision) => decide(memory.memoryId, reviewOwn(memory.memoryId, decision, head)),
                            remove: () => removeOwn(memory.memoryId),
                          }}
                        />
                      );
                    })}
                  </Flex>
                )
              }
            </LoadState>
          </SettingsSection>
        </Flex>
      </SettingsPageContainer>
    </Box>
  );
}
