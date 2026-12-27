import { PYTHON_JANITOR_TASKS } from '../../janitor/data-retention';
import { registeredJanitorTaskNames } from './registry';
import { STATE_PREFIX, stateFromStored, stateKey } from './state';
import type { JanitorKv } from './types';

export interface JanitorTaskStatus {
  name: string;
  service: string;
  enabled: boolean;
  dryRun: boolean;
  lastRunAt: number | null;
  lastFinishedAt: number | null;
  lastOutcome: string;
  lastCounts: {
    processed: number;
    deleted: number;
    skipped: number;
    failed: number;
  };
  consecutiveFailures: number;
  /** When the next run may start, ms since the epoch (a failing task backs off); null: on its interval. */
  nextAt: number | null;
  /** Where the next run resumes; empty once a pass finished. */
  cursor: Record<string, unknown>;
  backlog?: number;
}

const STATE_KEY = /^(?:.*\/)?services\/janitor\/([^/]+)\/state$/;

async function taskNames(
  kv: Pick<JanitorKv, 'listKeysInDirectory'>,
): Promise<string[]> {
  try {
    const names = new Set<string>();
    for (const key of await kv.listKeysInDirectory(STATE_PREFIX)) {
      const m = STATE_KEY.exec(key);
      if (m?.[1]) names.add(m[1]);
    }
    return [...names];
  } catch {
    return [...PYTHON_JANITOR_TASKS, ...registeredJanitorTaskNames()];
  }
}

/**
 * Every janitor task's last run and where its next one resumes, from the saved states of both services. The attempt
 * ledgers stay out: they name the items that failed. The endpoint is for admins of the install.
 */
export async function readJanitorStatus(
  kv: Pick<JanitorKv, 'get' | 'listKeysInDirectory'>,
): Promise<{ tasks: JanitorTaskStatus[] }> {
  const tasks: JanitorTaskStatus[] = [];
  for (const name of (await taskNames(kv)).sort()) {
    const raw = await kv.get<string>(stateKey(name));
    if (!raw) continue;
    let s;
    try {
      s = stateFromStored(raw, 'unknown');
    } catch {
      continue;
    }
    const c = s.lastCounts;
    tasks.push({
      name,
      service: s.service,
      enabled: s.enabled,
      dryRun: s.dryRun,
      lastRunAt: s.lastRunAt,
      lastFinishedAt: s.lastFinishedAt,
      lastOutcome: s.lastOutcome,
      lastCounts: {
        processed: c.processed ?? 0,
        deleted: c.deleted ?? 0,
        skipped: c.skipped ?? 0,
        failed: c.failed ?? 0,
      },
      consecutiveFailures: s.consecutiveFailures,
      nextAt: s.nextAt,
      cursor: s.cursor,
      ...(s.backlog !== null ? { backlog: s.backlog } : {}),
    });
  }
  return { tasks };
}
