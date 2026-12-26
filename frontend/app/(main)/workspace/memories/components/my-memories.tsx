'use client';

import React, { useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Heading, SegmentedControl, Text } from '@radix-ui/themes';
import { BetaBadge } from '@/app/components/ui/beta-badge';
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
        <Box style={{ marginBottom: 'var(--space-6)' }}>
          <Flex align="center" gap="2">
            <Heading as="h1" size="5" weight="medium" style={{ color: 'var(--slate-12)' }}>
              {t('memories.title')}
            </Heading>
            <BetaBadge />
          </Flex>
          <Text size="2" as="p" style={{ color: 'var(--slate-11)', marginTop: 'var(--space-1)' }}>
            {t('memories.subtitle')}
          </Text>
          {!saving && (
            <Text size="2" as="p" role="note" style={{ color: 'var(--amber-11)', marginTop: 'var(--space-2)' }}>
              {t('memories.notSaving')}
            </Text>
          )}
        </Box>
        <Box style={{ marginBottom: 'var(--space-4)' }}>
          <RememberSwitch />
        </Box>
        <SettingsSection
          title={t('memories.listTitle')}
          description={t('memories.listDescription')}
          rightAction={
            <SegmentedControl.Root
              value={filter}
              aria-label={t('memories.filterLabel')}
              onValueChange={(value) => void loadOwn(value as MemoryFilter)}
            >
              {FILTERS.map((value) => (
                <SegmentedControl.Item key={value} value={value}>
                  {t(`memories.filter.${value}`)}
                </SegmentedControl.Item>
              ))}
            </SegmentedControl.Root>
          }
        >
          <LoadState load={own} unavailableKey="memories.unavailable" onRetry={() => void loadOwn()}>
            {(memories) =>
              memories.length === 0 ? (
                <Text size="2" style={{ color: 'var(--slate-11)' }}>
                  {t(filter === 'review' ? 'memories.emptyReview' : 'memories.empty')}
                </Text>
              ) : (
                <Flex direction="column" gap="3">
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
      </SettingsPageContainer>
    </Box>
  );
}
