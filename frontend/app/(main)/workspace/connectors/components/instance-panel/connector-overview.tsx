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
import { CategoryInfo } from './category-info';
import { OverviewStatsGridShimmer } from './overview-stats-shimmer';
import { LastRunSummary, lastRunLines } from './last-run-summary';
import { ConnectorProgressLine } from '../connector-progress-line';
import {
  errorAction,
  errorTitle,
  etaLabel,
  leftOutByReason,
  leftOutCounts,
  unitLabel,
  type ConnectorProgress,
  type ReasonGroup,
  type SyncRun,
} from '../../utils/connector-progress';
import type { ConnectorInstance, ConnectorStatsResponse } from '../../types';

const K = 'workspace.connectors.progress';

// Failures and missing models need someone; the rest is how the content is.
const NEEDS_ATTENTION = new Set(['FAILED', 'ENABLE_MULTIMODAL_MODELS']);
// The five Records cells split every status between them, so they add up to the total and each click
// opens exactly the records its number counts.
const BEING_INDEXED: IndexingStatus[] = ['QUEUED', 'IN_PROGRESS'];
// Not started and paused records count as not indexed, yet they still get indexed without another sync.
const UNFINISHED: IndexingStatus[] = ['NOT_STARTED', 'PAUSED', ...BEING_INDEXED];
// Not indexed yet, but it can be: by itself, by Manual index, or once a model that reads images is added.
const NOT_INDEXED: IndexingStatus[] = ['NOT_STARTED', 'PAUSED', 'AUTO_INDEX_OFF', 'ENABLE_MULTIMODAL_MODELS'];
// Cannot be indexed as the file is; only a new version of it changes that.
const NOT_SUPPORTED: IndexingStatus[] = ['EMPTY', 'FILE_TYPE_NOT_SUPPORTED', 'PASSWORD_PROTECTED', 'SKIPPED'];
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
  info,
}: {
  label: string;
  value: string | number;
  sub?: string;
  valueColor?: string;
  onClick?: () => void;
  /** Shown to the right of the cell, outside its button. */
  info?: React.ReactNode;
}) {
  const cell = <StatCell label={label} value={value} sub={sub} valueColor={valueColor} onClick={onClick} />;
  if (!info) return cell;
  return (
    <Flex align="start" gap="1" style={{ alignSelf: 'start', minWidth: 0 }}>
      {cell}
      {info}
    </Flex>
  );
}

