/**
 * Erases one organisation that is due, a step per call: Node asks the connectors service (graph, vectors, knowledge
 * bases, connectors, key-value store) with an entity event and reads its answer from the key-value store; once that
 * says done, Node removes its own documents, files and keys and proves nothing is left. The organisation record stays
 * as a tombstone. Every step can run again.
 */
import type { Logger } from '../logger.service';
import type { KeyValueStoreService } from '../keyValueStore.service';
import type {
  OrgEraseProgress,
  OrgEraseRepository,
} from '../../repositories/org-erase/types';
import { parseStored } from '../janitor/state';
import { SESSION_ENDED_PREFIX } from '../../utils/session-ended-marker';
import {
  CITATION_BACKFILL_DONE_PREFIX,
  CITATION_PARKED_PREFIX,
} from '../../utils/citation-parked-keys';
import type { OrgEraseHooks, OrgEraseMode } from './hooks';

const HOUR_MS = 3_600_000;
const SWEEP_ATTEMPTS = 3;
/** How long before a session-end sweep that failed every try is tried again. */
export const SWEEP_RETRY_MS = 60_000;

/**
 * Where the query service records which connection each person last used, `<prefix><orgId>/...`
 * (`connection_guard.USED_DIRECTORY`). The connectors service may not delete under it, so the erase here does.
 */
export const CONNECTIONS_USED_PREFIX = '/services/agents/connections-used/';

/** The answer is missing after this long: the event was lost or is stuck. */
export const RESULT_WAIT_MS = 2 * HOUR_MS;
const MAX_QUICK_ATTEMPTS = 10;
/** A failed final check waits 1 h, doubling per failed check, up to this. */
const MAX_RETRY_WAIT_MS = 7 * 24 * HOUR_MS;
export const ORG_PURGED_EVENT = 'orgPurged';

/** Under the janitor's prefix: install-wide, outside the organisation's own settings, which the purge erases. */
export const orgPurgeResultKey = (orgId: string): string =>
  `/services/janitor/orgPurge/results/${orgId}`;

/**
 * Written before every live request and removed once the organisation is erased: the connectors service goes on without
 * the organisation's graph node (removed last by an earlier pass, or lost) only when this is there.
 */
export const orgPurgeRequestedKey = (orgId: string): string =>
  `/services/janitor/orgPurge/requested/${orgId}`;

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
  kv: Pick<
    KeyValueStoreService,
    'get' | 'set' | 'delete' | 'listKeysInDirectory'
  >;
  /** Null without a Redis server: nothing of the organisation is there to remove. */
  redis(): RedisKeys | null;
  publish(eventType: string, payload: Record<string, unknown>): Promise<void>;
  hooks(): OrgEraseHooks;
  logger: Logger;
  resultWaitMs?: number;
}

export interface AdvanceOptions {
  dryRun: boolean;
  /** Also the track the progress is kept under. */
  mode: OrgEraseMode;
  /** The event the connectors service answers; `orgPurged` unless an edition's own selection has its own. */
  eventType?: string;
}

export type AdvanceOutcome =
  'requested' | 'waiting' | 'erased' | 'residual' | 'refused' | 'dryRun';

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

/**
 * The connectors service's accessible-records cache (`[<namespace>:]pipeshub:accessible_records:v1:<kind>:<org>:<id>`)
 * and the org's viewer-scope version counter, which has no TTL (`[<namespace>:]pipeshub:viewer_scopes:v1:ver:<org>`).
 * Then keys that expire but name the organisation, so the zero check would find them for up to a day: the sign-in
 * revocations of its people and sessions (`harness:signin:revoked:<org>[:…]`, 24 h; nobody of the org is left to
 * sign in), the agent runs' spend (`harness:spend:{<org>:<run>}`), and the paid-result cache's refresh markers
 * (`pc:refresh:{<org>:<record>}:<event>`, `pc:refreshdone:…`; its `pc:deleted` tombstones stay and fence the late
 * writers). Last, keys without an expiry: the permission epochs of its connectors, collections and people
 * (`state:epoch:ge:<org>:…`, `state:epoch:pe:<org>:…`) and the indexing passes' places (`state:indexing:<pass>:<org>`).
 */
const sharedRedisPatterns = (orgId: string): string[] => [
  `*pipeshub:accessible_records:v1:*:${orgId}:*`,
  `*pipeshub:viewer_scopes:v1:ver:${orgId}`,
  `*harness:signin:revoked:${orgId}`,
  `*harness:signin:revoked:${orgId}:*`,
  `*harness:spend:{${orgId}:*`,
  `*pc:refresh:{${orgId}:*`,
  `*pc:refreshdone:{${orgId}:*`,
  `*state:epoch:ge:${orgId}:*`,
  `*state:epoch:pe:${orgId}:*`,
  `*state:indexing:*:${orgId}`,
];

