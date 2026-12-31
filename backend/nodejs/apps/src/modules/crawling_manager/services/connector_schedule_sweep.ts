import { Queue, Worker } from 'bullmq';
import {
  PgJobQueue,
  PgJobWorker,
} from '../../../libs/services/pg-job-queue.service';
import { usesPgScheduler } from './crawling_pg';
import { inject, injectable } from 'inversify';
import { Logger } from '../../../libs/services/logger.service';
import { RedisConfig } from '../../../libs/types/redis.types';
import {
  runWithRequestContext,
  newSystemRoot,
} from '../../../libs/context/request-context';
import { classifyError, levelFor } from '../../../libs/utils/error-class';
import { AppConfig } from '../../tokens_manager/config/config';
import { CrawlingSchedulerService } from './crawling_service';
import {
  crawlingQueuePrefix,
  crawlingRedisProvider,
  jobStoreErrorListener,
} from './crawling_queue';
import { reconcileConnectorSchedule } from './connector_schedule_orchestrator';
import * as scheduledConnectorsClient from '../utils/scheduled_connectors_client';

// Kept off 'crawling-scheduler': that worker treats every job as a crawl.
export const SWEEP_QUEUE_NAME = 'connector-schedule-sweep';
const SWEEP_JOB_NAME = 'sweep';
const SWEEP_STARTUP_JOB_ID = 'sweep-startup';
const DEFAULT_SWEEP_INTERVAL_MINUTES = 15;
// How BullMQ's worker begins the plain Error it emits when it could not add a repeatable job's next run.
const NEXT_RUN_NOT_SCHEDULED =
  'Failed to add repeatable job for next iteration';
// The startup sweep runs while the connector service may still be starting (one container starts both),
// so its listing is retried for about three minutes, like the scheduled-jobs backfill.
const STARTUP_LISTING_ATTEMPTS = 10;
const STARTUP_LISTING_FIRST_DELAY_MS = 2_000;
const STARTUP_LISTING_MAX_DELAY_MS = 30_000;

const JOB_NAME_CONNECTOR_ID =
  /-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/i;

/** The connector id a crawl job name ends in, or null for a name without one. */
export const connectorIdOfJobName = (name: string): string | null =>
  JOB_NAME_CONNECTOR_ID.exec(name)?.[1] ?? null;

export interface SweepSummary {
  checked: number;
  repaired: number;
  driftFixed: number;
  orphansRemoved: number;
  deletedRemoved: number;
  errors: number;
  aborted: boolean;
  durationMs: number;
}

export const sweepIntervalMinutes = (): number => {
  const parsed = parseInt(
    process.env.CONNECTOR_SCHEDULE_SWEEP_INTERVAL_MINUTES ??
      String(DEFAULT_SWEEP_INTERVAL_MINUTES),
    10,
  );
  return Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
};

/**
 * Repairs connector crawl schedules that the in-request reconcile failed to
 * create, drifted, or left behind. Runs as a repeatable BullMQ job on its own
 * queue so only one Node replica sweeps per tick.
 */
@injectable()
export class ConnectorScheduleSweepService {
  private readonly logger = Logger.getInstance({
    service: 'ConnectorScheduleSweepService',
  });
  private queue: Queue | PgJobQueue | null = null;
  private worker: Worker | PgJobWorker | null = null;
  // close() waits for the running job, so the startup wait must end when the service closes
  private readonly closing = new AbortController();

  constructor(
    @inject(CrawlingSchedulerService)
    private readonly scheduler: CrawlingSchedulerService,
    @inject('AppConfig') private readonly appConfig: AppConfig,
    @inject('RedisConfig') private readonly redisConfig: RedisConfig,
  ) {}

