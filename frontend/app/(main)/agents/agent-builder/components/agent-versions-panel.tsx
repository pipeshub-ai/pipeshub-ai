'use client';

import React, { useCallback, useEffect, useState } from 'react';
import { Box, Flex, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Badge } from '@/app/components/ui/badge';
import { Card } from '@/app/components/ui/card';
import { Notice } from '@/app/components/ui/notice';
import { useTranslation } from 'react-i18next';
import { EmptyState } from '@/app/components/ui/empty-state';
import { Fold } from '@/app/components/ui/fold';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import { UsersApi } from '@/app/(main)/workspace/users/api';
import { WorkspaceRightPanel, useWorkspaceDrawerNestedModalHost } from '@/workspace/components/workspace-right-panel';
import { formatDateTime } from '@/workspace/harness-ui/format';
import { AgentsApi } from '../../api';
import type { AgentVersionPublished, AgentVersionSummary, AgentVersionsList } from '../../types';
import { hasUnpublishedChanges, nextVersionNumber, summarizeVersionDefinition, type VersionDefinitionSummary } from '../versions';
import { VersionNoteDialog } from './version-note-dialog';

type Load<T> = { state: 'loading' } | { state: 'error'; message: string } | { state: 'ready'; value: T };

/** What a finished rollback reports back, for the line the panel shows after it. */
export interface RollbackOutcome {
  from: number;
  result: AgentVersionPublished;
  /** The saved draft or the editor had edits chats did not run, now gone. */
  discarded: boolean;
}

function VersionDetails({ agentKey, version }: { agentKey: string; version: number }) {
  const { t, i18n } = useTranslation();
  const [open, setOpen] = useState(false);
  const [load, setLoad] = useState<Load<VersionDefinitionSummary> | null>(null);

  const toggle = () => {
    const next = !open;
    setOpen(next);
    if (next && (load === null || load.state === 'error')) {
      setLoad({ state: 'loading' });
      AgentsApi.getAgentVersion(agentKey, version)
        .then((found) => setLoad({ state: 'ready', value: summarizeVersionDefinition(found?.definition) }))
        .catch((e: unknown) =>
          setLoad({ state: 'error', message: getUserFacingErrorMessage(e, t('agentVersions.detailsFailed')) }),
        );
    }
  };

  const number = new Intl.NumberFormat(i18n.language);
  const lines = (s: VersionDefinitionSummary): string[] => {
    const out = [
      s.models.length
        ? t('agentVersions.detailModels', { list: s.models.join(', ') })
        : t('agentVersions.detailOrgDefaultModel'),
    ];
    if (s.toolsets.length) out.push(t('agentVersions.detailTools', { list: s.toolsets.join(', ') }));
    if (s.mcpServers.length) out.push(t('agentVersions.detailMcpServers', { list: s.mcpServers.join(', ') }));
    if (s.knowledgeCount) out.push(t('agentVersions.detailKnowledge', { amount: number.format(s.knowledgeCount) }));
    if (s.skillsCount) out.push(t('agentVersions.detailSkills', { amount: number.format(s.skillsCount) }));
    if (s.instructionsLength) {
      out.push(t('agentVersions.detailInstructions', { amount: number.format(s.instructionsLength) }));
    }
    return out;
  };

  return (
    <Box mt="1">
      <Button
        intent="quiet"
        size="sm"
        icon={open ? 'expand_less' : 'expand_more'}
        type="button"
        aria-expanded={open}
        onClick={toggle}
      >
        {t('agentVersions.details')}
      </Button>
      <Fold open={open && load !== null}>
        <Box mt="1" pl="2">
          {load === null ? null : load.state === 'loading' ? (
            <ListSkeleton variant="text" count={2} statusLabel={t('agentVersions.detailsLoading')} />
          ) : load.state === 'error' ? (
            <Text size="1" role="alert" style={{ color: 'var(--red-11)' }}>
              {load.message}
            </Text>
          ) : (
            <ul style={{ margin: 0, paddingLeft: 18 }}>
              {lines(load.value).map((line) => (
                <li key={line}>
                  <Text size="1">{line}</Text>
                </li>
              ))}
            </ul>
          )}
        </Box>
      </Fold>
    </Box>
  );
}

