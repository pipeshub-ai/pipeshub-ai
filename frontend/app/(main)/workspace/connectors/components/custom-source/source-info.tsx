'use client';

import React from 'react';
import useSWR from 'swr';
import { useTranslation } from 'react-i18next';
import { Avatar, Badge, Flex } from '@radix-ui/themes';
import { SettingsSection } from '@/app/(main)/workspace/components/settings-section';
import { useUserDirectoryEntry } from '@/lib/hooks/use-user-directory-entry';
import { SWR_NS } from '@/lib/api/swr-cache';
import { formatDateTime } from '@/lib/utils/formatters';
import { ConnectorsApi } from '../../api';
import { CONNECTOR_INSTANCE_STATUS } from '../../constants';
import type { Connector } from '../../types';
import { InfoRow } from '../instance-card/primitives';
import { CustomSourceApi } from './api';

// One key per source for the card, the page's sections and this one, so each is read once.
export function useSourceProgress(sourceId: string, refreshInterval: number) {
  return useSWR(
    [SWR_NS.customSources, 'progress', sourceId],
    () => ConnectorsApi.getConnectorProgress(sourceId, 'summary', { suppressErrorToast: true }),
    { refreshInterval },
  );
}

export function useSourceCredentials(sourceId: string) {
  return useSWR([SWR_NS.customSources, 'credentials', sourceId], () => CustomSourceApi.listCredentials(sourceId));
}

export function StateBadge({ source }: { source: Connector }) {
  const { t } = useTranslation();
  const state =
    source.status === CONNECTOR_INSTANCE_STATUS.DELETING ? 'removing' : source.isActive === false ? 'paused' : 'active';
  return (
    <Badge color={state === 'active' ? 'green' : state === 'paused' ? 'amber' : 'gray'} variant="soft">
      {t(`workspace.customSources.state.${state}`)}
    </Badge>
  );
}

function Creator({ userId }: { userId?: string }) {
  const user = useUserDirectoryEntry(userId);
  const name = user?.name?.trim();
  if (!name) return <>—</>;
  return (
    <Flex asChild align="center" gap="2">
      <span>
        <Avatar size="1" radius="full" fallback={name.charAt(0)} src={user?.profilePicture ?? undefined} />
        {name}
      </span>
    </Flex>
  );
}

/** Who made the source, when, and when its program last got in. */
export function SourceFacts({ source }: { source: Connector }) {
  const { t, i18n } = useTranslation();
  const { data: credentials } = useSourceCredentials(source._key as string);
  // No time of the last accepted content is stored: this is the credential's last use, and a new one has none.
  const lastUsed = credentials?.map((c) => c.lastUsedAt).filter((at) => at !== null).sort().pop();
  const connected = !credentials
    ? '—'
    : credentials.length === 0
      ? t('workspace.customSources.details.noCredential')
      : lastUsed
        ? formatDateTime(lastUsed)
        : t('workspace.customSources.details.notSinceCreated');
  return (
    <>
      <InfoRow
        label={t('workspace.connectors.settingsTab.createdBySection')}
        value={<Creator userId={source.createdBy} />}
      />
      <InfoRow
        label={t('workspace.connectors.settingsTab.createdOn')}
        value={
          source.createdAtTimestamp
            ? new Date(source.createdAtTimestamp).toLocaleDateString(i18n.resolvedLanguage, {
                day: 'numeric',
                month: 'short',
                year: 'numeric',
              })
            : '—'
        }
      />
      <InfoRow label={t('workspace.customSources.details.lastConnected')} value={connected} />
    </>
  );
}

export function SourceDetails({ source }: { source: Connector }) {
  const { t } = useTranslation();
  return (
    <SettingsSection title={t('workspace.customSources.details.title')}>
      <Flex direction="column" gap="3">
        <SourceFacts source={source} />
        <InfoRow
          label={t('workspace.customSources.details.type')}
          value={t('workspace.customSources.details.typeValue')}
        />
      </Flex>
    </SettingsSection>
  );
}
