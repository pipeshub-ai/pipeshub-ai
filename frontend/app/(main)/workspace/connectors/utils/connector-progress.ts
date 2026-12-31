import type { TFunction } from 'i18next';
import { formatRelativeTime } from '@/lib/utils/formatters';

/** GET /connectors/:id/progress — see ConnectorProgressResponse in the OpenAPI spec. */
export interface SyncRunCounts {
  found: number;
  new: number;
  changed: number;
  unchanged: number;
  /** Removed records the counts held. Absent on a run recorded before this was counted: show nothing for it. */
  removedCounted?: number;
  filtered: number;
  containers: number;
}

export interface SyncRunError {
  code: SyncErrorCode;
  detail?: string | null;
  runId?: string;
  at?: number;
}

export type SyncErrorCode =
  | 'auth'
  | 'permission'
  | 'rate_limit'
  | 'network'
  | 'source_unavailable'
  | 'not_found'
  | 'config'
  | 'incomplete'
  | 'interrupted'
  | 'unknown';

export interface SyncRun {
  runId: string;
  trigger: 'manual' | 'schedule' | 'enable' | 'startup' | 'resume' | 'follow_up' | 'unknown';
  full: boolean;
  startedAt: number;
  finishedAt?: number;
  phase?: 'starting' | 'people' | 'containers' | 'content' | 'finishing';
  lastActivityAt?: number;
  stalled?: boolean;
  throttledUntil?: number | null;
  outcome?: 'succeeded' | 'partial' | 'failed' | 'stopped' | 'skipped';
  counts: SyncRunCounts;
  filteredByReason?: Record<string, number>;
  unit?: { kind: string; done: number; total?: number | null } | null;
  expectedTotal?: number | null;
  approximate?: boolean;
  error?: SyncRunError;
  skipCode?: string;
  startedBy?: string;
}

export interface IndexingProgress {
  waiting: number;
  inProgress: number;
  failed: number;
  indexedRecently: number;
  perMinute: number;
  etaSeconds: number | null;
  waitingInLine: boolean;
  /** Indexing is paused for this connector: nothing moves until that ends. Absent from an older backend. */
  onHold?: boolean;
}

export interface ReasonGroup {
  indexingStatus: string;
  reason: string | null;
  count: number;
}

export interface ConnectorProgress {
  connectorId: string;
  status: string;
  isActive: boolean;
  run: SyncRun | null;
  lastRun: SyncRun | null;
  recentRuns?: SyncRun[];
  lastError: SyncRunError | null;
  awaitingFirstSync: boolean;
  readyAt?: number | null;
  /** Some records are searchable; false only for a connector with no history and no content. */
  hasSearchableContent?: boolean;
  indexing: IndexingProgress;
  /** Custom sources only: records counted by connector id. */
  recordCounts?: {
    total: number;
    indexed: number;
    /** Waiting, paused or being indexed. */
    indexing: number;
    failed: number;
    indexingStatus: Record<string, number>;
  };
  stats?: {
    stats: { total: number; indexingStatus: Record<string, number> };
    byReason?: ReasonGroup[];
  } | null;
}

export type ProgressTone = 'ok' | 'busy' | 'warn' | 'error' | 'off';

export interface ProgressLine {
  tone: ProgressTone;
  text: string;
  /** 0–100 only when the total is really known; otherwise no bar is drawn. */
  percent: number | null;
  /** Show an indeterminate bar: work is moving but its size is unknown. */
  moving: boolean;
}

const KNOWN_UNITS = new Set([
  'user', 'mailbox', 'drive', 'site', 'bucket', 'share', 'channel', 'space',
  'project', 'repository', 'table', 'feed', 'page', 'container', 'folder',
]);

const K = 'workspace.connectors.progress';

export function unitLabel(t: TFunction, kind: string): string {
  return t(`${K}.units.${KNOWN_UNITS.has(kind) ? kind : 'item'}`);
}

/** "about 10 min": coarse on purpose, since indexing speed varies. */
export function etaLabel(t: TFunction, seconds: number): string {
  const minutes = seconds / 60;
  if (minutes < 1) return t(`${K}.eta.underMinute`);
  if (minutes < 60) {
    const rounded = minutes < 10 ? Math.ceil(minutes) : Math.ceil(minutes / 5) * 5;
    return t(`${K}.eta.minutes`, { n: rounded });
  }
  if (minutes < 6 * 60) return t(`${K}.eta.hours`, { n: Math.round(minutes / 60) });
  return t(`${K}.eta.longer`);
}

