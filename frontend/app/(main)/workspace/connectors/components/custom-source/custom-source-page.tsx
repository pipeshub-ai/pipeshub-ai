'use client';

import React, { useEffect, useState } from 'react';
import { useRouter, useSearchParams } from 'next/navigation';
import useSWR from 'swr';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Heading, Text } from '@radix-ui/themes';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';
import {
  MOBILE_PAGE_PADDING_TOP,
  PAGE_PADDING_TOP,
  SettingsPageContainer,
} from '@/app/(main)/workspace/components/settings-page-container';
import { EmptyState } from '@/app/components/ui/empty-state';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { Notice } from '@/app/components/ui/notice';
import { PAGE_INSET } from '@/app/components/ui/responsive';
import { useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import { useSessionGeneration } from '@/lib/hooks/use-session-generation';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { SWR_POLICY } from '@/lib/api/swr-cache';
import { ConnectorsApi } from '../../api';
import { ACTIVE_TEAM_CONNECTORS_KEY, fetchActiveTeamConnectors } from '../../cache-keys';
import { CONNECTOR_INSTANCE_STATUS } from '../../constants';
import type { Connector } from '../../types';
import { CUSTOM_SOURCE_TYPE } from './api';
import { CreateSourceDialog } from './create-source-dialog';
import { CredentialSection } from './credential-section';
import { HeldPeopleSection } from './held-people-section';
import { ReopenSection, useReopenState } from './reopen-section';
import { ReadFailed } from './shared';
import { ProblemsSection, SourceStatus } from './source-status';

const DELETION_POLL_MS = 10_000;
const LIST_PATH = '/workspace/connectors/team/';

export function customSourceHref(sourceId?: string): string {
  const params = new URLSearchParams({ connectorType: CUSTOM_SOURCE_TYPE });
  if (sourceId) params.set('sourceId', sourceId);
  return `${LIST_PATH}?${params.toString()}`;
}

function StateBadge({ source }: { source: Connector }) {
  const { t } = useTranslation();
  const state =
    source.status === CONNECTOR_INSTANCE_STATUS.DELETING ? 'removing' : source.isActive === false ? 'paused' : 'active';
  return (
    <Badge tone={state === 'active' ? 'success' : state === 'paused' ? 'warning' : 'neutral'}>
      {t(`workspace.customSources.state.${state}`)}
    </Badge>
  );
}

/**
 * The custom sources of the organization, or one of them when the address names it. With the Labs switch off
 * (`enabled` false) an admin can still see, pause and remove the ones that exist; with none, there is no page.
 */
export function CustomSourcePage(props: { enabled: boolean; switchKnown: boolean }) {
  // Nothing typed, picked or shown once survives a change of account or organization.
  const session = useSessionGeneration();
  return <Screens key={session} {...props} />;
}

function Screens({ enabled, switchKnown }: { enabled: boolean; switchKnown: boolean }) {
  const { t } = useTranslation();
  const router = useRouter();
  const sourceId = useSearchParams().get('sourceId');
  const isNarrow = useIsBelowDesktop();
  const [creating, setCreating] = useState(false);
  const { data, error, isValidating, mutate } = useSWR(ACTIVE_TEAM_CONNECTORS_KEY, fetchActiveTeamConnectors, {
    ...SWR_POLICY.list60s,
    // The list policy drops a repeat read within a minute, which would also drop the polling below.
    dedupingInterval: DELETION_POLL_MS / 2,
    // A removal finishes on the server: read until the source is gone.
    refreshInterval: (latest) =>
      latest?.connectors?.some((c) => c.type === CUSTOM_SOURCE_TYPE && c.status === CONNECTOR_INSTANCE_STATUS.DELETING)
        ? DELETION_POLL_MS
        : 0,
  });
  const sources = data?.connectors?.filter((c) => c.type === CUSTOM_SOURCE_TYPE);
  const source = sources?.find((c) => c._key === sourceId);
  const back = sourceId ? customSourceHref() : LIST_PATH;
  const nothingHere = !enabled && sources?.length === 0 && !isValidating;
  useEffect(() => {
    if (nothingHere && switchKnown) router.replace(LIST_PATH);
  }, [nothingHere, switchKnown, router]);
  if (!enabled && !sources?.length && !error) {
    // Whether there is a page at all depends on a switch that could not be read: say so, not a blank page.
    return !switchKnown && sources ? (
      <SettingsPageContainer>
        <ReadFailed error={undefined} onRetry={() => void useFeatureFlagsStore.getState().fetchFlags()} />
      </SettingsPageContainer>
    ) : null;
  }

  return (
    <Flex
      direction="column"
      gap="5"
      style={{
        width: '100%',
        height: '100%',
        overflowY: 'auto',
        paddingTop: isNarrow ? MOBILE_PAGE_PADDING_TOP : PAGE_PADDING_TOP,
        paddingBottom: 'var(--space-9)',
        paddingInline: PAGE_INSET,
      }}
    >
      <Flex>
        <Button intent="quiet" icon="arrow_back" onClick={() => router.push(back)}>
          {t(sourceId ? 'workspace.customSources.title' : 'workspace.sidebar.nav.connectors')}
        </Button>
      </Flex>

      {error && !data ? (
        <ReadFailed error={error} onRetry={() => void mutate()} />
      ) : !sources || (sourceId && !source && isValidating) ? (
        <ListSkeleton variant="two-line" count={3} />
      ) : !sourceId ? (
        <>
          <Flex justify="between" align="start" wrap="wrap" gap="3">
            <Flex direction="column" gap="1" style={{ flex: '1 1 15rem', minWidth: 0 }}>
              <Heading size="5" weight="medium">
                {t('workspace.customSources.title')}
              </Heading>
              <Text size="2" style={{ color: 'var(--text-secondary)' }}>
                {t('workspace.customSources.subtitle')}
              </Text>
            </Flex>
            {enabled ? <Button onClick={() => setCreating(true)}>{t('workspace.customSources.new')}</Button> : null}
          </Flex>
          {sources.length === 0 ? (
            <EmptyState
              title={t('workspace.customSources.emptyTitle')}
              description={t('workspace.customSources.emptyDescription')}
            />
          ) : (
            <Flex direction="column" gap="2">
              {sources.map((item) => (
                <Card key={item._key} padding="sm" onPress={() => router.push(customSourceHref(item._key))}>
                  <Flex justify="between" align="center" gap="3">
                    <Text size="2" weight="medium" style={{ minWidth: 0, overflowWrap: 'anywhere' }}>
                      {item.name}
                    </Text>
                    <StateBadge source={item} />
                  </Flex>
                </Card>
              ))}
            </Flex>
          )}
        </>
      ) : !source ? (
        <Box role="alert">
          <EmptyState
            title={t('workspace.customSources.notFoundTitle')}
            description={t('workspace.customSources.notFound')}
          />
        </Box>
      ) : (
        <SourceDetail
          key={source._key}
          source={source}
          enabled={enabled}
          onChanged={mutate}
          // Off, with no other source left, there is no list to go to.
          onRemoved={() =>
            router.replace(enabled || sources.some((s) => s._key !== source._key) ? customSourceHref() : LIST_PATH)
          }
        />
      )}

      <CreateSourceDialog
        open={creating}
        onOpenChange={setCreating}
        onCreated={(id) => {
          void mutate();
          router.push(customSourceHref(id));
        }}
      />
    </Flex>
  );
}

function SourceDetail({
  source,
  enabled,
  onChanged,
  onRemoved,
}: {
  source: Connector;
  enabled: boolean;
  onChanged: () => Promise<unknown>;
  onRemoved: () => void;
}) {
  const { t } = useTranslation();
  const [busy, setBusy] = useState(false);
  const [removing, setRemoving] = useState(false);
  const sourceId = source._key as string;
  const reopen = useReopenState(sourceId);
  const paused = source.isActive === false;
  const deleting = source.status === CONNECTOR_INSTANCE_STATUS.DELETING;

  const setPaused = async (pause: boolean) => {
    setBusy(true);
    try {
      await ConnectorsApi.toggleConnector(sourceId, 'sync', !pause);
    } catch (error) {
      toastApiFailure(error, t(pause ? 'workspace.customSources.pauseFailed' : 'workspace.customSources.resumeFailed'));
    } finally {
      // Read again either way: a failed call may still have landed.
      await onChanged().catch(() => {});
      setBusy(false);
    }
  };

  const remove = async () => {
    setBusy(true);
    try {
      await ConnectorsApi.deleteConnectorInstance(sourceId);
      await onChanged().catch(() => {});
      onRemoved();
    } catch (error) {
      toastApiFailure(error, t('workspace.customSources.removeFailed'));
    } finally {
      setRemoving(false);
      setBusy(false);
    }
  };

  return (
    <>
      <Flex justify="between" align="start" wrap="wrap" gap="3">
        <Flex align="center" wrap="wrap" gap="2" style={{ minWidth: 0 }}>
          <Heading size="5" weight="medium" style={{ overflowWrap: 'anywhere' }}>
            {source.name}
          </Heading>
          <StateBadge source={source} />
        </Flex>
        {deleting ? null : (
          <Flex gap="2">
            {paused && !enabled ? null : (
              <Button intent="secondary" loading={busy && !removing} disabled={busy} onClick={() => void setPaused(!paused)}>
                {t(paused ? 'workspace.customSources.resume' : 'workspace.customSources.pause')}
              </Button>
            )}
            <Button intent="dangerQuiet" disabled={busy} onClick={() => setRemoving(true)}>
              {t('workspace.customSources.remove')}
            </Button>
          </Flex>
        )}
      </Flex>

      {deleting ? (
        <Text size="2" role="status" style={{ color: 'var(--text-secondary)' }}>
          {t('workspace.customSources.removingNote')}
        </Text>
      ) : (
        <>
          {/* Closed stays closed with the Labs switch off, so it is said then too, and before the other notes. */}
          <ReopenSection sourceId={sourceId} />
          {!enabled ? (
            <Notice tone="neutral" icon={null}>
              {t('workspace.customSources.offNote')}
            </Notice>
          ) : paused ? (
            <Notice tone="warning" icon={null}>
              {/* A closed source is not readable, and an unread answer must not promise that it is. */}
              {t(reopen?.needed === false ? 'workspace.customSources.pausedNote' : 'workspace.customSources.pausedClosedNote')}
            </Notice>
          ) : null}
          <SourceStatus sourceId={sourceId} />
          {/* Off, the server still lists and revokes: an admin must be able to stop a leaked secret. */}
          <CredentialSection sourceId={sourceId} readOnly={!enabled} />
          <ProblemsSection sourceId={sourceId} />
          <HeldPeopleSection sourceId={sourceId} readOnly={!enabled} />
        </>
      )}

      <ConfirmationDialog
        open={removing}
        onOpenChange={(open) => {
          if (!busy) setRemoving(open);
        }}
        title={t('workspace.customSources.removeTitle', { name: source.name })}
        message={t('workspace.customSources.removeMessage')}
        confirmLabel={t('workspace.customSources.remove')}
        isLoading={busy}
        onConfirm={() => void remove()}
      />
    </>
  );
}
