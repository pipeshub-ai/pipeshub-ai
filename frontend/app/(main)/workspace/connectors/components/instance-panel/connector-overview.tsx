'use client';

import { useId, useState } from 'react';
import { Box, Button, Flex, Grid, Heading, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { formatRelativeTime, formatSnakeCaseTitle } from '@/lib/utils/formatters';
import { useUserPermission } from '@/config';
import type { IndexingStatus } from '@/app/(main)/knowledge-base/types';
import { AiEnrichmentSection } from '@/app/components/indexing-stats/ai-enrichment-section';
import { IndexActionButton } from '@/app/components/indexing-stats/index-action-button';
import { StatusActionButton } from '@/app/components/indexing-stats/indexing-stats-panel';
import {
  deriveClassificationStatus,
  deriveEntitiesStatus,
  deriveRecordsStatus,
} from '@/app/components/indexing-stats/derive-records-status';
import { OverviewStatsGridShimmer } from './overview-stats-shimmer';
import { LastRunSummary, lastRunLines } from './last-run-summary';
import { PermissionProblemList, permissionProblemCount, usePermissionStatus } from './permission-freshness';
import { ConnectorProgressLine } from '../connector-progress-line';
import {
  errorAction,
  errorTitle,
  etaLabel,
  unitLabel,
  type ConnectorProgress,
  type ReasonGroup,
  type SyncRun,
} from '../../utils/connector-progress';
import type { ConnectorInstance, ConnectorStatsResponse } from '../../types';

const K = 'workspace.connectors.progress';

// Failures and missing models need someone; the rest is how the content is.
const NEEDS_ATTENTION = new Set(['FAILED', 'ENABLE_MULTIMODAL_MODELS']);
// The four Records cells split every status between them, so they add up to the total and each click
// opens exactly the records its number counts. BEING_INDEXED is the progress view's waiting + in progress.
const BEING_INDEXED: IndexingStatus[] = ['NOT_STARTED', 'QUEUED', 'PAUSED', 'IN_PROGRESS'];
const NOT_INDEXED: IndexingStatus[] = [
  'EMPTY', 'FILE_TYPE_NOT_SUPPORTED', 'PASSWORD_PROTECTED', 'AUTO_INDEX_OFF', 'SKIPPED', 'ENABLE_MULTIMODAL_MODELS',
];
// Long lists start short: the biggest few, the rest on request.
const ROWS_SHOWN = 3;

/** What the overview can do; absent while the connector is off, so it offers nothing. */
export interface OverviewActions {
  /** Absent while a sync runs: Stop is offered instead. */
  onSync?: () => void;
  onStop?: () => void;
  stopLabel: string;
  onRefresh: () => void;
  onReindexFailed: () => void;
  onManualIndex: () => void;
  onRetryClassification: () => void;
  onRetryEntities: () => void;
  busy: {
    refresh: boolean;
    sync: boolean;
    stop: boolean;
    reindexFailed: boolean;
    manualIndex: boolean;
    retryClassification: boolean;
    retryEntities: boolean;
  };
}

function Section({ title, action, children }: { title: string; action?: React.ReactNode; children: React.ReactNode }) {
  const headingId = useId();
  return (
    <Box asChild>
      <section aria-labelledby={headingId}>
        <Flex direction="column" gap="3">
          <Flex align="center" justify="between" gap="2" wrap="wrap">
            <Heading as="h3" id={headingId} size="3">{title}</Heading>
            {action}
          </Flex>
          {children}
        </Flex>
      </section>
    </Box>
  );
}

function SubLabel({ children }: { children: React.ReactNode }) {
  return <Text size="1" weight="medium" style={{ color: 'var(--gray-11)' }}>{children}</Text>;
}

function Stat({
  label,
  value,
  sub,
  valueColor,
  onClick,
}: {
  label: string;
  value: string | number;
  sub?: string;
  valueColor?: string;
  onClick?: () => void;
}) {
  const body = (
    <Flex asChild direction="column" gap="1" align="start">
      <span>
        <Text size="1" style={{ color: 'var(--gray-11)' }}>{label}</Text>
        <Text size="4" weight="medium" style={{ color: valueColor ?? 'var(--gray-12)' }}>
          {typeof value === 'number' ? value.toLocaleString() : value}
        </Text>
        {sub ? <Text size="1" style={{ color: 'var(--gray-11)' }}>{sub}</Text> : null}
      </span>
    </Flex>
  );
  if (!onClick) return body;
  return (
    <button
      type="button"
      onClick={onClick}
      style={{
        appearance: 'none',
        background: 'none',
        border: 'none',
        padding: 0,
        margin: 0,
        font: 'inherit',
        color: 'inherit',
        textAlign: 'left',
        cursor: 'pointer',
        minHeight: 44,
      }}
    >
      {body}
    </button>
  );
}

/** One line of a list: what it is on the left, its count and action on the right. */
function ListRow({ text, count, action }: { text: string; count?: number; action?: React.ReactNode }) {
  return (
    <Flex justify="between" align="center" gap="3" style={{ padding: 'var(--space-2) 0', borderTop: '1px solid var(--gray-a3)' }}>
      <Text size="2" style={{ color: 'var(--gray-12)', minWidth: 0 }}>{text}</Text>
      <Flex align="center" gap="3" style={{ flexShrink: 0 }}>
        {count != null ? <Text size="2" weight="medium" style={{ color: 'var(--gray-11)' }}>{count.toLocaleString()}</Text> : null}
        {action}
      </Flex>
    </Flex>
  );
}

function durationLabel(t: TFunction, run: SyncRun): string | null {
  if (!run.finishedAt) return null;
  const minutes = Math.round((run.finishedAt - run.startedAt) / 60000);
  return minutes < 1 ? t(`${K}.duration.underMinute`) : t(`${K}.duration.minutes`, { n: minutes });
}

function RunRow({ run, source, details = [] }: { run: SyncRun; source: string; details?: string[] }) {
  const { t } = useTranslation();
  const icon =
    run.outcome === 'succeeded' ? { name: 'check_circle', color: 'var(--jade-11)' }
      : run.outcome === 'failed' ? { name: 'error', color: 'var(--red-11)' }
        : { name: 'remove_circle_outline', color: 'var(--gray-11)' };
  const duration = durationLabel(t, run);
  const changed = run.counts.new + run.counts.changed;
  return (
    <Flex gap="2" align="start" style={{ padding: 'var(--space-2) 0', borderTop: '1px solid var(--gray-a3)' }}>
      <MaterialIcon name={icon.name} size={16} color={icon.color} />
      <Flex direction="column" gap="1" style={{ minWidth: 0 }}>
        <Text size="2" style={{ color: 'var(--gray-12)' }}>
          {t(`${K}.history.line`, {
            kind: t(run.full ? `${K}.history.full` : `${K}.history.quick`),
            trigger: t(`${K}.trigger.${run.trigger}`),
            time: formatRelativeTime(run.startedAt),
          })}
        </Text>
        <Text size="1" style={{ color: 'var(--gray-11)' }}>
          {[
            run.outcome ? t(`workspace.connectors.overview.lastRun.outcome.${run.outcome}`) : null,
            duration,
            t(`${K}.history.counts`, { found: run.counts.found, changed, removed: run.counts.removed }),
            run.outcome === 'failed' ? errorTitle(t, run.error?.code, source) : null,
          ].filter(Boolean).join(' · ')}
        </Text>
        {details.map((line) => (
          <Text key={line} size="1" style={{ color: 'var(--gray-11)' }}>{line}</Text>
        ))}
      </Flex>
    </Flex>
  );
}

/**
 * A syncing connector's overview, in the order a reader asks: is it OK, what do I need
 * to fix, what is indexed, what did the syncs do. Access follows, from the caller.
 */
export function ConnectorOverview({
  instance,
  view,
  stats,
  statsLoading = false,
  actions,
  onViewRecords,
  notices,
  recordsExtra,
}: {
  instance: ConnectorInstance;
  /** Null until the first progress answer arrives, or when it cannot. */
  view: ConnectorProgress | null;
  stats?: ConnectorStatsResponse['data'] | null;
  statsLoading?: boolean;
  actions?: OverviewActions;
  onViewRecords?: (statuses?: IndexingStatus[]) => void;
  /** Shown under the status line: what the connector itself asks of its admin. */
  notices?: React.ReactNode;
  /** Shown at the end of Records, e.g. the code graph's state. */
  recordsExtra?: React.ReactNode;
}) {
  const { t } = useTranslation();
  const source = instance.name?.trim() || instance.type;
  // Sync, stop, reindex and retry all go through routes that check the connector sync permission.
  const locked = !useUserPermission('manageConnectorSync');
  // Open from the start: it is only on screen once the reader asked for the details.
  const [enrichmentOpen, setEnrichmentOpen] = useState(true);
  const [allRuns, setAllRuns] = useState(false);
  const [allProblems, setAllProblems] = useState(false);
  const [details, setDetails] = useState(false);
  const permissions = usePermissionStatus(instance);

  const busy = actions?.busy;
  const loading = statsLoading || Boolean(busy?.refresh);
  const records = loading || !stats?.stats ? null : deriveRecordsStatus(stats);
  const classification = loading ? null : deriveClassificationStatus(stats);
  const entities = loading ? null : deriveEntitiesStatus(stats);
  const indexActionsBusy = Boolean(
    busy && (busy.reindexFailed || busy.manualIndex || busy.retryClassification || busy.retryEntities || busy.sync),
  );

  // The live view leads; until it answers, the stored counts stand in.
  const indexing = view?.indexing;
  const byStatus: Partial<Record<IndexingStatus, number>> = { ...stats?.stats?.indexingStatus };
  const countOf = (statuses: IndexingStatus[]) => statuses.reduce((sum, s) => sum + (byStatus[s] ?? 0), 0);
  const backlog = indexing ? indexing.waiting + indexing.inProgress : countOf(BEING_INDEXED);
  const failed = indexing?.failed ?? records?.failed ?? 0;
  const notIndexed = countOf(NOT_INDEXED);

  const byReason = stats?.byReason ?? [];
  let attentionGroups: ReasonGroup[] = byReason.filter((g) => NEEDS_ATTENTION.has(g.indexingStatus));
  // An older server sends counts without reasons; the failures still need a row.
  if (!attentionGroups.length && records && records.failed > 0) {
    attentionGroups = [{ indexingStatus: 'FAILED', reason: null, count: records.failed }];
  }
  const notIndexedGroups = byReason.filter((g) => NOT_INDEXED.includes(g.indexingStatus as IndexingStatus));
  const classifyFailed = classification?.failed ?? 0;
  const entitiesFailed = entities?.failed ?? 0;
  const permissionProblems = permissionProblemCount(permissions.data);

  const failure = !view || view.run ? null
    : view.lastRun?.outcome === 'failed' ? (view.lastRun.error ?? view.lastError ?? { code: 'unknown' })
      : view.lastRun?.outcome === 'stopped' ? view.lastError
        : null;
  const runs = view?.recentRuns ?? [];
  const shownRuns = allRuns ? runs : runs.slice(0, ROWS_SHOWN);
  const lastSyncDetails = lastRunLines(instance.lastSyncSummary).map((line) =>
    t(`workspace.connectors.overview.lastRun.${line.key}`, { count: line.count }),
  );

  const viewButton = (statuses: IndexingStatus[]) =>
    onViewRecords ? (
      <Button size="1" variant="ghost" onClick={() => onViewRecords(statuses)} style={{ flexShrink: 0 }}>
        {t(`${K}.viewRecords`)}
      </Button>
    ) : null;

  const retryButton = (label: string, onClick: () => void, isBusy: boolean) => (
    <IndexActionButton
      label={t('workspace.connectors.overview.enrichment.retry')}
      ariaLabel={label}
      icon="replay"
      color="orange"
      iconColor="var(--orange-11)"
      onClick={onClick}
      disabled={indexActionsBusy}
      loading={isBusy}
      locked={locked}
    />
  );

  // One list of what needs someone, biggest first.
  const problems: { key: string; text: string; count: number; action: React.ReactNode }[] = [
    ...attentionGroups.map((g) => ({
      key: `${g.indexingStatus}:${g.reason}`,
      text: g.reason || t(`${K}.status.${g.indexingStatus}`, { defaultValue: g.indexingStatus }),
      count: g.count,
      action: viewButton([g.indexingStatus as IndexingStatus]),
    })),
    ...(classifyFailed > 0 ? [{
      key: 'classify',
      text: t(`${K}.attention.aiClassify`),
      count: classifyFailed,
      action: actions ? retryButton(
        `${t('workspace.connectors.overview.retryFailedClassification')} (${classifyFailed})`,
        actions.onRetryClassification,
        busy?.retryClassification ?? false,
      ) : null,
    }] : []),
    ...(entitiesFailed > 0 ? [{
      key: 'entities',
      text: t(`${K}.attention.aiEntities`),
      count: entitiesFailed,
      action: actions ? retryButton(
        `${t('workspace.connectors.overview.retryFailedEntities')} (${entitiesFailed})`,
        actions.onRetryEntities,
        busy?.retryEntities ?? false,
      ) : null,
    }] : []),
  ].sort((a, b) => b.count - a.count);
  const shownProblems = allProblems ? problems : problems.slice(0, ROWS_SHOWN);
  const hasAttention = problems.length > 0 || permissionProblems > 0;
  const hasDetails = notIndexedGroups.length > 0 || Boolean(classification) || Boolean(!loading && stats?.byRecordType?.length);

  return (
    <Flex direction="column" gap="6">
      <Flex direction="column" gap="3">
        {view ? <ConnectorProgressLine view={view} source={source} enrichmentFailed={classifyFailed} /> : null}
        {failure ? (
          <Box style={{ padding: 'var(--space-3)', borderRadius: 'var(--radius-3)', backgroundColor: 'var(--red-a2)', border: '1px solid var(--red-a5)' }}>
            <Flex direction="column" gap="1">
              <Text size="2" weight="medium" style={{ color: 'var(--red-11)' }}>{errorTitle(t, failure.code, source)}</Text>
              <Text size="2" style={{ color: 'var(--gray-12)' }}>{errorAction(t, failure.code, source)}</Text>
              {failure.detail ? (
                <Text size="1" style={{ color: 'var(--gray-11)', wordBreak: 'break-word' }}>
                  {t(`${K}.error.detail`, { detail: failure.detail })}
                </Text>
              ) : null}
            </Flex>
          </Box>
        ) : null}
        {view?.run ? (
          <Flex direction="column" gap="2">
            <SubLabel>{t(`${K}.stage.reading`, { source })}</SubLabel>
            <Grid columns={{ initial: '2', sm: '4' }} gap="3">
              <Stat label={t(`${K}.count.found`)} value={view.run.counts.found} />
              <Stat label={t(`${K}.count.changed`)} value={view.run.counts.new + view.run.counts.changed} />
              <Stat label={t(`${K}.count.unchanged`)} value={view.run.counts.unchanged} />
              <Stat label={t(`${K}.count.removed`)} value={view.run.counts.removed} />
              {view.run.unit ? (
                <Stat
                  label={unitLabel(t, view.run.unit.kind)}
                  value={view.run.unit.total
                    ? `${view.run.unit.done.toLocaleString()} / ${view.run.unit.total.toLocaleString()}`
                    : view.run.unit.done}
                />
              ) : null}
              {view.run.counts.filtered ? <Stat label={t(`${K}.count.filtered`)} value={view.run.counts.filtered} /> : null}
              {view.run.counts.containers ? <Stat label={t(`${K}.count.containers`)} value={view.run.counts.containers} /> : null}
            </Grid>
            {view.run.approximate ? <Text size="1" style={{ color: 'var(--gray-11)' }}>{t(`${K}.approximate`)}</Text> : null}
          </Flex>
        ) : null}
        {notices}
        {actions ? (
          <Flex gap="2" wrap="wrap">
            {actions.onStop ? (
              <StatusActionButton
                label={busy?.stop ? t('workspace.connectors.stopSync.stopping', { defaultValue: 'Stopping…' }) : actions.stopLabel}
                icon="stop_circle"
                onClick={actions.onStop}
                disabled={busy?.stop}
                loading={busy?.stop}
                locked={locked}
              />
            ) : actions.onSync ? (
              <StatusActionButton
                label={t(`${K}.actions.syncNow`)}
                icon="sync"
                onClick={actions.onSync}
                disabled={indexActionsBusy}
                loading={busy?.sync}
                locked={locked}
              />
            ) : null}
            <StatusActionButton
              label={t('action.refresh')}
              icon="refresh"
              onClick={actions.onRefresh}
              disabled={busy?.refresh || indexActionsBusy}
              loading={busy?.refresh}
            />
          </Flex>
        ) : null}
      </Flex>

      {hasAttention ? (
        <Section
          title={t(`${K}.attention.title`)}
          action={
            actions && records && records.failed > 0 ? (
              <IndexActionButton
                label={t(`${K}.actions.reindexFailed`, { n: records.failed })}
                icon="error_outline"
                color="orange"
                iconColor="var(--orange-11)"
                onClick={actions.onReindexFailed}
                disabled={indexActionsBusy}
                loading={busy?.reindexFailed}
                locked={locked}
              />
            ) : null
          }
        >
          {problems.length ? (
            <Flex direction="column">
              {shownProblems.map((p) => (
                <ListRow key={p.key} text={p.text} count={p.count} action={p.action} />
              ))}
              {problems.length > ROWS_SHOWN ? (
                <Button
                  size="1"
                  variant="ghost"
                  aria-expanded={allProblems}
                  onClick={() => setAllProblems((v) => !v)}
                  style={{ alignSelf: 'start', minHeight: 44 }}
                >
                  {allProblems ? t(`${K}.list.showFewer`) : t(`${K}.list.showAll`, { n: problems.length })}
                </Button>
              ) : null}
            </Flex>
          ) : null}
          {permissionProblems > 0 && permissions.data ? (
            <Flex direction="column" gap="2">
              <SubLabel>{t(`${K}.attention.permissions`)}</SubLabel>
              <PermissionProblemList data={permissions.data} />
            </Flex>
          ) : null}
        </Section>
      ) : null}

      {loading || records ? (
      <Section
        title={t(`${K}.records.title`)}
        action={
          <Flex align="center" gap="2" wrap="wrap">
            {actions && records && records.autoIndexOff > 0 ? (
              <IndexActionButton
                label={t(`${K}.actions.manualIndex`, { n: records.autoIndexOff })}
                icon="touch_app"
                color="gray"
                iconColor="var(--gray-11)"
                onClick={actions.onManualIndex}
                disabled={indexActionsBusy}
                loading={busy?.manualIndex}
                locked={locked}
              />
            ) : null}
            {onViewRecords && records ? (
              <Button size="1" variant="ghost" onClick={() => onViewRecords()}>{t(`${K}.records.viewAll`)}</Button>
            ) : null}
          </Flex>
        }
      >
        {loading ? (
          <OverviewStatsGridShimmer />
        ) : records ? (
          <Grid columns={{ initial: '2', sm: '4' }} gap="3">
            <Stat
              label={t(`${K}.records.searchable`)}
              value={records.completed}
              sub={t(`${K}.records.ofTotal`, { total: records.total })}
              onClick={onViewRecords ? () => onViewRecords(['COMPLETED']) : undefined}
            />
            <Stat
              label={t(`${K}.records.indexing`)}
              value={backlog}
              sub={backlog > 0
                ? (indexing?.etaSeconds != null ? etaLabel(t, indexing.etaSeconds) : t(`${K}.eta.unknown`))
                : undefined}
              onClick={onViewRecords ? () => onViewRecords(BEING_INDEXED) : undefined}
            />
            <Stat
              label={t(`${K}.count.failed`)}
              value={failed}
              valueColor={failed > 0 ? 'var(--red-11)' : undefined}
              onClick={onViewRecords ? () => onViewRecords(['FAILED']) : undefined}
            />
            <Stat
              label={t(`${K}.records.notIndexed`)}
              value={notIndexed}
              onClick={onViewRecords ? () => onViewRecords(NOT_INDEXED) : undefined}
            />
          </Grid>
        ) : null}
        {indexing?.waitingInLine ? (
          <Text size="1" style={{ color: 'var(--gray-11)' }}>{t(`${K}.indexing.inLineHelp`)}</Text>
        ) : null}

        {recordsExtra}
        {hasDetails ? (
          <Button
            size="1"
            variant="ghost"
            aria-expanded={details}
            onClick={() => setDetails((v) => !v)}
            style={{ alignSelf: 'start', minHeight: 44 }}
          >
            {details ? t(`${K}.records.hideDetails`) : t(`${K}.records.showDetails`)}
          </Button>
        ) : null}
        {details ? (
          <>
            {notIndexedGroups.length ? (
              <Flex direction="column" gap="1">
                <SubLabel>{t(`${K}.notIndexed.title`)}</SubLabel>
                <Flex direction="column">
                  {notIndexedGroups.map((g) => (
                    <ListRow
                      key={`${g.indexingStatus}:${g.reason}`}
                      text={[t(`${K}.status.${g.indexingStatus}`, { defaultValue: g.indexingStatus }), g.reason].filter(Boolean).join(': ')}
                      count={g.count}
                      action={viewButton([g.indexingStatus as IndexingStatus])}
                    />
                  ))}
                </Flex>
              </Flex>
            ) : null}

            {classification ? (
              <AiEnrichmentSection
                classification={classification}
                entities={entities}
                open={enrichmentOpen}
                onOpenChange={setEnrichmentOpen}
              />
            ) : null}

            {!loading && stats?.byRecordType?.length ? (
              <Flex direction="column" gap="1">
                <SubLabel>{t(`${K}.records.byType`)}</SubLabel>
                <Flex direction="column">
                  {stats.byRecordType.map((rt) => (
                    <ListRow key={rt.recordType} text={formatSnakeCaseTitle(rt.recordType)} count={rt.total} />
                  ))}
                </Flex>
              </Flex>
            ) : null}
          </>
        ) : null}
      </Section>
      ) : null}

      {runs.length || (!view?.run && instance.lastSyncOutcome) ? (
        <Section title={t(`${K}.history.title`)}>
          {runs.length ? (
            <Flex direction="column">
              {shownRuns.map((r, i) => (
                <RunRow key={r.runId} run={r} source={source} details={i === 0 && !view?.run ? lastSyncDetails : undefined} />
              ))}
              {runs.length > ROWS_SHOWN ? (
                <Button
                  size="1"
                  variant="ghost"
                  aria-expanded={allRuns}
                  onClick={() => setAllRuns((v) => !v)}
                  style={{ alignSelf: 'start', minHeight: 44 }}
                >
                  {allRuns ? t(`${K}.list.showFewer`) : t(`${K}.list.showAll`, { n: runs.length })}
                </Button>
              ) : null}
            </Flex>
          ) : (
            <LastRunSummary instance={instance} />
          )}
        </Section>
      ) : null}
    </Flex>
  );
}