function VersionRow({
  agentKey,
  item,
  live,
  who,
  canRollBack,
  onRollBack,
}: {
  agentKey: string;
  item: AgentVersionSummary;
  live: boolean;
  who: string;
  canRollBack: boolean;
  onRollBack: () => void;
}) {
  const { t, i18n } = useTranslation();
  const when = formatDateTime(item.publishedAtTimestamp, i18n.language);
  return (
    <Card role="listitem" padding="sm" selected={live} data-testid="agent-version-row" data-version={item.version}>
      <Flex align="center" gap="2" wrap="wrap">
        <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
          {t('agentVersions.versionLabel', { version: item.version })}
        </Text>
        {live ? (
          <Badge tone="success">
            {t('agentVersions.live')}
          </Badge>
        ) : null}
        {item.source === 'rollback' && item.rolledBackFrom ? (
          <Badge tone="info">
            {t('agentVersions.rolledBackFrom', { version: item.rolledBackFrom })}
          </Badge>
        ) : null}
        {item.source === 'migration' ? (
          <Badge>
            {t('agentVersions.beforeVersions')}
          </Badge>
        ) : null}
      </Flex>
      <Text as="p" size="1" mt="1" style={{ color: 'var(--text-secondary)' }}>
        {item.source === 'migration'
          ? t('agentVersions.migrationMeta', { when })
          : t('agentVersions.publishedMeta', { who, when })}
      </Text>
      {item.note ? (
        <Text as="p" size="2" mt="1" style={{ fontStyle: 'italic', overflowWrap: 'anywhere' }}>
          {item.note}
        </Text>
      ) : null}
      <VersionDetails agentKey={agentKey} version={item.version} />
      {canRollBack && !live ? (
        <Flex mt="1">
          <Button intent="link" size="sm" icon="history" type="button" onClick={onRollBack}>
            {t('agentVersions.rollback')}
          </Button>
        </Flex>
      ) : null}
    </Card>
  );
}

/**
 * The agent's published versions, newest first (OWD-14): who published each and when, the live one marked, and
 * rollback for the agent's editors. A rollback resets the draft to the old version, discarding unpublished
 * changes, and publishes it as the next number; `onRolledBack` reloads the editor.
 */