/** A Redis glob with `*` as its only wildcard, as a whole-key regular expression. */
const globMatcher = (pattern: string): RegExp =>
  new RegExp(
    `^${pattern
      .split('*')
      .map((part) => part.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'))
      .join('.*')}$`,
    // Redis' `*` matches any byte, newlines included.
    's',
  );

export class OrgEraser {
  /** Erased organisations whose session-end records could not be swept yet: swept again until they are. */
  private readonly unswept = new Set<string>();
  private sweepTimer: ReturnType<typeof setTimeout> | undefined;

  constructor(private readonly deps: OrgEraserDeps) {}

  /** One step for one organisation the caller selected. */
  async advance(
    orgId: string,
    now: Date,
    opts: AdvanceOptions,
  ): Promise<AdvanceOutcome> {
    const result = await this.readResult(orgId);
    if (opts.dryRun) return this.dryRun(orgId, result, now, opts);

    const progress = await this.deps.repo.getProgress(orgId, opts.mode);
    const requestedAt = progress.requestedAt;
    if (!requestedAt) {
      // A failed final check backs off before asking again.
      if (progress.retryAt && now < progress.retryAt) return 'waiting';
      await this.request(orgId, now, opts, false);
      return 'requested';
    }
    switch (result?.state) {
      case 'done':
        return this.finish(orgId, result, now, opts, progress);
      case 'refused':
        // The connectors service found the organisation live in its graph (undeleted by hand), or found data of it
        // without its node and no request mark: nothing is erased until someone resolves it.
        this.deps.logger.error('Org purge refused by the connectors service', {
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
      case 'failed':
      case undefined:
      default:
        break;
    }
    const age = now.getTime() - requestedAt.getTime();
    if (!result && age < (this.deps.resultWaitMs ?? RESULT_WAIT_MS))
      return 'waiting';
    // After ten tries, once a day: something needs a person.
    const attempts = progress.attempts ?? 0;
    if (attempts >= MAX_QUICK_ATTEMPTS) {
      this.deps.logger.error('Org purge keeps failing', { orgId, attempts });
      if (age < 24 * HOUR_MS) return 'waiting';
    }
    await this.deps.kv.delete(orgPurgeResultKey(orgId));
    await this.request(orgId, now, opts, true);
    return 'requested';
  }

  private async readResult(orgId: string): Promise<PurgeResult | null> {
    const raw = parseStored(
      await this.deps.kv.get<string>(orgPurgeResultKey(orgId)),
    );
    return raw !== null && typeof raw === 'object'
      ? (raw as PurgeResult)
      : null;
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
    // Files go in finish(), after the connectors service has confirmed the organisation is inactive.
    // secret-writes: not a configuration key (an org purge request time, plain text by the key registry, never a secret)
    await this.deps.kv.set<string>(
      orgPurgeRequestedKey(orgId),
      JSON.stringify({ at: now.getTime() }),
    );
    await this.deps.publish(opts.eventType ?? ORG_PURGED_EVENT, {
      orgId,
      dryRun: false,
      requestedAt: now.getTime(),
    });
    await this.deps.repo.markRequested(orgId, opts.mode, now, retry);
  }

  private async finish(
    orgId: string,
    python: PurgeResult,
    now: Date,
    opts: AdvanceOptions,
    progress: OrgEraseProgress,
  ): Promise<AdvanceOutcome> {
    const hooks = this.deps.hooks();
    const retained = hooks.retainedKinds(opts.mode);
    // First: the storage settings it resolves through stay until afterErased, and a failure throws before any
    // document goes.
    const filesLeft = await hooks.deleteOrgFiles(orgId);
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
      // A SCAN reads the whole keyspace whatever its pattern, so the patterns that name the organisation share one pass
      // over the keys that do; any other is scanned on its own.
      const all = [...sharedRedisPatterns(orgId), ...patterns.scan];
      const named = all.filter((p) => p.includes(orgId) && !/[?[\\]/.test(p));
      const matchers = named.map(globMatcher);
      for await (const key of redis.scan(`*${orgId}*`)) {
        if (matchers.some((m) => m.test(key))) await redis.del(key);
      }
      for (const pattern of all.filter((p) => !named.includes(p))) {
        for await (const key of redis.scan(pattern)) await redis.del(key);
      }
    }

    // This service writes them; whatever the sweep could not remove is counted as residual below.
    await this.sweepSessionEnds(orgId, 'beforeCheck');
    const residual = await this.zeroCheck(orgId, python, retained);
    if (filesLeft > 0) residual.files = filesLeft;
    const ok = Object.keys(residual).length === 0;
    const checks = (progress.residualChecks ?? 0) + 1;
    const retryAt = ok
      ? undefined
      : new Date(
          now.getTime() +
            Math.min(HOUR_MS * 2 ** (checks - 1), MAX_RETRY_WAIT_MS),
        );
    await this.deps.repo.markChecked(
      orgId,
      opts.mode,
      { at: now, ok, residual },
      hooks.scrubTombstone(opts.mode),
      retryAt,
    );
    await this.deps.kv.delete(orgPurgeResultKey(orgId));
    if (retryAt) {
      this.deps.logger.error('Org purge left data behind', {
        org_id: orgId,
        residual: Object.keys(residual).sort().join(','),
        residual_checks: checks,
        retry_at: retryAt.toISOString(),
      });
      return 'residual';
    }
    if (!(await this.sweepSessionEnds(orgId, 'erased'))) {
      this.unswept.add(orgId);
      this.scheduleSweep();
    }
    await hooks.afterErased(orgId);
    await this.deps.kv.delete(orgPurgeRequestedKey(orgId));
    this.deps.logger.info('Org erased', { orgId, removed });
    return 'erased';
  }

  /**
   * Removes the organisation's session-end records: before the zero check, and again once the erase is stamped for one
   * written meanwhile (a held record retried while the erase ran); a held record written later is removed by its own
   * writer. Answers whether the records went. `stage` says which: a failure before the check is counted as residual by
   * that check (nothing is erased yet); one after the stamp is swept again later (`unswept`).
   */
  private async sweepSessionEnds(
    orgId: string,
    stage: 'beforeCheck' | 'erased',
  ): Promise<boolean> {
    // Tried a few times here before giving up.
    let failure: unknown;
    for (let attempt = 0; attempt < SWEEP_ATTEMPTS; attempt++) {
      try {
        // And the citation checks' parked records of the org (record ids, times): nothing of it is checked again.
        for (const prefix of [
          SESSION_ENDED_PREFIX,
          CITATION_PARKED_PREFIX,
          // Which connection each person last used.
          CONNECTIONS_USED_PREFIX,
        ]) {
          for (const key of await this.deps.kv.listKeysInDirectory(
            `${prefix}${orgId}/`,
          )) {
            await this.deps.kv.delete(key);
          }
        }
        // And the citation backfill's mark that the org is done (a time).
        await this.deps.kv.delete(`${CITATION_BACKFILL_DONE_PREFIX}${orgId}`);
        return true;
      } catch (error) {
        failure = error;
      }
    }
    this.deps.logger.warn(
      stage === 'erased'
        ? 'Session-end records of an erased organisation not swept'
        : 'Session-end records not swept before the final check; the check counts them as left',
      {
        orgId,
        error_type: failure instanceof Error ? failure.name : typeof failure,
      },
    );
    return false;
  }

  /** Sweeps again every erased organisation whose session-end records are still left; answers how many still are. */
  async retryUnsweptSessionEnds(): Promise<number> {
    for (const orgId of [...this.unswept]) {
      if (await this.sweepSessionEnds(orgId, 'erased'))
        this.unswept.delete(orgId);
    }
    if (this.unswept.size > 0) this.scheduleSweep();
    return this.unswept.size;
  }

  private scheduleSweep(): void {
    if (this.sweepTimer !== undefined) return;
    this.sweepTimer = setTimeout(() => {
      this.sweepTimer = undefined;
      void this.retryUnsweptSessionEnds();
    }, SWEEP_RETRY_MS);
    this.sweepTimer.unref();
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
    note(
      'kv:sessionEnded',
      (
        await this.deps.kv.listKeysInDirectory(
          `${SESSION_ENDED_PREFIX}${orgId}/`,
        )
      ).length,
    );
    note(
      'kv:connectionsUsed',
      (
        await this.deps.kv.listKeysInDirectory(
          `${CONNECTIONS_USED_PREFIX}${orgId}/`,
        )
      ).length,
    );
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
      const kept = [
        orgPurgeResultKey(orgId),
        orgPurgeRequestedKey(orgId),
        ...this.deps.hooks().keptKeys(orgId),
      ];
      for await (const key of redis.scan(`*${orgId}*`)) {
        if (
          !kept.some((k) => key.endsWith(k)) &&
          !isPaidCacheTombstone(key, orgId)
        )
          left += 1;
      }
      note('redis', left);
    }
    return residual;
  }
}