  async start(): Promise<void> {
    const intervalMinutes = sweepIntervalMinutes();
    if (intervalMinutes === 0) {
      this.logger.info('Connector schedule sweep disabled');
      return;
    }

    try {
      const run = async (job: { id?: string }): Promise<void> => {
        await this.runJob(job);
      };
      if (usesPgScheduler()) {
        // no Redis: the same one-sweeper-per-tick contract on PostgreSQL (claimed with SKIP LOCKED)
        const queue = new PgJobQueue(SWEEP_QUEUE_NAME, {
          removeOnComplete: 10,
          removeOnFail: 10,
        });
        this.queue = queue;
        const worker = new PgJobWorker(SWEEP_QUEUE_NAME, run, {
          concurrency: 1,
        });
        // an emitted 'error' with no listener would crash the process on a transient database error
        worker.on(
          'error',
          jobStoreErrorListener((level, error) => {
            this.logger[level]('connector schedule sweep worker error', {
              error,
            });
          }),
        );
        this.worker = worker;
        await queue.upsertJobScheduler(
          SWEEP_JOB_NAME,
          { every: intervalMinutes * 60_000 },
          { name: SWEEP_JOB_NAME },
        );
        await queue.add(
          SWEEP_JOB_NAME,
          {},
          {
            jobId: SWEEP_STARTUP_JOB_ID,
            removeOnComplete: true,
            removeOnFail: true,
          },
        );
        this.logger.info('Connector schedule sweep started', {
          intervalMinutes,
          scheduler: 'postgres',
        });
        return;
      }
      const provider = crawlingRedisProvider(this.redisConfig);
      const prefix = crawlingQueuePrefix(provider);
      const queueClient = provider.createClient({ blocking: true });
      const workerClient = provider.createClient({ blocking: true });
      this.queue = new Queue(SWEEP_QUEUE_NAME, {
        connection: queueClient,
        prefix,
        defaultJobOptions: { removeOnComplete: 10, removeOnFail: 10 },
      });
      this.worker = new Worker(SWEEP_QUEUE_NAME, run, {
        connection: workerClient,
        prefix,
        concurrency: 1,
      });
      // BullMQ emits 'error' asynchronously; without a listener Node treats it as uncaught.
      // The Redis client reconnects by itself, and every failed attempt is one of these events.
      const onQueueError = jobStoreErrorListener((level, error) => {
        this.logger[level]('Connector schedule sweep queue error', { error });
      });
      const onWorkerError = jobStoreErrorListener((level, error) => {
        this.logger[level]('Connector schedule sweep worker error', { error });
      });
      queueClient.on('ready', onQueueError.recovered);
      workerClient.on('ready', onWorkerError.recovered);
      this.queue.on('error', onQueueError);
      this.worker.on('error', (error) => {
        // Not a reconnect attempt: the next sweep was not scheduled, and nothing retries that.
        if (error.message.startsWith(NEXT_RUN_NOT_SCHEDULED)) {
          this.logger.error('Connector schedule sweep worker error', { error });
          return;
        }
        onWorkerError(error);
      });

      // Idempotent across replicas and restarts; a changed interval replaces the old one.
      await this.queue.upsertJobScheduler(
        SWEEP_JOB_NAME,
        { every: intervalMinutes * 60_000 },
        { name: SWEEP_JOB_NAME },
      );
      // Repairs state after a Redis flush or deploy without waiting a full tick.
      await this.queue.add(
        SWEEP_JOB_NAME,
        {},
        {
          jobId: SWEEP_STARTUP_JOB_ID,
          removeOnComplete: true,
          removeOnFail: true,
        },
      );
      this.logger.info('Connector schedule sweep started', { intervalMinutes });
    } catch (error) {
      // Defensive job only; never block app startup on it.
      this.logger.error('Failed to start connector schedule sweep', {
        error,
      });
    }
  }

  private runJob(job: { id?: string }): Promise<SweepSummary> {
    return runWithRequestContext({ rootId: newSystemRoot() }, () =>
      this.sweep({ waitForConnectorService: job.id === SWEEP_STARTUP_JOB_ID }),
    );
  }

  private async listScheduledConnectors(
    waitForConnectorService: boolean,
  ): Promise<scheduledConnectorsClient.ScheduledConnectorListing> {
    let delay = STARTUP_LISTING_FIRST_DELAY_MS;
    for (let attempt = 1; ; attempt++) {
      try {
        return await scheduledConnectorsClient.fetchAllScheduledConnectors(
          this.appConfig,
        );
      } catch (error) {
        if (
          !waitForConnectorService ||
          attempt >= STARTUP_LISTING_ATTEMPTS ||
          this.closing.signal.aborted
        ) {
          throw error;
        }
        this.logger.info(
          'Connector service not reachable yet; the startup schedule sweep retries',
          {
            attempt,
            retryInMs: delay,
            error,
          },
        );
        if (await this.sleepUnlessClosed(delay)) throw error;
        delay = Math.min(delay * 2, STARTUP_LISTING_MAX_DELAY_MS);
      }
    }
  }

