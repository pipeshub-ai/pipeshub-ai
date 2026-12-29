'use client';

import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Tabs } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { BetaBadge } from '@/app/components/ui/beta-badge';
import { EmptyState } from '@/app/components/ui/empty-state';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Notice } from '@/app/components/ui/notice';
import { useFeatureFlagGuard } from '@/lib/hooks/use-feature-flag-guard';
import { selectAgentHarnessPaused, selectScheduledRunsEnabled, useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';
import { LoadState } from '../../ai-accounts/components/load-state';
import { ApprovalsDirectory } from '../../approvals/directory';
import { SettingsSection } from '../../components/settings-section';
import { SettingsPageContainer } from '../../components/settings-page-container';
import { SettingsPageHeader } from '../../components/settings-page-header';
import { SchedulesOrgTab } from '@/config';
import { useSchedulesStore } from '../store';
import type { Schedule, ScheduleScope } from '../types';
import { ScheduleDrawer, type AgentOption } from './schedule-drawer';
import { ScheduleRow } from './schedule-row';
import { WebhookSecretDialog, type WebhookCredential } from './webhook-secret-dialog';
import { AnimatedTabsList } from '@/app/components/ui/animated-tabs-list';

function ScheduleList({ scope, onEdit }: { scope: ScheduleScope; onEdit: (schedule: Schedule) => void }) {
  const { t } = useTranslation();
  const load = useSchedulesStore((s) => s[scope]);
  const reload = useSchedulesStore((s) => s.load);
  const act = useSchedulesStore((s) => s.act);
  const pin = useSchedulesStore((s) => s.pin);

  useEffect(() => {
    void reload(scope);
  }, [reload, scope]);

  return (
    <LoadState load={load} unavailableKey="schedules.unavailable" onRetry={() => void reload(scope)}>
      {(schedules) =>
        schedules.length === 0 ? (
          <EmptyState
            icon={<MaterialIcon name="schedule" size={32} color="var(--text-tertiary)" />}
            title={t('schedules.empty')}
          />
        ) : (
          <Flex direction="column" gap="2">
            {schedules.map((schedule) => (
              <ScheduleRow
                key={schedule.id}
                schedule={schedule}
                orgView={false}
                agentName={
                  schedule.agentKey ? (schedule.agentName ?? schedule.agentKey) : t('schedules.assistant')
                }
                onAction={(action) => act(scope, schedule.id, action)}
                onPin={(agentVersion) => pin(scope, schedule.id, agentVersion)}
                onEdit={() => onEdit(schedule)}
              />
            ))}
          </Flex>
        )
      }
    </LoadState>
  );
}

/**
 * "Schedules" (P8a): a person's own scheduled and webhook-triggered agent
 * runs, and, for an admin, any tab a build adds beside them (`SchedulesOrgTab`).
 * Behind Labs `ENABLE_SCHEDULED_RUNS`.
 */
export function SchedulesPage() {
  const { t } = useTranslation();
  const { ready } = useFeatureFlagGuard(selectScheduledRunsEnabled);
  const isAdmin = useUserStore(selectIsAdmin);
  const paused = useFeatureFlagsStore(selectAgentHarnessPaused);
  const create = useSchedulesStore((s) => s.create);
  const update = useSchedulesStore((s) => s.update);
  const reread = useSchedulesStore((s) => s.reread);
  // One drawer makes a schedule and changes one (ADR-SCH-03 D4): absent `schedule`, it makes one.
  const [drawer, setDrawer] = useState<{ schedule?: Schedule } | null>(null);
  const creating = drawer !== null && drawer.schedule === undefined;
  const [secret, setSecret] = useState<WebhookCredential | null>(null);
  const [agents, setAgents] = useState<AgentOption[]>([]);

  useEffect(() => {
    if (!creating) return;
    void ApprovalsDirectory.searchAgents('')
      .then(setAgents)
      .catch(() => setAgents([]));
  }, [creating]);

  if (!ready) return null;

  const mine = (
    <SettingsSection
      title={t('schedules.mineTitle')}
      description={t('schedules.mineDescription')}
      rightAction={
        <Button icon="add" type="button" data-tour="new-schedule" onClick={() => setDrawer({})}>
          {t('schedules.new')}
        </Button>
      }
    >
      <ScheduleList scope="mine" onEdit={(schedule) => setDrawer({ schedule })} />
    </SettingsSection>
  );

  return (
    <Box style={{ height: '100%', overflowY: 'auto' }}>
      <SettingsPageContainer>
        <SettingsPageHeader title={t('schedules.title')} badge={<BetaBadge />} subtitle={t('schedules.subtitle')} />
        {paused && (
          <Notice tone="warning" role="note" mb="5" data-testid="schedules-paused">
            {t('schedules.harnessPaused')}
          </Notice>
        )}
        {isAdmin && SchedulesOrgTab !== null ? (
          <Tabs.Root defaultValue="mine">
            <AnimatedTabsList aria-label={t('schedules.title')}>
              <Tabs.Trigger value="mine">{t('schedules.tabs.mine')}</Tabs.Trigger>
              <Tabs.Trigger value="org">{t('schedules.tabs.org')}</Tabs.Trigger>
            </AnimatedTabsList>
            <Box pt="4">
              <Tabs.Content value="mine">{mine}</Tabs.Content>
              <Tabs.Content value="org">
                <SchedulesOrgTab />
              </Tabs.Content>
            </Box>
          </Tabs.Root>
        ) : (
          mine
        )}
      </SettingsPageContainer>

      <ScheduleDrawer
        open={drawer !== null}
        onOpenChange={(open) => !open && setDrawer(null)}
        agents={agents}
        {...(drawer?.schedule ? { schedule: drawer.schedule } : {})}
        onUpdate={async (id, patch) => {
          await update(id, patch);
          setDrawer(null);
        }}
        onStale={reread}
        onSubmit={async (input) => {
          const created = await create(input);
          setDrawer(null);
          if (created.webhookSecret) {
            setSecret({ scheduleId: created.schedule.id, kind: 'signature', value: created.webhookSecret });
          } else if (created.webhookToken) {
            setSecret({ scheduleId: created.schedule.id, kind: 'token', value: created.webhookToken });
          }
        }}
      />
      <WebhookSecretDialog secret={secret} onClose={() => setSecret(null)} />
    </Box>
  );
}
