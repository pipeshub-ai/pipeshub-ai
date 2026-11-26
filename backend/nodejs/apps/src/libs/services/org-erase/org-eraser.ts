/**
 * Erases one organisation that is due, a step per call: Node asks the connectors service (graph, vectors, knowledge
 * bases, connectors, key-value store) with an entity event and reads its answer from the key-value store; once that
 * says done, Node removes its own documents, files and keys and proves nothing is left. The organisation record stays
 * as a tombstone. Every step can run again.
 */
import type { Logger } from '../logger.service';
import type { KeyValueStoreService } from '../keyValueStore.service';
import type { OrgEraseRepository, OrgEraseRow } from '../../repositories/org-erase/types';
import { parseStored } from '../janitor/state';
import { pathOf, type OrgEraseHooks, type OrgEraseMode } from './hooks';

const HOUR_MS = 3_600_000;
/** The answer is missing after this long: the event was lost or is stuck. */
export const RESULT_WAIT_MS = 2 * HOUR_MS;
const MAX_QUICK_ATTEMPTS = 10;
export const ORG_PURGED_EVENT = 'orgPurged';

/** Under the janitor's prefix: install-wide, outside the organisation's own settings, which the purge erases. */
export const orgPurgeResultKey = (orgId: string): string =>
  `/services/janitor/orgPurge/results/${orgId}`;

/** Where on the organisation record an erase keeps its progress (dotted paths). */
export interface OrgEraseState {
  requestedAt: string;
  attempts: string;
  zeroCheck: string;
  erasedAt: string;
}

export const DELETED_ORG_STATE: OrgEraseState = {
  requestedAt: 'erase.requestedAt',
  attempts: 'erase.attempts',
  zeroCheck: 'erase.zeroCheck',
  erasedAt: 'erase.erasedAt',
};

export interface PurgeResult {
  state: 'done' | 'busy' | 'refused' | 'failed' | 'dryRun';
  graph?: number;
  vector?: number;
  kv?: number;
  counts?: Record<string, number>;
  reason?: string;
}

export interface RedisKeys {
  scan(pattern: string): AsyncIterable<string>;
  del(key: string): Promise<void>;
}

export interface OrgEraserDeps {
  repo: OrgEraseRepository;
  kv: Pick<KeyValueStoreService, 'get' | 'delete'>;
  /** Null without a Redis server: nothing of the organisation is there to remove. */
  redis(): RedisKeys | null;
  publish(eventType: string, payload: Record<string, unknown>): Promise<void>;
  hooks(): OrgEraseHooks;
  logger: Logger;
  resultWaitMs?: number;
}

export interface AdvanceOptions {
  dryRun: boolean;
  mode: OrgEraseMode;
  state: OrgEraseState;
  /** The event the connectors service answers; `orgPurged` unless an edition's own selection has its own. */
  eventType?: string;
}

export type AdvanceOutcome =
  | 'requested'
  | 'waiting'
  | 'erased'
  | 'residual'
  | 'refused'
  | 'dryRun';

/**
 * The connectors service's paid-result cache leaves delete tombstones, 24 h TTL: `[<namespace>:]pc:deleted:{<org>}`
 * from the org purge and `[<namespace>:]pc:deleted:{<org>:<record>}` from a record delete. They fence late writers
 * under the erased organisation; they are not residual data, and deleting them would reopen it to those writers.
 */
export function isPaidCacheTombstone(key: string, orgId: string): boolean {
  const escaped = orgId.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  return new RegExp(`^(?:.*:)?pc:deleted:\\{${escaped}(?::[^:{}]+)?\\}$`).test(
    key,
  );
}

/** The connectors service's accessible-records cache: `[<namespace>:]pipeshub:accessible_records:v1:<kind>:<org>:<id>`. */
const sharedRedisPatterns = (orgId: string): string[] => [
  `*pipeshub:accessible_records:v1:*:${orgId}:*`,
];

export class OrgEraser {
  constructor(private readonly deps: OrgEraserDeps) {}

  /** One step for one organisation the caller selected. */
  async advance(
    org: OrgEraseRow,
    now: Date,
    opts: AdvanceOptions,
  ): Promise<AdvanceOutcome> {
    const orgId = String(org._id);
    const result = await this.readResult(orgId);
    if (opts.dryRun) return this.dryRun(orgId, result, now, opts);

    const requestedAt = pathOf(org, opts.state.requestedAt) as Date | undefined;
    if (!requestedAt) {
      await this.request(orgId, now, opts, false);
      return 'requested';
    }
    switch (result?.state) {
      case 'done':
        return this.finish(orgId, result, now, opts);
      case 'refused':
        // The connectors service found the organisation live in its graph (undeleted by hand): nothing is erased
        // until someone resolves it, by undeleting it here too or by marking it inactive there.
        this.deps.logger.error('Org purge refused: the graph says the org is active', {
          orgId,
          reason: result.reason,
        });
        return 'refused';
      case 'busy':
      case 'dryRun':
        // A pass is bounded: ask for the next one.
        await this.deps.kv.delete(orgPurgeResultKey(orgId));
        await this.request(orgId, now, opts, false);
        return 'requested';
      default:
        break;
    }
    const age = now.getTime() - new Date(requestedAt).getTime();
    if (!result && age < (this.deps.resultWaitMs ?? RESULT_WAIT_MS))
      return 'waiting';
    // After ten tries, once a day: something needs a person.
    const attempts = Number(pathOf(org, opts.state.attempts) ?? 0);
    if (attempts >= MAX_QUICK_ATTEMPTS) {
      this.deps.logger.error('Org purge keeps failing', { orgId, attempts });
      if (age < 24 * HOUR_MS) return 'waiting';
    }
    await this.deps.kv.delete(orgPurgeResultKey(orgId));
    await this.request(orgId, now, opts, true);
    return 'requested';
  }