  /** Resolves true when the service closed during the wait. */
  private sleepUnlessClosed(ms: number): Promise<boolean> {
    const { signal } = this.closing;
    return new Promise<boolean>((resolve) => {
      const done = (): void => {
        clearTimeout(timer);
        signal.removeEventListener('abort', done);
        resolve(signal.aborted);
      };
      const timer = setTimeout(done, ms);
      signal.addEventListener('abort', done);
    });
  }

  async sweep({
    waitForConnectorService = false,
  }: { waitForConnectorService?: boolean } = {}): Promise<SweepSummary> {
    const started = Date.now();
    const summary: SweepSummary = {
      checked: 0,
      repaired: 0,
      driftFixed: 0,
      orphansRemoved: 0,
      deletedRemoved: 0,
      errors: 0,
      aborted: false,
      durationMs: 0,
    };
    const finish = (): SweepSummary => {
      summary.durationMs = Date.now() - started;
      this.logger.info('Connector schedule sweep finished', { ...summary });
      return summary;
    };

    let desired: scheduledConnectorsClient.ScheduledConnectorRecord[];
    let listingPartial: boolean;
    let snapshot: Awaited<
      ReturnType<CrawlingSchedulerService['listRepeatableSchedules']>
    >;
    let live: typeof snapshot;
    let paused: Set<string>;
    try {
      // Snapshot before fetching: a schedule a user creates mid-sweep is not in
      // it, so it can never be mistaken for an orphan.
      snapshot = await this.scheduler.listRepeatableSchedules();
      const listing = await this.listScheduledConnectors(
        waitForConnectorService,
      );
      desired = listing.items;
      listingPartial = listing.partial;
      // Read again for the per-connector match: the listing can wait minutes for the
      // connector service, and a schedule lost meanwhile must still be recreated.
      live = await this.scheduler.listRepeatableSchedules();
      paused = new Set(
        [...(await this.scheduler.getPausedJobs()).values()].map(
          (p) => p.connectorId,
        ),
      );
    } catch (error) {
      // The listing carries a token this server minted: a refusal is our configuration, not somebody's expired sign-in.
      const { status } = error as { status?: unknown };
      const errorClass =
        status === 401 || status === 403
          ? 'misconfigured'
          : classifyError(error);
      this.logger[levelFor(errorClass)](
        'Connector schedule sweep aborted; nothing changed',
        { error_class: errorClass, error },
      );
      summary.aborted = true;
      return finish();
    }

    const desiredNames = new Set<string>();
    const failedConnectorIds = new Set<string>();
    for (const item of desired) {
      summary.checked++;
      const ctx = {
        connector_id: item.connectorId,
        connector_type: item.type,
        org_id: item.orgId,
      };
      try {
        const name = this.scheduler.jobNameFor(item.type, item.connectorId);
        desiredNames.add(name);

        const intervalMinutes = Number(
          item.sync.scheduledConfig?.intervalMinutes,
        );
        if (!Number.isFinite(intervalMinutes) || intervalMinutes < 1) {
          this.logger.warn(
            'Sweep skipped connector with an invalid interval',
            ctx,
          );
          continue;
        }
        const every = Math.floor(intervalMinutes) * 60_000;
        // `every` only: BullMQ ignores tz for interval jobs, and comparing it
        // would reschedule on every sweep whenever the stored tz is normalised.
        const current = live.filter((r) => r.name === name);
        // Someone paused it: it has no schedule until they resume it.
        if (current.length === 0 && paused.has(item.connectorId)) continue;
        const matching = current.filter((r) => Number(r.every) === every);
        const stale = current.filter((r) => Number(r.every) !== every);

        // Drop extras only when a matching schedule is already present.
        // Otherwise upsertRepeatingSchedule adds the replacement first, so a
        // failed add does not leave the connector with no schedule.
        if (matching.length > 0) {
          for (const r of stale) {
            await this.scheduler.removeRepeatableByKey(r.key);
          }
          if (stale.length > 0) {
            summary.driftFixed++;
            this.logger.warn(
              'Sweep removed stale duplicate connector schedule',
              {
                ...ctx,
                removed: stale.map((r) => ({ key: r.key, every: r.every })),
              },
            );
          }
          continue;
        }

        const outcome = await reconcileConnectorSchedule(
          this.scheduler,
          this.logger,
          {
            connector: item.type,
            connectorId: item.connectorId,
            orgId: item.orgId,
            userId:
              (typeof item.ownerUserId === 'string' && item.ownerUserId) ||
              'system',
            isActive: true,
            sync: item.sync,
          },
        );
        if (outcome !== 'scheduled') {
          continue;
        }
        if (stale.length > 0) {
          summary.driftFixed++;
          this.logger.warn(
            'Sweep rescheduled connector with a stale interval',
            ctx,
          );
        } else {
          summary.repaired++;
          this.logger.warn('Sweep recreated missing connector schedule', ctx);
        }
      } catch (error) {
        summary.errors++;
        failedConnectorIds.add(item.connectorId);
        this.logger.error('Sweep failed for connector', {
          ...ctx,
          error,
        });
      }
    }

    // A failed config read omits that connector, and an empty list with live
    // schedules is more likely a read failure than every connector being
    // disabled: in both cases the listing cannot tell an orphan apart.
    const listingTrusted =
      !listingPartial && !(desired.length === 0 && snapshot.length > 0);
    if (!listingTrusted) {
      this.logger.warn(
        'Sweep connector list was partial or empty; only schedules of deleted connectors are removed',
        { schedules: snapshot.length, partial: listingPartial },
      );
    }

    const unexplained = snapshot.filter(
      (r) =>
        !desiredNames.has(r.name) &&
        // A listed connector that failed before its job name was built is not in
        // desiredNames; its live schedule would otherwise look like an orphan.
        ![...failedConnectorIds].some((id) => r.name.endsWith(`-${id}`)),
    );
    const states = await this.connectorStates(
      unexplained.map((r) => connectorIdOfJobName(r.name)),
      summary,
    );

    for (const r of unexplained) {
      const connectorId = connectorIdOfJobName(r.name);
      const state = connectorId ? states.get(connectorId) : undefined;
      // Cron schedules (no `every`) of a connector that still exists are never
      // removed as orphans. A listed connector's cron job is still replaced,
      // since its config says interval.
      const isInterval = r.every != null && r.every !== '';
      let reason: 'deleted' | 'orphan' | null = null;
      if (state?.missing === true || state?.deleting === true) {
        reason = 'deleted';
      } else if (state?.unreadable !== true && isInterval && listingTrusted) {
        reason = 'orphan';
      }
      if (reason === null) continue;
      try {
        await this.scheduler.removeRepeatableByKey(r.key);
        if (reason === 'deleted') {
          summary.deletedRemoved++;
          this.logger.warn('Sweep removed schedule of a deleted connector', {
            name: r.name,
            key: r.key,
          });
        } else {
          summary.orphansRemoved++;
          this.logger.warn('Sweep removed orphaned connector schedule', {
            name: r.name,
            key: r.key,
          });
        }
      } catch (error) {
        summary.errors++;
        this.logger.error('Sweep failed to remove orphaned schedule', {
          name: r.name,
          error,
        });
      }
    }

    return finish();
  }