export function errorTitle(t: TFunction, code: SyncErrorCode | undefined, source: string): string {
  return t(`${K}.error.${code ?? 'unknown'}.title`, { source });
}

export function errorAction(t: TFunction, code: SyncErrorCode | undefined, source: string): string {
  return t(`${K}.error.${code ?? 'unknown'}.action`, { source });
}

/** Null while nothing is done yet: an empty bar looks stuck, so the moving one is drawn until the first is read. */
function clampPercent(done: number, total: number): number | null {
  if (total <= 0 || done <= 0) return null;
  return Math.min(99, Math.floor((done / total) * 100));
}

function minutesSince(timestamp: number, now: number): number {
  return Math.max(1, Math.round((now - timestamp) / 60000));
}

/** What a run left out, told apart: a file that is not published at the source was left out by no filter. */
export function leftOutCounts(run: SyncRun): { byFilters: number; unpublished: number } {
  const unpublished = run.filteredByReason?.unpublished ?? 0;
  return { byFilters: run.counts.filtered - unpublished, unpublished };
}

const FILTER_REASONS = new Set(['folder', 'date', 'extension', 'created_by']);

/** What a run left out and which filter did it, biggest first: "6,589 left out by a date filter". */
export function leftOutByReason(t: TFunction, run: SyncRun): string[] {
  // Past the size where each file can be told apart, one may be counted twice.
  if (run.approximate) return [];
  return Object.entries(run.filteredByReason ?? {})
    .filter(([, n]) => n > 0)
    .sort(([, a], [, b]) => b - a)
    .map(([reason, n]) =>
      reason === 'unpublished' ? t(`${K}.run.unpublished`, { n })
        : FILTER_REASONS.has(reason) ? t(`${K}.leftOutBy.${reason}`, { n })
          : t(`${K}.run.leftOut`, { n }));
}

/** What the run is doing, in one line. */
function describeRun(t: TFunction, run: SyncRun, source: string, now: number): ProgressLine {
  if (run.throttledUntil) {
    const time = new Date(run.throttledUntil).toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
    return { tone: 'warn', text: t(`${K}.run.throttled`, { source, time }), percent: null, moving: false };
  }
  if (run.stalled && run.lastActivityAt) {
    return {
      tone: 'warn',
      text: t(`${K}.run.stalled`, { n: minutesSince(run.lastActivityAt, now) }),
      percent: null,
      moving: false,
    };
  }
  const { counts } = run;
  if (run.approximate) {
    // Past the size where each record can be told apart, "found" may count some twice: say what is happening, not how many.
    return {
      tone: 'busy',
      text: t(`${K}.stage.reading`, { source }),
      percent: run.unit && run.unit.total ? clampPercent(run.unit.done, run.unit.total) : null,
      moving: true,
    };
  }
  // One site says nothing until it is finished, and what the filters leave out is work too: both looked stuck for hours.
  const { byFilters, unpublished } = leftOutCounts(run);
  const leftOut = (byFilters > 0 ? ` · ${t(`${K}.run.leftOut`, { n: byFilters })}` : '')
    + (unpublished > 0 ? ` · ${t(`${K}.run.unpublished`, { n: unpublished })}` : '');
  if (run.unit && run.unit.total && (run.unit.total > 1 || run.unit.done > 0)) {
    return {
      tone: 'busy',
      text: t(`${K}.run.units`, {
        source,
        // Not `unit`: the number formatter reads that name as its own option and gives up on the separators.
        unitName: unitLabel(t, run.unit.kind),
        done: run.unit.done,
        total: run.unit.total,
        found: counts.found,
      }) + leftOut,
      percent: clampPercent(run.unit.done, run.unit.total),
      moving: true,
    };
  }
  // A total the count has passed was wrong: "12 of 10" is worse than "12 found".
  if (run.expectedTotal && counts.found <= run.expectedTotal) {
    return {
      tone: 'busy',
      text: t(`${K}.run.ofTotal`, { source, found: counts.found, total: run.expectedTotal }),
      percent: clampPercent(counts.found, run.expectedTotal),
      moving: true,
    };
  }
  const key =
    run.phase === 'people' ? 'people'
      : run.phase === 'containers' ? 'containers'
        : run.phase === 'finishing' ? 'finishing'
          : counts.found > 0 || leftOut ? 'content'
            : 'starting';
  return {
    tone: 'busy',
    text: t(`${K}.run.${key}`, {
      source,
      found: counts.found,
      changed: counts.new + counts.changed,
      containers: counts.containers,
    }) + leftOut,
    percent: null,
    moving: true,
  };
}