  private async readResult(orgId: string): Promise<PurgeResult | null> {
    const raw = parseStored(await this.deps.kv.get<string>(orgPurgeResultKey(orgId)));
    return raw !== null && typeof raw === 'object' ? (raw as PurgeResult) : null;
  }

  private async dryRun(
    orgId: string,
    result: PurgeResult | null,
    now: Date,
    opts: AdvanceOptions,
  ): Promise<AdvanceOutcome> {
    if (result?.state !== 'dryRun') {
      // Nothing is written in a dry run: the request is only the event.
      await this.deps.publish(opts.eventType ?? ORG_PURGED_EVENT, {
        orgId,
        dryRun: true,
        requestedAt: now.getTime(),
      });
      return 'requested';
    }
    const retained = this.deps.hooks().retainedKinds(opts.mode);
    this.deps.logger.info('org purge (dry run)', {
      orgId,
      python: result.counts,
      documents: await this.deps.repo.countOrgDocs(orgId, retained),
      kept: [...retained],
    });
    await this.deps.kv.delete(orgPurgeResultKey(orgId));
    return 'dryRun';
  }

  private async request(
    orgId: string,
    now: Date,
    opts: AdvanceOptions,
    retry: boolean,
  ): Promise<void> {
    // Before the connectors service runs: an edition may keep the pointer to the storage settings under the
    // organisation's keys, which that service deletes. A failure throws, so nothing is asked and the next run retries.
    await this.deps.hooks().deleteOrgFiles(orgId);
    await this.deps.publish(opts.eventType ?? ORG_PURGED_EVENT, {
      orgId,
      dryRun: false,
      requestedAt: now.getTime(),
    });
    await this.deps.repo.updateOrg(orgId, {
      set: { [opts.state.requestedAt]: now },
      ...(retry ? { inc: { [opts.state.attempts]: 1 } } : {}),
    });
  }

  private async finish(
    orgId: string,
    python: PurgeResult,
    now: Date,
    opts: AdvanceOptions,
  ): Promise<AdvanceOutcome> {
    const hooks = this.deps.hooks();
    const retained = hooks.retainedKinds(opts.mode);
    // Files written after the request-time delete (late indexing).
    await hooks.deleteOrgFiles(orgId);
    // Read before the accounts go: documents keyed by email are matched by them.
    await hooks.extraDocs(
      orgId,
      await this.deps.repo.listUserEmails(orgId),
      opts.mode,
    );
    const removed = await this.deps.repo.deleteOrgDocs(orgId, retained);
    const redis = this.deps.redis();
    if (redis) {
      const patterns = hooks.redisPatterns(orgId);
      for (const key of patterns.exact) await redis.del(key);
      for (const pattern of [...sharedRedisPatterns(orgId), ...patterns.scan]) {
        for await (const key of redis.scan(pattern)) await redis.del(key);
      }
    }

    const residual = await this.zeroCheck(orgId, python, retained);
    const ok = Object.keys(residual).length === 0;
    await this.deps.repo.updateOrg(orgId, {
      set: {
        [opts.state.zeroCheck]: { at: now, ok, residual },
        ...(ok ? { [opts.state.erasedAt]: now } : {}),
      },
      unset: ok ? hooks.scrubTombstone(opts.mode) : [opts.state.requestedAt],
    });
    await this.deps.kv.delete(orgPurgeResultKey(orgId));
    if (!ok) {
      this.deps.logger.error('Org purge left data behind', { orgId, residual });
      return 'residual';
    }
    await hooks.afterErased(orgId);
    this.deps.logger.info('Org erased', { orgId, removed });
    return 'erased';
  }

  /** Non-zero counts by store; empty means nothing of the organisation is left but its tombstone and what it keeps. */
  private async zeroCheck(
    orgId: string,
    python: PurgeResult,
    retained: ReadonlySet<string>,
  ): Promise<Record<string, number>> {
    const residual: Record<string, number> = {};
    const note = (store: string, count: number): void => {
      if (count > 0) residual[store] = count;
    };
    note('graph', python.graph ?? 0);
    note('vector', python.vector ?? 0);
    note('kv', python.kv ?? 0);
    for (const [kind, n] of Object.entries(
      await this.deps.repo.countOrgDocs(orgId, retained),
    ))
      note(`docs:${kind}`, n);
    for (const [kind, n] of Object.entries(
      await this.deps.hooks().extraResidual(orgId),
    ))
      note(kind, n);
    const redis = this.deps.redis();
    if (redis) {
      let left = 0;
      // A Redis key-value store holds these under its own prefix; they go after this check.
      const kept = [orgPurgeResultKey(orgId), ...this.deps.hooks().keptKeys(orgId)];
      for await (const key of redis.scan(`*${orgId}*`)) {
        if (!kept.some((k) => key.endsWith(k)) && !isPaidCacheTombstone(key, orgId))
          left += 1;
      }
      note('redis', left);
    }
    return residual;
  }
}
