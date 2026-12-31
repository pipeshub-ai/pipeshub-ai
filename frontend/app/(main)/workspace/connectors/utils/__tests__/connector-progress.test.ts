import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, it, expect } from 'vitest';
import type { TFunction } from 'i18next';
import {
  describeConnectorProgress,
  etaLabel,
  nextPollMs,
  type ConnectorProgress,
  type ProgressLine,
  type SyncRun,
} from '../connector-progress';
import enUS from '@/lib/i18n/locales/en-US.json';

// Echoes the key and its params, so tests read which sentence was chosen.
const t = ((key: string, params?: Record<string, unknown>) =>
  params ? `${key.replace('workspace.connectors.progress.', '')} ${JSON.stringify(params)}` : key.replace('workspace.connectors.progress.', '')) as unknown as TFunction;

const NOW = 1_800_000_000_000;

const counts = { found: 0, new: 0, changed: 0, unchanged: 0, removedCounted: 0, filtered: 0, containers: 0 };

function run(partial: Partial<SyncRun> = {}): SyncRun {
  return { runId: 'r1', trigger: 'manual', full: false, startedAt: NOW - 60_000, counts, ...partial };
}

function view(partial: Partial<ConnectorProgress> = {}): ConnectorProgress {
  return {
    connectorId: 'c1',
    status: 'IDLE',
    isActive: true,
    run: null,
    lastRun: null,
    lastError: null,
    awaitingFirstSync: false,
    indexing: { waiting: 0, inProgress: 0, failed: 0, indexedRecently: 0, perMinute: 0, etaSeconds: null, waitingInLine: false },
    ...partial,
  };
}

const describeIt = (v: ConnectorProgress) => describeConnectorProgress(t, v, 'Drive', NOW);