/**
 * The one line a connector card shows: always answers "is it OK, and what is it doing?".
 * Order matters: a live sync beats indexing, which beats the last outcome.
 */
export function describeConnectorProgress(
  t: TFunction,
  view: ConnectorProgress,
  source: string,
  now: number = Date.now(),
): ProgressLine {
  if (view.status === 'DELETING') return { tone: 'off', text: t(`${K}.removing`), percent: null, moving: true };
  if (!view.isActive) return { tone: 'off', text: t(`${K}.off`), percent: null, moving: false };
  if (view.status === 'QUEUED') return { tone: 'busy', text: t(`${K}.queued`), percent: null, moving: false };
  if (view.run) return describeRun(t, view.run, source, now);
  if (view.status === 'SYNCING' || view.status === 'FULL_SYNCING') {
    // Syncing with no snapshot yet (the run's first seconds) or none that could be written: still not "up to date".
    return {
      tone: 'busy',
      text: t(`${K}.run.starting`, { source, found: 0, changed: 0, containers: 0 }),
      percent: null,
      moving: true,
    };
  }

  const { indexing, lastRun } = view;
  const backlog = indexing.waiting + indexing.inProgress;
  // A stop proves nothing about the source, so a failure from before it still stands.
  if (lastRun?.outcome === 'stopped' && view.lastError != null) {
    return {
      tone: 'error',
      text: t(`${K}.stoppedAfterFailure`, { reason: errorTitle(t, view.lastError.code, source) }),
      percent: null,
      moving: false,
    };
  }
  if (lastRun?.outcome === 'failed') {
    return {
      tone: 'error',
      text: t(`${K}.lastFailed`, { reason: errorTitle(t, (lastRun.error ?? view.lastError)?.code, source) }),
      percent: null,
      moving: false,
    };
  }
  if (backlog > 0) {
    if (indexing.onHold) {
      return { tone: 'off', text: t(`${K}.indexing.onHold`, { n: backlog }), percent: null, moving: false };
    }
    if (indexing.waitingInLine) {
      return { tone: 'busy', text: t(`${K}.indexing.inLine`, { n: backlog }), percent: null, moving: false };
    }
    return {
      tone: 'busy',
      text: indexing.etaSeconds != null
        ? t(`${K}.indexing.leftWithEta`, { n: backlog, eta: etaLabel(t, indexing.etaSeconds) })
        : t(`${K}.indexing.left`, { n: backlog }),
      percent: null,
      moving: true,
    };
  }
  if (lastRun?.outcome === 'skipped') {
    return { tone: 'warn', text: t(`${K}.skipped`), percent: null, moving: false };
  }
  if (lastRun?.outcome === 'stopped') {
    return { tone: 'warn', text: t(`${K}.stopped`), percent: null, moving: false };
  }
  if (!lastRun && !view.hasSearchableContent) {
    return { tone: 'off', text: t(`${K}.notSyncedYet`), percent: null, moving: false };
  }
  // A run that left part of the source unread is not "up to date", however recently it ended.
  const partial = lastRun?.outcome === 'partial';
  // Nor is a connector whose first sync is not searchable yet, such as a repository nobody has pushed to.
  const settingUp = !!lastRun && !partial && view.awaitingFirstSync;
  const base = !lastRun
    // Content synced before run history was kept is not "not synced yet".
    ? t(`${K}.noSyncRecorded`)
    : partial
      ? t(`${K}.partial`)
      : settingUp
        ? t(`${K}.settingUp`)
        : lastRun.finishedAt
          ? t(`${K}.upToDateAgo`, { time: formatRelativeTime(lastRun.finishedAt) })
          : t(`${K}.upToDate`);
  const withFailures = indexing.failed > 0 ? t(`${K}.withFailures`, { base, n: indexing.failed }) : base;
  return {
    tone: partial || indexing.failed > 0 ? 'warn' : settingUp ? 'busy' : 'ok',
    text: withFailures,
    percent: null,
    moving: false,
  };
}

/** How often to ask again: often while something moves, rarely while indexing drains, once a minute at rest. */
export function nextPollMs(view: ConnectorProgress | null | undefined): number {
  if (!view) return 5_000;
  if (view.run || view.status === 'QUEUED' || view.status === 'SYNCING' || view.status === 'FULL_SYNCING') return 5_000;
  if (view.indexing.waiting + view.indexing.inProgress > 0) return 30_000;
  // Never "not at all": a sync this page did not start (a schedule, another tab) would not show, and the line
  // kept saying "Up to date · synced 27 minutes ago" through three later syncs.
  return 60_000;
}
