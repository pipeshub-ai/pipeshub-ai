'use client';

import React, { useEffect, useState } from 'react';
import { useRouter, useSearchParams } from 'next/navigation';
import useSWR from 'swr';
import { useTranslation } from 'react-i18next';
import { Box, Button, Callout, Flex, Heading, Text } from '@radix-ui/themes';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';
import {
  MOBILE_PAGE_PADDING_TOP,
  PAGE_PADDING_TOP,
} from '@/app/(main)/workspace/components/settings-page-container';
import { ConnectorIcon } from '@/app/components/ui';
import { EmptyState } from '@/app/components/ui/empty-state';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { LoadingButton } from '@/app/components/ui/loading-button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { pagePaddingX } from '@/app/components/ui/responsive';
import { PermissionLockIcon, useUserPermission } from '@/config';
import { useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import { useSessionGeneration } from '@/lib/hooks/use-session-generation';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { SWR_POLICY } from '@/lib/api/swr-cache';
import { ConnectorsApi } from '../../api';
import { ACTIVE_TEAM_CONNECTORS_KEY, fetchActiveTeamConnectors } from '../../cache-keys';
import { CONNECTOR_INSTANCE_STATUS } from '../../constants';
import type { Connector } from '../../types';
import { InlineEditableName } from '../inline-editable-name';
import { CUSTOM_SOURCE_TYPE } from './api';
import { CreateSourceDialog } from './create-source-dialog';
import { CredentialSection } from './credential-section';
import { HeldPeopleSection } from './held-people-section';
import { FullSyncSection } from './full-sync-section';
import { ReopenSection, useReopenState } from './reopen-section';
import { ReadFailed } from './shared';
import { SourceCard } from './source-card';
import { SourceDetails, StateBadge } from './source-info';
import { ProblemsSection, SourceStatus } from './source-status';

const DELETION_POLL_MS = 10_000;
const LIST_PATH = '/workspace/connectors/team/';

export function customSourceHref(sourceId?: string): string {
  const params = new URLSearchParams({ connectorType: CUSTOM_SOURCE_TYPE });
  if (sourceId) params.set('sourceId', sourceId);
  return `${LIST_PATH}?${params.toString()}`;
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
  const canCreate = useUserPermission('createConnector');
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
  // Shown at once, so the old name does not come back when the list cannot be read again.
  const renamed = (id: string, name: string) =>
    void mutate((old) => old && { ...old, connectors: old.connectors?.map((c) => (c._key === id ? { ...c, name } : c)) });
  const back = sourceId ? customSourceHref() : LIST_PATH;
  const nothingHere = !enabled && sources?.length === 0 && !isValidating;
  useEffect(() => {
    if (nothingHere && switchKnown) router.replace(LIST_PATH);
  }, [nothingHere, switchKnown, router]);
  if (!enabled && !sources?.length && !error) {
    // Whether there is a page at all depends on a switch that could not be read: say so, not a blank page.
    return !switchKnown && sources ? (
      <Box style={{ width: '100%', paddingTop: PAGE_PADDING_TOP, paddingInline: pagePaddingX(100) }}>
        <ReadFailed error={undefined} onRetry={() => void useFeatureFlagsStore.getState().fetchFlags()} />
      </Box>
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
        paddingInline: pagePaddingX(100),
      }}
    >
      <Flex>
        <Button variant="ghost" color="gray" onClick={() => router.push(back)}>
          <MaterialIcon name="arrow_back" size={16} />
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
              <Text size="2" style={{ color: 'var(--gray-11)' }}>
                {t('workspace.customSources.subtitle')}
              </Text>
            </Flex>
            {enabled ? (
              <Button disabled={!canCreate} onClick={() => setCreating(true)}>
                {t('workspace.customSources.new')}
                {!canCreate && <PermissionLockIcon />}
              </Button>
            ) : null}
          </Flex>
          {sources.length === 0 ? (
            <EmptyState
              title={t('workspace.customSources.emptyTitle')}
              description={t('workspace.customSources.emptyDescription')}
            />
          ) : (
            <Flex direction="column" gap="2">
              {sources.map((item) => (
                <SourceCard
                  key={item._key}
                  source={item}
                  enabled={enabled}
                  onOpen={() => router.push(customSourceHref(item._key))}
                  onRenamed={(name) => renamed(item._key as string, name)}
                />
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
          onRenamed={(name) => renamed(sourceId, name)}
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
  onRenamed,
  onRemoved,
}: {
  source: Connector;
  enabled: boolean;
  onChanged: () => Promise<unknown>;
  onRenamed: (name: string) => void;
  onRemoved: () => void;
}) {
  const { t } = useTranslation();
  const [busy, setBusy] = useState(false);
  const [removing, setRemoving] = useState(false);
  const sourceId = source._key as string;
  const canRename = useUserPermission('configureConnector');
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
        {/* No wrapping here: a long name takes more lines beside its icon, not under it. */}
        <Flex align="center" gap="2" style={{ minWidth: 0 }}>
          <Flex flexShrink="0">
            <ConnectorIcon type={source.type} size={24} />
          </Flex>
          <Heading size="5" weight="medium" style={{ minWidth: 0, overflowWrap: 'anywhere' }}>
            <InlineEditableName
              connectorId={sourceId}
              name={source.name}
              textSize="3"
              textWeight="medium"
              fontSize="var(--font-size-4)"
              locked={!canRename}
              disabledReason={deleting ? t('workspace.connectors.instanceCard.removing') : undefined}
              onRenamed={onRenamed}
            />
          </Heading>
          <StateBadge source={source} />
        </Flex>
        {deleting ? null : (
          <Flex gap="2">
            {paused && !enabled ? null : (
              <LoadingButton variant="soft" color="gray" loading={busy && !removing} disabled={busy} onClick={() => void setPaused(!paused)}>
                {t(paused ? 'workspace.customSources.resume' : 'workspace.customSources.pause')}
              </LoadingButton>
            )}
            <Button variant="soft" color="red" disabled={busy} onClick={() => setRemoving(true)}>
              {t('workspace.customSources.remove')}
            </Button>
          </Flex>
        )}
      </Flex>

      {deleting ? (
        <Text size="2" role="status" style={{ color: 'var(--gray-11)' }}>
          {t('workspace.customSources.removingNote')}
        </Text>
      ) : (
        <>
          {/* Closed stays closed with the Labs switch off, so it is said then too, and before the other notes. */}
          <ReopenSection sourceId={sourceId} />
          {!enabled ? (
            <Callout.Root color="gray" size="1">
              <Callout.Text>{t('workspace.customSources.offNote')}</Callout.Text>
            </Callout.Root>
          ) : paused ? (
            <Callout.Root color="amber" size="1">
              {/* A closed source is not readable, and an unread answer must not promise that it is. */}
              <Callout.Text>
                {t(reopen?.needed === false ? 'workspace.customSources.pausedNote' : 'workspace.customSources.pausedClosedNote')}
              </Callout.Text>
            </Callout.Root>
          ) : null}
          <SourceDetails source={source} />
          <SourceStatus sourceId={sourceId} />
          <FullSyncSection sourceId={sourceId} readOnly={!enabled} />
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