describe('describeConnectorProgress', () => {
  it('shows a bar only when the total is really known', () => {
    const withUnits = describeIt(view({ status: 'SYNCING', run: run({ unit: { kind: 'mailbox', done: 3, total: 12 } }) }));
    expect(withUnits.percent).toBe(25);
    const unknown = describeIt(view({ status: 'SYNCING', run: run({ phase: 'content', counts: { ...counts, found: 40 } }) }));
    expect(unknown.percent).toBeNull();
    expect(unknown.moving).toBe(true);
    expect(unknown.text).toContain('run.content');
  });

  it('draws the moving bar, not an empty one, while the first of several is being read', () => {
    const line = describeIt(view({
      status: 'SYNCING',
      run: run({ unit: { kind: 'space', done: 0, total: 2 }, counts: { ...counts, found: 144 } }),
    }));
    expect(line.percent).toBeNull();
    expect(line.moving).toBe(true);
    expect(line.text).toContain('run.units');
  });

  it('does not sit at "0 of 1" for the whole read of a single site', () => {
    const line = describeIt(view({
      status: 'SYNCING',
      run: run({ phase: 'content', unit: { kind: 'site', done: 0, total: 1 }, counts: { ...counts, found: 1200, new: 1200 } }),
    }));
    expect(line.text).toContain('run.content');
    expect(line.text).toContain('"found":1200');
    expect(line.moving).toBe(true);
  });

  it('says how much the filters leave out, so a read that keeps nothing yet does not look stuck', () => {
    const leftOut = { ...counts, filtered: 3400 };
    const one = describeIt(view({ status: 'SYNCING', run: run({ unit: { kind: 'site', done: 0, total: 1 }, counts: leftOut }) }));
    expect(one.text).toContain('run.content');
    expect(one.text).toContain('run.leftOut {"n":3400}');
    const several = describeIt(view({ status: 'SYNCING', run: run({ unit: { kind: 'site', done: 1, total: 3 }, counts: leftOut }) }));
    expect(several.text).toContain('run.units');
    expect(several.text).toContain('run.leftOut {"n":3400}');
    expect(describeIt(view({ status: 'SYNCING', run: run({ unit: { kind: 'site', done: 1, total: 3 } }) })).text).not.toContain('leftOut');
  });

  it('tells what is not published apart from what the filters leave out', () => {
    const text = (filtered: number, unpublished: number) => describeIt(view({
      status: 'SYNCING', run: run({ counts: { ...counts, filtered }, filteredByReason: { unpublished } }),
    })).text;
    expect(text(40, 40)).toContain('run.unpublished {"n":40}');
    expect(text(40, 40)).not.toContain('leftOut');
    expect(text(42, 40)).toContain('run.leftOut {"n":2}');
    expect(text(42, 40)).toContain('run.unpublished {"n":40}');
  });

  it('never claims 100% while a sync is still running', () => {
    const line = describeIt(view({ status: 'SYNCING', run: run({ expectedTotal: 10, counts: { ...counts, found: 10 } }) }));
    expect(line.percent).toBe(99);
  });

  it('drops a total the count has passed instead of saying "12 of 10"', () => {
    const line = describeIt(view({ status: 'SYNCING', run: run({ expectedTotal: 10, counts: { ...counts, found: 12 } }) }));
    expect(line.text).toContain('run.content');
    expect(line.text).not.toContain('ofTotal');
    expect(line.percent).toBeNull();
  });

  it('gives no count on the card once a sync is too large to count each record once', () => {
    const line = describeIt(view({
      status: 'SYNCING',
      run: run({ approximate: true, counts: { ...counts, found: 700_000 }, unit: { kind: 'user', done: 5, total: 20 } }),
    }));
    expect(line.text).toContain('stage.reading');
    expect(line.text).not.toContain('700');
    expect(line.percent).toBe(25);
  });

  it('puts a rate-limit pause ahead of everything else in a run', () => {
    const line = describeIt(view({ status: 'SYNCING', run: run({ throttledUntil: NOW + 60_000, stalled: true }) }));
    expect(line.tone).toBe('warn');
    expect(line.text).toContain('run.throttled');
  });

  it('says plainly when a run is making no progress', () => {
    const line = describeIt(view({ status: 'SYNCING', run: run({ stalled: true, lastActivityAt: NOW - 25 * 60_000 }) }));
    expect(line.text).toContain('run.stalled');
    expect(line.text).toContain('"n":25');
  });

  it('reports a failed last sync with its reason', () => {
    const line = describeIt(view({ lastRun: run({ outcome: 'failed', finishedAt: NOW, error: { code: 'auth' } }) }));
    expect(line.tone).toBe('error');
    expect(line.text).toContain('error.auth.title');
  });

  it('never calls a stopped sync up to date, and keeps a failure from before the stop', () => {
    const stopped = describeIt(view({ lastRun: run({ outcome: 'stopped', finishedAt: NOW }) }));
    expect(stopped.tone).toBe('warn');
    expect(stopped.text).toBe('stopped');
    const afterFailure = describeIt(
      view({ lastRun: run({ outcome: 'stopped', finishedAt: NOW }), lastError: { code: 'auth' } }),
    );
    expect(afterFailure.tone).toBe('error');
    expect(afterFailure.text).toContain('stoppedAfterFailure');
    expect(afterFailure.text).toContain('error.auth.title');
  });

  it('shows indexing still draining after the sync ended, with an estimate when known', () => {
    const line = describeIt(
      view({
        lastRun: run({ outcome: 'succeeded', finishedAt: NOW }),
        indexing: { waiting: 90, inProgress: 10, failed: 0, indexedRecently: 100, perMinute: 10, etaSeconds: 600, waitingInLine: false },
      }),
    );
    expect(line.text).toContain('indexing.leftWithEta');
  });

  it('tells work stuck behind other work apart from work moving slowly', () => {
    const line = describeIt(
      view({
        lastRun: run({ outcome: 'succeeded', finishedAt: NOW }),
        indexing: { waiting: 5, inProgress: 0, failed: 0, indexedRecently: 0, perMinute: 0, etaSeconds: null, waitingInLine: true },
      }),
    );
    expect(line.text).toContain('indexing.inLine');
  });

  it('says that indexing is paused rather than that work is moving or in line', () => {
    const line = describeIt(
      view({
        lastRun: run({ outcome: 'succeeded', finishedAt: NOW }),
        indexing: { waiting: 5, inProgress: 0, failed: 0, indexedRecently: 40, perMinute: 2, etaSeconds: 150, waitingInLine: true, onHold: true },
      }),
    );
    expect(line.text).toContain('indexing.onHold');
    expect(line).toMatchObject({ tone: 'off', moving: false, percent: null });
  });

  it('is up to date, and says how many items could not be indexed', () => {
    const clean = describeIt(view({ lastRun: run({ outcome: 'succeeded', finishedAt: NOW }) }));
    expect(clean.tone).toBe('ok');
    const withFailures = describeIt(
      view({
        lastRun: run({ outcome: 'succeeded', finishedAt: NOW }),
        indexing: { waiting: 0, inProgress: 0, failed: 3, indexedRecently: 0, perMinute: 0, etaSeconds: null, waitingInLine: false },
      }),
    );
    expect(withFailures.tone).toBe('warn');
    expect(withFailures.text).toContain('withFailures');
  });

  it('does not call a connector whose first sync is not searchable yet up to date', () => {
    const line = describeIt(view({ awaitingFirstSync: true, lastRun: run({ outcome: 'succeeded', finishedAt: NOW }) }));
    expect(line.text).toBe('settingUp');
    expect(line.tone).toBe('busy');
  });

  it('handles a connector that is off, being removed, queued or never synced', () => {
    expect(describeIt(view({ isActive: false })).tone).toBe('off');
    expect(describeIt(view({ status: 'DELETING' })).text).toBe('removing');
    expect(describeIt(view({ status: 'QUEUED' })).text).toBe('queued');
    expect(describeIt(view()).text).toBe('notSyncedYet');
  });

  it('does not call content synced before history was kept "not synced yet"', () => {
    const line = describeIt(view({ hasSearchableContent: true }));
    expect(line.text).toBe('noSyncRecorded');
    expect(line.tone).toBe('ok');
  });
});

