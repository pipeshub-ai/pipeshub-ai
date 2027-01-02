'use client';

import React from 'react';
import NextLink from 'next/link';
import { useTranslation } from 'react-i18next';
import { Flex, IconButton, Link } from '@radix-ui/themes';
import { ConnectorIcon } from '@/app/components/ui';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useUserPermission } from '@/config';
import { CONNECTOR_INSTANCE_STATUS } from '../../constants';
import { recordsHref } from '../../utils/records-link';
import type { Connector, ConnectorActionItem } from '../../types';
import { DeletionProgress } from '../instance-card/deletion-progress';
import { InlineEditableName } from '../inline-editable-name';
import { InstanceActionNeededBadge } from '../instance-card/instance-status-badges';
import { InfoRow, INSTANCE_CARD_STYLE } from '../instance-card/primitives';
import { SourceFacts, StateBadge, useSourceCredentials, useSourceProgress } from './source-info';

const CARD_POLL_MS = 60_000;

/** A custom source in the look of an instance card, without what only a synced connector has. */
export function SourceCard({
  source,
  enabled,
  onOpen,
  onRenamed,
}: {
  source: Connector;
  /** Custom sources are turned on: a credential can only be created then. */
  enabled: boolean;
  onOpen: () => void;
  onRenamed: (name: string) => void;
}) {
  const canRename = useUserPermission('configureConnector');
  const { t } = useTranslation();
  const id = source._key as string;
  const removing = source.status === CONNECTOR_INSTANCE_STATUS.DELETING;
  const { data: progress, error: progressError } = useSourceProgress(id, CARD_POLL_MS);
  const counts = progress?.recordCounts;
  const { data: credentials, error: credentialsError } = useSourceCredentials(id);

  const warning = (code: string, title: string): ConnectorActionItem => ({
    code,
    title,
    message: title,
    severity: 'warning',
  });
  const actionItems = [
    ...(source.actionItems ?? []),
    ...(enabled && credentials?.length === 0 ? [warning('no_credential', t('workspace.customSources.card.noCredential'))] : []),
    ...(counts?.failed ? [warning('failed_records', t('workspace.customSources.card.failed', { count: counts.failed }))] : []),
  ];

  return (
    <Flex
      data-testid={`custom-source-card-${id}`}
      direction="column"
      gap="4"
      p="4"
      style={INSTANCE_CARD_STYLE}
    >
      <Flex align="center" gap="2">
        <Flex
          align="center"
          justify="center"
          flexShrink="0"
          style={{ width: 'var(--space-6)', height: 'var(--space-6)', backgroundColor: 'var(--gray-a2)', borderRadius: 'var(--radius-2)' }}
        >
          <ConnectorIcon type={source.type} size={16} />
        </Flex>
        {/* The badges go under the name when a narrow card has no room for both. */}
        <Flex align="center" gap="2" wrap="wrap" style={{ flex: 1, minWidth: 0 }}>
          <InlineEditableName
            connectorId={id}
            name={source.name}
            textSize="2"
            textWeight="medium"
            truncate
            style={{ flex: '1 1 8rem', minWidth: 0 }}
            locked={!canRename}
            disabledReason={removing ? t('workspace.connectors.instanceCard.removing') : undefined}
            onRenamed={onRenamed}
          />
          <StateBadge source={source} />
          {removing ? null : <InstanceActionNeededBadge instance={{ ...source, actionItems }} onOpen={onOpen} />}
        </Flex>
        <IconButton
          className="touch-hit"
          variant="outline"
          color="gray"
          size="1"
          aria-label={t('workspace.customSources.card.open', { name: source.name })}
          disabled={removing}
          onClick={onOpen}
          style={{ borderRadius: 'var(--radius-2)', width: 'var(--space-6)', height: 'var(--space-6)', flexShrink: 0 }}
        >
          <MaterialIcon name="chevron_right" size={18} />
        </IconButton>
      </Flex>
      <div style={{ height: 1, backgroundColor: 'var(--gray-a3)' }} />
      {removing ? (
        <DeletionProgress instance={source} />
      ) : (
        <>
          <SourceFacts source={source} />
          {credentialsError && !credentials ? (
            <InfoRow label={t('workspace.customSources.credential.title')} value={t('common.loadFailed')} />
          ) : null}
          <InfoRow
            label={t('workspace.customSources.status.items')}
            value={
              counts ? (
                <Link asChild>
                  <NextLink className="touch-hit" href={recordsHref(id, undefined, counts.total)}>
                    {t('workspace.customSources.card.records', {
                      total: counts.total.toLocaleString(),
                      indexed: counts.indexed.toLocaleString(),
                      waiting: counts.indexing.toLocaleString(),
                      failed: counts.failed.toLocaleString(),
                    })}
                  </NextLink>
                </Link>
              ) : progressError ? (
                t('common.loadFailed')
              ) : (
                '—'
              )
            }
          />
        </>
      )}
    </Flex>
  );
}
