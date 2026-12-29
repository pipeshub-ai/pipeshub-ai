'use client';

import React from 'react';
import { Flex } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { useTranslation } from 'react-i18next';
import type { AgentVersioning } from '../../types';

/**
 * Where the agent stands against its published versions (OWD-14): the version chats run, and whether there are
 * edits they do not run yet. A new agent has none until it is created.
 */
export function AgentVersionStatus({
  editing,
  versioning,
  unpublished,
}: {
  editing: boolean;
  versioning: AgentVersioning | null | undefined;
  unpublished: boolean;
}) {
  const { t } = useTranslation();
  if (!editing) {
    return (
      <Badge dot data-testid="agent-version-status">
        {t('agentVersions.notPublishedYet')}
      </Badge>
    );
  }
  if (!versioning) return null;
  return (
    <Flex align="center" gap="2" wrap="wrap" data-testid="agent-version-status">
      <Badge tone="success" dot>
        {t('agentVersions.liveVersion', { version: versioning.latestVersion })}
      </Badge>
      {unpublished ? (
        <Badge tone="warning" dot>
          {t('agentVersions.unpublishedChanges')}
        </Badge>
      ) : null}
    </Flex>
  );
}