describe('describeConnectorProgress, every state', () => {
  const OUTCOMES = [undefined, 'succeeded', 'partial', 'failed', 'stopped', 'skipped'] as const;
  const STATUSES = ['IDLE', 'QUEUED', 'SYNCING', 'FULL_SYNCING', 'DELETING'];
  const RUNS: (SyncRun | null)[] = [
    null,
    run(),
    run({ phase: 'people' }),
    run({ unit: { kind: 'mailbox', done: 14, total: 12 } }),
    run({ unit: { kind: 'something-new', done: 1, total: null } }),
    run({ throttledUntil: NOW + 60_000 }),
    run({ stalled: true, lastActivityAt: NOW - 30 * 60_000 }),
  ];

  function everyState(): ConnectorProgress[] {
    const states: ConnectorProgress[] = [];
    for (const status of STATUSES) for (const isActive of [true, false]) for (const live of RUNS)
      for (const outcome of OUTCOMES) for (const failedBefore of [false, true]) for (const backlog of [0, 7])
        for (const failed of [0, 3]) for (const hasSearchableContent of [false, true]) {
          states.push(view({
            status,
            isActive,
            run: live,
            lastRun: outcome ? run({ outcome, finishedAt: NOW - 300_000 }) : null,
            lastError: failedBefore ? { code: 'auth' } : null,
            hasSearchableContent,
            indexing: { waiting: backlog, inProgress: 0, failed, indexedRecently: 0, perMinute: 0, etaSeconds: null, waitingInLine: false },
          }));
        }
    return states;
  }

  // Built once, and offenders are collected instead of asserted one by one: several thousand states.
  const lines = everyState().map((state) => ({ state, line: describeIt(state) }));
  const offenders = (wrong: (state: ConnectorProgress, line: ProgressLine) => boolean) =>
    lines.filter(({ state, line }) => wrong(state, line)).slice(0, 3);

  it('always has a sentence that exists in English, and a bar that never reads full', () => {
    const english = enUS.workspace.connectors.progress as Record<string, unknown>;
    const lookup = (key: string) => key.split('.').reduce<unknown>((node, part) => (node as Record<string, unknown> | undefined)?.[part], english);
    expect(offenders((_, line) => typeof lookup(line.text.split(' ')[0]) !== 'string')).toEqual([]);
    expect(offenders((_, line) => !['ok', 'busy', 'warn', 'error', 'off'].includes(line.tone))).toEqual([]);
    expect(offenders((_, line) => line.percent != null && (line.percent < 0 || line.percent > 99))).toEqual([]);
  });

  it('says "up to date" only after a sync that read everything, with nothing left to index', () => {
    const upToDate = (line: ProgressLine) => line.text.startsWith('upToDate') || line.text.includes('"base":"upToDate');
    expect(lines.some(({ line }) => upToDate(line))).toBe(true);
    expect(offenders((state, line) => upToDate(line) && !(
      state.lastRun?.outcome === 'succeeded' && state.run === null && state.indexing.waiting === 0
      && state.isActive && state.status === 'IDLE'
    ))).toEqual([]);
  });

  it('is green only when nothing is wrong, running or waiting', () => {
    expect(lines.some(({ line }) => line.tone === 'ok')).toBe(true);
    expect(offenders((state, line) => line.tone === 'ok' && !(
      state.indexing.failed === 0 && (state.lastRun ? state.lastRun.outcome === 'succeeded' : true)
    ))).toEqual([]);
  });

  it('does not call a sync that left part of the source unread up to date', () => {
    const line = describeIt(view({ lastRun: run({ outcome: 'partial', finishedAt: NOW - 300_000 }) }));
    expect(line.tone).toBe('warn');
    expect(line.text).toBe('partial');
  });
});