  /**
   * Each connector's state as the connector service answers it by id. An id
   * whose batch failed is left out, so its schedule is kept.
   */
  private async connectorStates(
    ids: (string | null)[],
    summary: SweepSummary,
  ): Promise<Map<string, scheduledConnectorsClient.ScheduledConnectorRecord>> {
    const unique = [...new Set(ids.filter((id): id is string => id !== null))];
    const states = new Map<
      string,
      scheduledConnectorsClient.ScheduledConnectorRecord
    >();
    for (
      let i = 0;
      i < unique.length;
      i += scheduledConnectorsClient.SCHEDULED_CONNECTORS_PAGE_SIZE
    ) {
      const batch = unique.slice(
        i,
        i + scheduledConnectorsClient.SCHEDULED_CONNECTORS_PAGE_SIZE,
      );
      try {
        const { items } =
          await scheduledConnectorsClient.fetchScheduledConnectorsPage(
            this.appConfig,
            1,
            batch,
          );
        for (const item of items) states.set(item.connectorId, item);
      } catch (error) {
        summary.errors++;
        this.logger.error(
          'Sweep could not read connectors by id; their schedules are kept',
          { connectors: batch.length, error },
        );
      }
    }
    return states;
  }

  async close(): Promise<void> {
    this.closing.abort();
    await this.worker?.close();
    await this.queue?.close();
    this.worker = null;
    this.queue = null;
  }
}