export function AgentVersionsPanel({
  open,
  onOpenChange,
  agentKey,
  canEdit,
  localEdits,
  reloadKey,
  onRequestPublish,
  onRolledBack,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  agentKey: string;
  canEdit: boolean;
  /** Edits in the editor not saved yet; a rollback discards them too. */
  localEdits: boolean;
  /** Bumped by the editor after it publishes, so an open panel reloads. */
  reloadKey: number;
  onRequestPublish: () => void;
  onRolledBack: (outcome: RollbackOutcome) => Promise<void>;
}) {
  const { t } = useTranslation();
  const [load, setLoad] = useState<Load<AgentVersionsList>>({ state: 'loading' });
  const [names, setNames] = useState<Record<string, string>>({});
  const [target, setTarget] = useState<number | null>(null);
  const [rollingBack, setRollingBack] = useState(false);
  const [rollbackError, setRollbackError] = useState<string | null>(null);
  const [outcome, setOutcome] = useState<RollbackOutcome | null>(null);
  const modalHost = useWorkspaceDrawerNestedModalHost(open);

  const reload = useCallback(async () => {
    setLoad({ state: 'loading' });
    try {
      const list = await AgentsApi.listAgentVersions(agentKey);
      setLoad({ state: 'ready', value: list });
      const ids = [...new Set(list.versions.map((v) => v.publishedBy).filter((id): id is string => Boolean(id)))];
      if (ids.length) {
        UsersApi.getUsersByIds(ids)
          .then((users) => {
            const found: Record<string, string> = {};
            for (const user of users) {
              const label = user?.name?.trim() || user?.email?.trim();
              if (user?.id && label) found[user.id] = label;
            }
            setNames(found);
          })
          .catch(() => setNames({}));
      }
    } catch (e: unknown) {
      setLoad({ state: 'error', message: getUserFacingErrorMessage(e, t('agentVersions.loadFailed')) });
    }
  }, [agentKey, t]);

  useEffect(() => {
    if (open) void reload();
  }, [open, reload, reloadKey]);

  useEffect(() => {
    if (!open) setOutcome(null);
  }, [open]);

  const list = load.state === 'ready' ? load.value : null;
  const unpublished = hasUnpublishedChanges(list, localEdits);
  const next = nextVersionNumber(list);

  const confirmRollback = async (note: string) => {
    if (target === null) return;
    setRollingBack(true);
    setRollbackError(null);
    try {
      const result = await AgentsApi.rollbackAgentVersion(agentKey, target, note);
      const done: RollbackOutcome = {
        from: target,
        result,
        discarded: Boolean(result.discardedUnpublishedChanges) || localEdits,
      };
      await onRolledBack(done);
      setOutcome(done);
      setTarget(null);
      await reload();
    } catch (e: unknown) {
      setRollbackError(getUserFacingErrorMessage(e, t('agentVersions.rollbackFailed')));
    } finally {
      setRollingBack(false);
    }
  };

  return (
    <>
      <WorkspaceRightPanel
        open={open}
        onOpenChange={onOpenChange}
        title={t('agentVersions.panelTitle')}
        icon="history"
        iconSize={20}
        hideFooter
        style={{ width: 'min(26rem, calc(100vw - 20px))', maxWidth: 'calc(100vw - 20px)' }}
      >
        <Flex direction="column" gap="3" p="4" data-testid="agent-versions-panel">
          {outcome ? (
            <Notice tone="success" role="status" data-testid="agent-rollback-outcome">
              {outcome.result.created
                ? t('agentVersions.rolledBack', { from: outcome.from, version: outcome.result.version.version })
                : t('agentVersions.rolledBackUnchanged', {
                    from: outcome.from,
                    version: outcome.result.version.version,
                  })}
              {outcome.discarded ? ` ${t('agentVersions.discarded')}` : ''}
            </Notice>
          ) : null}

          {list && unpublished ? (
            <Notice
              tone="warning"
              data-testid="agent-versions-unpublished"
              action={
                canEdit ? (
                  <Button intent="secondary" size="sm" type="button" onClick={onRequestPublish}>
                    {next ? t('agentVersions.publishAs', { version: next }) : t('agentVersions.publish')}
                  </Button>
                ) : null
              }
            >
              {t('agentVersions.unpublishedCallout')}
            </Notice>
          ) : null}

          {load.state === 'loading' ? (
            <ListSkeleton variant="two-line" count={4} statusLabel={t('agentVersions.loading')} />
          ) : load.state === 'error' ? (
            <Notice
              tone="danger"
              role="alert"
              action={
                <Button intent="secondary" size="sm" type="button" onClick={() => void reload()}>
                  {t('agentVersions.retry')}
                </Button>
              }
            >
              {load.message}
            </Notice>
          ) : load.value.versions.length === 0 ? (
            <div data-testid="agent-versions-empty">
              <EmptyState title={t('agentVersions.empty')} />
            </div>
          ) : (
            <Flex direction="column" gap="2" role="list" className="enter-fade" aria-label={t('agentVersions.panelTitle')}>
              {load.value.versions.map((item) => (
                <VersionRow
                  key={item.version}
                  agentKey={agentKey}
                  item={item}
                  live={item.version === load.value.latestVersion}
                  who={(item.publishedBy && names[item.publishedBy]) || t('agentVersions.unknownPublisher')}
                  canRollBack={canEdit}
                  onRollBack={() => {
                    setRollbackError(null);
                    setTarget(item.version);
                  }}
                />
              ))}
            </Flex>
          )}
        </Flex>
      </WorkspaceRightPanel>

      <VersionNoteDialog
        open={target !== null}
        onOpenChange={(o) => {
          if (!o && !rollingBack) setTarget(null);
        }}
        title={t('agentVersions.rollbackTitle', { version: target ?? '' })}
        body={
          next
            ? t('agentVersions.rollbackBody', { version: target ?? '', next })
            : t('agentVersions.rollbackBodyGeneric', { version: target ?? '' })
        }
        warning={unpublished ? t('agentVersions.rollbackDiscardWarning') : null}
        noteLabel={t('agentVersions.rollbackNoteLabel')}
        confirmLabel={t('agentVersions.rollbackConfirm')}
        busyLabel={t('agentVersions.rollingBack')}
        busy={rollingBack}
        error={rollbackError}
        onConfirm={(note) => void confirmRollback(note)}
        container={modalHost}
      />
    </>
  );
}