describe('what the backend can send', () => {
  const SYNC = resolve(process.cwd(), '../backend/python/app/connectors/core');
  /** The string values of one Python enum, read from its source. */
  function enumValues(file: string, name: string): string[] {
    const body = readFileSync(resolve(SYNC, file), 'utf8').split(`class ${name}(`)[1].split(/\n(?=\S)/)[0];
    return [...body.matchAll(/^ {4}[A-Z_]+ = "([a-z_]+)"/gm)].map((m) => m[1]);
  }
  const connectors = enUS.workspace.connectors;

  it('has words for every outcome, and calls only a clean run up to date', () => {
    const outcomes = enumValues('constants.py', 'SyncRunOutcome');
    expect(outcomes).toContain('partial');
    const spec = readFileSync(resolve(process.cwd(), '../backend/nodejs/apps/src/modules/api-docs/pipeshub-openapi.yaml'), 'utf8');
    const documented = spec.match(/enum: \[([a-z_, ]+)\]\n\s+description: Finished runs only/)?.[1].split(', ');
    expect([...(documented ?? [])].sort()).toEqual([...outcomes].sort());
    for (const outcome of outcomes) {
      expect(connectors.overview.lastRun.outcome, outcome).toHaveProperty(outcome);
      const line = describeIt(view({ lastRun: run({ outcome: outcome as SyncRun['outcome'], finishedAt: NOW }) }));
      expect(line.text.startsWith('upToDate'), outcome).toBe(outcome === 'succeeded');
    }
  });

  it('has words for every failure reason, trigger and phase', () => {
    for (const code of enumValues('sync/sync_errors.py', 'SyncErrorCode')) {
      expect(connectors.progress.error, code).toHaveProperty(`${code}.title`);
      expect(connectors.progress.error, code).toHaveProperty(`${code}.action`);
    }
    for (const trigger of enumValues('sync/sync_progress.py', 'SyncTrigger')) {
      expect(connectors.progress.trigger, trigger).toHaveProperty(trigger);
    }
    for (const phase of enumValues('sync/sync_progress.py', 'SyncPhase')) {
      const line = describeIt(view({ status: 'SYNCING', run: run({ phase: phase as SyncRun['phase'] }) }));
      expect(connectors.progress.run, phase).toHaveProperty(line.text.split(' ')[0].replace('run.', ''));
    }
  });
});

describe('etaLabel', () => {
  it('rounds coarsely, since indexing speed varies', () => {
    expect(etaLabel(t, 30)).toBe('eta.underMinute');
    expect(etaLabel(t, 7 * 60)).toContain('"n":7');
    expect(etaLabel(t, 23 * 60)).toContain('"n":25');
    expect(etaLabel(t, 3 * 3600)).toContain('eta.hours');
    expect(etaLabel(t, 10 * 3600)).toBe('eta.longer');
  });
});

describe('nextPollMs', () => {
  it('polls often while syncing, slowly while indexing drains, and once a minute at rest', () => {
    expect(nextPollMs(view({ status: 'SYNCING', run: run() }))).toBe(5_000);
    expect(
      nextPollMs(view({ indexing: { waiting: 4, inProgress: 0, failed: 0, indexedRecently: 0, perMinute: 0, etaSeconds: null, waitingInLine: true } })),
    ).toBe(30_000);
    expect(nextPollMs(view())).toBe(60_000);
  });
});