function StatCell({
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
        // A cell with a second line makes the row taller; the others must still start at the top, not centre.
        alignSelf: 'start',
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
        : run.outcome === 'partial' ? { name: 'warning', color: 'var(--amber-11)' }
          : { name: 'remove_circle_outline', color: 'var(--gray-11)' };
  const duration = durationLabel(t, run);
  const changed = run.counts.new + run.counts.changed;
  // A quick sync lists only what changed, so its numbers would say far too little.
  const leftOut = run.full ? leftOutByReason(t, run) : [];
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
            // A run too large to count each record once keeps its line without numbers that may be doubled.
            run.approximate ? null : t(`${K}.history.counts`, { found: run.counts.found, changed }),
            run.approximate || run.counts.removedCounted == null
              ? null
              : t(`${K}.history.removed`, { removed: run.counts.removedCounted }),
            run.outcome === 'failed' ? errorTitle(t, run.error?.code, source) : null,
          ].filter(Boolean).join(' · ')}
        </Text>
        {leftOut.length > 0 ? <Text size="1" style={{ color: 'var(--gray-11)' }}>{leftOut.join(' · ')}</Text> : null}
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
  /** `expected` is how many records the clicked number counted, so the list can say why it shows fewer. */
  onViewRecords?: (statuses?: IndexingStatus[], expected?: number) => void;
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

  const busy = actions?.busy;
  const loading = statsLoading || Boolean(busy?.refresh);
  const records = loading || !stats?.stats ? null : deriveRecordsStatus(stats);
  const classification = loading ? null : deriveClassificationStatus(stats);
  const entities = loading ? null : deriveEntitiesStatus(stats);
  const indexActionsBusy = Boolean(
    busy && (busy.reindexFailed || busy.manualIndex || busy.retryClassification || busy.retryEntities || busy.sync),
  );

  // Every number on the Records card comes from the stats, so the cells add up to "of N" and match the list
  // they open; the progress view counts records by connector, not by reach from the app, and only times the backlog.
  const indexing = view?.indexing;
  const byStatus: Partial<Record<IndexingStatus, number>> = { ...stats?.stats?.indexingStatus };
  const countOf = (statuses: IndexingStatus[]) => statuses.reduce((sum, s) => sum + (byStatus[s] ?? 0), 0);
  const backlog = countOf(BEING_INDEXED);
  const failed = countOf(['FAILED']);
  const notIndexed = countOf(NOT_INDEXED);
  const notSupported = countOf(NOT_SUPPORTED);
  // The line sits right above the cells and is read at another moment, from another count: left alone it gives
  // a different backlog than the cells under it. It counts every unfinished record, as the progress answer does,
  // so it never says "up to date" over records still to index. The line and the Being indexed cell each get the
  // time and the paused label for their own count, worked out again from the speed the answer measured.
  const inProgress = byStatus.IN_PROGRESS ?? 0;
  const unfinished = countOf(UNFINISHED);
  const etaFor = (n: number) =>
    indexing?.etaSeconds != null && indexing.perMinute > 0 ? Math.round((n / indexing.perMinute) * 60) : null;
  const indexingShown = indexing && records
    ? {
        ...indexing,
        waiting: unfinished - inProgress,
        inProgress,
        failed,
        etaSeconds: etaFor(unfinished),
        waitingInLine: unfinished > 0 && inProgress === 0 && indexing.indexedRecently === 0,
      }
    : indexing;
  const onHold = Boolean(indexingShown?.onHold) && backlog > 0;
  const backlogEta = etaFor(backlog);
  const beingIndexedLabel = t(`${K}.records.${onHold ? 'onHold' : 'indexing'}`);
  const lineView = view && indexingShown ? { ...view, indexing: indexingShown } : view;

  const byReason = stats?.byReason ?? [];
  let attentionGroups: ReasonGroup[] = byReason.filter((g) => NEEDS_ATTENTION.has(g.indexingStatus));
  // An older server sends counts without reasons; the failures still need a row.
  if (!attentionGroups.length && records && records.failed > 0) {
    attentionGroups = [{ indexingStatus: 'FAILED', reason: null, count: records.failed }];
  }
  const notIndexedGroups = byReason.filter((g) => NOT_INDEXED.includes(g.indexingStatus as IndexingStatus));
  // The stats group no reason for NOT_STARTED, so its row comes from the count.
  const notStarted = byStatus.NOT_STARTED ?? 0;
  if (notStarted > 0 && !notIndexedGroups.some((g) => g.indexingStatus === 'NOT_STARTED')) {
    notIndexedGroups.push({ indexingStatus: 'NOT_STARTED', reason: null, count: notStarted });
  }
  const notSupportedGroups = byReason.filter((g) => NOT_SUPPORTED.includes(g.indexingStatus as IndexingStatus));
  const statusLabel = (s: IndexingStatus) => t(`${K}.status.${s}`, { defaultValue: s });
  const infoFor = (cell: string, categories: string[]) => (
    <CategoryInfo label={t(`${K}.records.infoLabel`, { cell })} categories={categories} />
  );
  const stages = [
    { status: 'IN_PROGRESS' as const, count: inProgress, title: t(`${K}.records.inProgress.title`), text: t(`${K}.records.inProgress.row`) },
    { status: 'QUEUED' as const, count: byStatus.QUEUED ?? 0, title: t(`${K}.records.queued.title`), text: t(`${K}.records.queued.row`) },
  ].filter((s) => s.count > 0);

  const failure = !view || view.run ? null
    : view.lastRun?.outcome === 'failed' ? (view.lastRun.error ?? view.lastError ?? { code: 'unknown' })
      : view.lastRun?.outcome === 'stopped' ? view.lastError
        : view.lastRun?.outcome === 'partial' ? (view.lastRun.error ?? { code: 'incomplete' })
          : null;
  // A partial sync did its work and tries the rest again by itself: a warning, not an error.
  const failureColor = view?.lastRun?.outcome === 'partial' ? 'amber' : 'red';
  const liveRun = view?.run;
  const liveLeftOut = liveRun ? leftOutCounts(liveRun) : null;
  const unpublished = liveRun ? 0 : (instance.lastSyncSummary?.unpublished ?? 0);
  const runs = view?.recentRuns ?? [];
  const shownRuns = allRuns ? runs : runs.slice(0, ROWS_SHOWN);
  const lastSyncDetails = lastRunLines(instance.lastSyncSummary).map((line) =>
    t(`workspace.connectors.overview.lastRun.${line.key}`, { count: line.count }),
  );

  const viewButton = (statuses: IndexingStatus[], expected: number) =>
    onViewRecords ? (
      <Button size="1" variant="ghost" className="touch-size" onClick={() => onViewRecords(statuses, expected)} style={{ flexShrink: 0 }}>
        {t(`${K}.viewRecords`)}
      </Button>
    ) : null;

  // The records list filters by status, not reason, so a row links to its records only when no other row
  // in its list shares its status.
  const rowLink = (groups: ReasonGroup[], g: ReasonGroup) =>
    groups.filter((o) => o.indexingStatus === g.indexingStatus).length === 1
      ? viewButton([g.indexingStatus as IndexingStatus], g.count)
      : null;
  const attentionStatuses = [...new Set(attentionGroups.map((g) => g.indexingStatus as IndexingStatus))];
  // One list of what needs someone, biggest first.
  const problems = attentionGroups.map((g) => ({
    key: `${g.indexingStatus}:${g.reason}`,
    text: g.reason || t(`${K}.status.${g.indexingStatus}`, { defaultValue: g.indexingStatus }),
    count: g.count,
    action: rowLink(attentionGroups, g),
  })).sort((a, b) => b.count - a.count);
  const shownProblems = allProblems ? problems : problems.slice(0, ROWS_SHOWN);
  const hasAttention = problems.length > 0;
  const hasDetails = records?.total !== 0 && (stages.length > 0 || notIndexedGroups.length > 0 || notSupportedGroups.length > 0 || Boolean(classification) || Boolean(!loading && stats?.byRecordType?.length));

  return (
    <Flex direction="column" gap="6">
      <Flex direction="column" gap="3">
        {lineView ? <ConnectorProgressLine view={lineView} source={source} /> : null}
        {failure ? (
          <Box style={{ padding: 'var(--space-3)', borderRadius: 'var(--radius-3)', backgroundColor: `var(--${failureColor}-a2)`, border: `1px solid var(--${failureColor}-a5)` }}>
            <Flex direction="column" gap="1">
              <Text size="2" weight="medium" style={{ color: `var(--${failureColor}-11)` }}>{errorTitle(t, failure.code, source)}</Text>
              <Text size="2" style={{ color: 'var(--gray-12)' }}>{errorAction(t, failure.code, source)}</Text>
              {failure.detail ? (
                <Text size="1" style={{ color: 'var(--gray-11)', wordBreak: 'break-word' }}>
                  {t(`${K}.error.detail`, { detail: failure.detail })}
                </Text>
              ) : null}
            </Flex>
          </Box>
        ) : null}
        {unpublished > 0 ? <Text size="1" style={{ color: 'var(--gray-11)' }}>{t(`${K}.unpublished`, { count: unpublished })}</Text> : null}
        {/* Nothing to break down until something is found: the line says what the sync is doing. */}
        {liveRun && (liveRun.approximate || liveRun.counts.found > 0 || liveRun.counts.filtered > 0 || (liveRun.counts.removedCounted ?? 0) > 0) ? (
          <Flex direction="column" gap="2">
            <Grid columns={{ initial: '2', sm: '4' }} gap="3">
              {liveRun.approximate ? null : (
                <>
                  <Stat label={t(`${K}.count.found`)} value={liveRun.counts.found} />
                  <Stat label={t(`${K}.count.changed`)} value={liveRun.counts.new + liveRun.counts.changed} />
                  <Stat label={t(`${K}.count.unchanged`)} value={liveRun.counts.unchanged} />
                  {liveRun.counts.removedCounted == null ? null : (
                    <Stat label={t(`${K}.count.removed`)} value={liveRun.counts.removedCounted} />
                  )}
                </>
              )}
              {liveRun.unit ? (
                <Stat
                  label={unitLabel(t, liveRun.unit.kind)}
                  value={liveRun.unit.total
                    ? `${liveRun.unit.done.toLocaleString()} / ${liveRun.unit.total.toLocaleString()}`
                    : liveRun.unit.done}
                />
              ) : null}
              {liveLeftOut?.byFilters && !liveRun.approximate ? <Stat label={t(`${K}.count.filtered`)} value={liveLeftOut.byFilters} /> : null}
              {liveLeftOut?.unpublished && !liveRun.approximate ? <Stat label={t(`${K}.count.unpublished`)} value={liveLeftOut.unpublished} /> : null}
            </Grid>
            {liveRun.full && liveLeftOut?.byFilters && !liveRun.approximate ? (
              <Text size="1" style={{ color: 'var(--gray-11)' }}>{leftOutByReason(t, liveRun).join(' · ')}</Text>
            ) : null}
            {liveRun.approximate ? <Text size="1" style={{ color: 'var(--gray-11)' }}>{t(`${K}.approximate`)}</Text> : null}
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
            <Flex align="center" gap="3">
              {problems.some((p) => !p.action) ? viewButton(attentionStatuses, attentionGroups.reduce((sum, g) => sum + g.count, 0)) : null}
              {actions && records && records.failed > 0 ? (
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
              ) : null}
            </Flex>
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
            {onViewRecords && records && records.total > 0 ? (
              <Button size="1" variant="ghost" onClick={() => onViewRecords(undefined, records.total)}>{t(`${K}.records.viewAll`)}</Button>
            ) : null}
          </Flex>
        }
      >
        {loading ? (
          <OverviewStatsGridShimmer />
        ) : records ? (
          <Grid columns={{ initial: '2', sm: '3' }} gap="3">
            <Stat
              label={t(`${K}.records.searchable`)}
              value={records.completed}
              sub={t(`${K}.records.ofTotal`, { total: records.total })}
              onClick={onViewRecords ? () => onViewRecords(['COMPLETED'], records.completed) : undefined}
              info={infoFor(t(`${K}.records.searchable`), [t(`${K}.records.indexed`)])}
            />
            <Stat
              label={beingIndexedLabel}
              value={backlog}
              sub={backlog > 0 && !onHold
                ? (backlogEta != null ? etaLabel(t, backlogEta) : t(`${K}.eta.unknown`))
                : undefined}
              onClick={onViewRecords ? () => onViewRecords(BEING_INDEXED, backlog) : undefined}
              info={infoFor(beingIndexedLabel, [t(`${K}.records.queued.title`), t(`${K}.records.inProgress.title`)])}
            />
            <Stat
              label={t(`${K}.count.failed`)}
              value={failed}
              valueColor={failed > 0 ? 'var(--red-11)' : undefined}
              onClick={onViewRecords ? () => onViewRecords(['FAILED'], failed) : undefined}
              info={infoFor(t(`${K}.count.failed`), [t(`${K}.records.indexingFailed`)])}
            />
            <Stat
              label={t(`${K}.records.notIndexed`)}
              value={notIndexed}
              onClick={onViewRecords ? () => onViewRecords(NOT_INDEXED, notIndexed) : undefined}
              info={infoFor(t(`${K}.records.notIndexed`), NOT_INDEXED.map(statusLabel))}
            />
            <Stat
              label={t(`${K}.records.notSupported`)}
              value={notSupported}
              onClick={onViewRecords ? () => onViewRecords(NOT_SUPPORTED, notSupported) : undefined}
              info={infoFor(t(`${K}.records.notSupported`), NOT_SUPPORTED.map(statusLabel))}
            />
          </Grid>
        ) : null}
        {indexingShown?.waitingInLine && !indexingShown.onHold ? (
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
            {stages.map((s) => (
              <Flex key={s.status} direction="column" gap="1">
                <SubLabel>{s.title}</SubLabel>
                <ListRow text={s.text} count={s.count} action={viewButton([s.status], s.count)} />
              </Flex>
            ))}

            {([
              [t(`${K}.records.notIndexed`), notIndexedGroups],
              [t(`${K}.records.notSupported`), notSupportedGroups],
            ] as const).map(([title, groups]) => groups.length ? (
              <Flex key={title} direction="column" gap="1">
                <SubLabel>{title}</SubLabel>
                <Flex direction="column">
                  {groups.map((g) => (
                    <ListRow
                      key={`${g.indexingStatus}:${g.reason}`}
                      text={[statusLabel(g.indexingStatus as IndexingStatus), g.reason].filter(Boolean).join(': ')}
                      count={g.count}
                      action={rowLink(groups, g)}
                    />
                  ))}
                </Flex>
              </Flex>
            ) : null)}

            {classification ? (
              <AiEnrichmentSection
                classification={classification}
                entities={entities}
                open={enrichmentOpen}
                onOpenChange={setEnrichmentOpen}
                onRetryFailedClassification={actions?.onRetryClassification}
                onRetryFailedEntities={actions?.onRetryEntities}
                isRetryClassificationBusy={busy?.retryClassification ?? false}
                isRetryEntitiesBusy={busy?.retryEntities ?? false}
                retryDisabled={indexActionsBusy}
                retryLocked={locked}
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

      {runs.length || (!view?.run && lastSyncDetails.length) ? (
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
            <LastRunSummary summary={instance.lastSyncSummary} />
          )}
        </Section>
      ) : null}
    </Flex>
  );
}
