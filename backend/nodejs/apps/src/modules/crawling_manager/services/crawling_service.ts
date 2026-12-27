import {
  Queue,
  QueueOptions,
  Job,
  JobsOptions,
  RepeatOptions,
  RepeatableJob,
  JobType,
  getNextMillis,
} from 'bullmq';
import { Logger } from '../../../libs/services/logger.service';
import { getRootId } from '../../../libs/context/request-context';
import { withCause } from '../../../libs/errors/base.error';
import { oncePerOutage } from '../../../libs/utils/outage-level';
import {
  BadRequestError,
  ConflictError,
  InternalServerError,
  NotFoundError,
} from '../../../libs/errors/http.errors';
import { CrawlingScheduleType } from '../schema/enums';
import { inject, injectable } from 'inversify';
import { RedisConfig } from '../../../libs/types/redis.types';
import { IRedisConnectionProvider } from '../../../libs/services/redis/connectionProvider.interface';
import { crawlingQueuePrefix, crawlingRedisProvider } from './crawling_queue';
import {
  pgPausedSchedules,
  pgReconcilePending,
  usesPgScheduler,
} from './crawling_pg';
import {
  redisPausedSchedules,
  type PausedJobInfo,
  type PausedSchedules,
} from './paused_schedules';
import { PgJobQueue } from '../../../libs/services/pg-job-queue.service';
import {
  CrawlingJobData,
  ScheduleJobOptions,
  JobStatus,
  ICrawlingSchedule,
  IOnceCrawlingSchedule,
} from '../schema/interface';

const UNSCHEDULABLE_MESSAGE =
  "This schedule can't be used: it never produces a run time. Check the cron expression and the timezone name, then try again.";

const RUN_NOT_CANCELLED_MESSAGE =
  'A sync already queued for this connector could not be cancelled, so it may still run. Try again in a moment; if this keeps happening, ask your admin to check the job queue.';

const ONCE_ID_TAKEN_MESSAGE =
  "The previous one-time sync for this connector could not be cleared, so a new one can't be scheduled yet. If it is still running, wait for it to finish; otherwise try again in a moment.";

const SCHEDULE_NOT_REMOVED_MESSAGE =
  "This connector's sync schedule could not be removed, so it may keep running. Try again in a moment; if this keeps happening, ask your admin to check the job queue.";

const ORG_SCHEDULES_NOT_REMOVED_MESSAGE =
  'Some sync schedules in this organization could not be removed, so they may keep running. Try again in a moment; if this keeps happening, ask your admin to check the job queue.';

const PENDING_STATES: JobType[] = ['waiting', 'delayed', 'prioritized'];

// A one-time schedule as it may arrive: either field can be absent.
interface OnceScheduleInput {
  scheduledTime?: unknown;
  scheduleConfig?: { scheduledTime?: unknown };
}

const CLEAR_IF_UNCHANGED =
  "if redis.call('HGET', KEYS[1], ARGV[1]) == ARGV[2] then return redis.call('HDEL', KEYS[1], ARGV[1]) end return 0";

/**
 * A connector type as the job id spells it. The type arrives in the URL, so one schedule can be
 * asked for as `Jira` and as `jira`: both must name the same job.
 */
const connectorTypeKey = (connector: string): string =>
  connector.toLowerCase().replace(/\s+/g, '-');

/** Whether two spellings of a connector type name the same one. */
const sameConnectorType = (a: string, b: string): boolean =>
  connectorTypeKey(a) === connectorTypeKey(b);

/** Job data as the status endpoints return it: the scheduling request's id is for logs only. */
function publicJobData(data: CrawlingJobData): CrawlingJobData {
  const { requestId: _requestId, ...rest } = data;
  return rest;
}

/** Whether a queued or paused job is the organization's and, when `connectorIds` is given, one of theirs. */
const isJobOf = (
  job: { orgId: string; connectorId: string },
  orgId: string,
  connectorIds?: string[],
): boolean =>
  job.orgId === orgId &&
  (!connectorIds || connectorIds.includes(job.connectorId));

@injectable()
export class CrawlingSchedulerService {
  private queue: Queue;
  private readonly logger: Logger;
  private repeatableJobMap: Map<string, string> = new Map(); // customJobId -> repeatableJobKey
  private readonly pausedJobs: PausedSchedules; // jobId -> PausedJobInfo
  // undefined when the scheduler runs on PostgreSQL (no Redis at all)
  private readonly provider: IRedisConnectionProvider | undefined;
  // One hash, so it lives in one Redis Cluster slot: connector id -> {orgId, at}.
  private readonly reconcilePendingKey: string = '';

  constructor(@inject('RedisConfig') redisConfig: RedisConfig) {
    this.logger = Logger.getInstance({ service: 'CrawlingSchedulerService' });

    const defaultJobOptions = {
      removeOnComplete: 10, // Keep only last 10 completed jobs per connector type
      removeOnFail: 10, // Keep only last 10 failed jobs per connector type
      attempts: 3,
      backoff: {
        type: 'exponential' as const,
        delay: 5000,
      },
    };
    if (usesPgScheduler()) {
      this.provider = undefined;
      this.pausedJobs = pgPausedSchedules;
      this.queue = new PgJobQueue(
        'crawling-scheduler',
        defaultJobOptions,
      ) as unknown as Queue;
      this.logger.info(
        'CrawlingSchedulerService initialized (PostgreSQL scheduler)',
      );
      return;
    }
    const provider = crawlingRedisProvider(redisConfig);
    this.provider = provider;
    this.reconcilePendingKey = `${crawlingQueuePrefix(provider)}:schedule-reconcile-pending`;
    this.pausedJobs = redisPausedSchedules(
      () => provider.getClient(),
      `${crawlingQueuePrefix(provider)}:schedule-paused`,
    );

    const queueOptions: QueueOptions = {
      // A dedicated blocking-capable client (never the provider's shared
      // `getClient()`): BullMQ issues its own long-lived blocking commands
      // on this connection.
      connection: provider.createClient({ blocking: true }),
      prefix: crawlingQueuePrefix(provider),
      defaultJobOptions,
    };

    this.queue = new Queue('crawling-scheduler', queueOptions);
    // Without a listener BullMQ prints every failed reconnect to the console.
    this.queue.on(
      'error',
      oncePerOutage((level, error) => {
        this.logger[level]('Crawling queue error', { error });
      }),
    );
    this.logger.info('CrawlingSchedulerService initialized');
  }

  /**
   * Records that a connector's saved settings may not have reached its schedule (the read after
   * the save failed). Kept in Redis, not in memory, so a restart before the hourly repair keeps it.
   */
  async markReconcilePending(
    connectorId: string,
    orgId: string,
  ): Promise<void> {
    if (this.provider === undefined)
      return pgReconcilePending.mark(connectorId, orgId);
    await this.provider
      .getClient()
      .hset(
        this.reconcilePendingKey,
        connectorId,
        JSON.stringify({ orgId, at: Date.now() }),
      );
  }

  /** Clears the mark, unless a save after `since` set it again: that save's change is still owed. */
  async clearReconcilePending(
    connectorId: string,
    since: number,
  ): Promise<void> {
    if (this.provider === undefined)
      return pgReconcilePending.clear(connectorId, since);
    const client = this.provider.getClient();
    const raw = await client.hget(this.reconcilePendingKey, connectorId);
    if (raw === null || (JSON.parse(raw) as { at: number }).at > since) return;
    // Deleted only if still the mark just read: a save may set a newer one in between.
    await client.eval(
      CLEAR_IF_UNCHANGED,
      1,
      this.reconcilePendingKey,
      connectorId,
      raw,
    );
  }

  async listReconcilesPending(): Promise<
    { connectorId: string; orgId: string; at: number }[]
  > {
    if (this.provider === undefined) return pgReconcilePending.list();
    const all = await this.provider
      .getClient()
      .hgetall(this.reconcilePendingKey);
    return Object.entries(all).map(([connectorId, raw]) => ({
      connectorId,
      ...(JSON.parse(raw) as { orgId: string; at: number }),
    }));
  }

  /**
   * Creates a consistent job ID based on connector type and org ID
   */
  private buildJobId(
    connector: string,
    connectorId: string,
    orgId: string,
  ): string {
    return `crawl-${connectorTypeKey(connector)}-${connectorId}-${orgId}`;
  }

  // Repeatable jobs may be cron-pattern based or `every`-interval based;
  // match on both fields, plus tz, so callers handle either flavor.
  // Note: BullMQ types `every` as `string | null` on RepeatableJob results
  // but accepts/uses `number` in RepeatOptions input; we coerce to number.
  private repeatOptsMatch(
    a:
      | {
          pattern?: string | null;
          every?: number | string | null;
          tz?: string | null;
        }
      | null
      | undefined,
    b:
      | {
          pattern?: string | null;
          every?: number | string | null;
          tz?: string | null;
        }
      | null
      | undefined,
  ): boolean {
    if (!a || !b) return false;
    if ((a.tz || undefined) !== (b.tz || undefined)) return false;
    if (a.pattern && b.pattern) return a.pattern === b.pattern;
    if (a.every && b.every) return Number(a.every) === Number(b.every);
    return false;
  }

  private buildRemoveRepeatableOpts(repeatableJob: any): RepeatOptions {
    const opts: RepeatOptions = {};
    if (repeatableJob.pattern) opts.pattern = repeatableJob.pattern;
    if (repeatableJob.every) opts.every = Number(repeatableJob.every);
    if (repeatableJob.tz) opts.tz = repeatableJob.tz;
    if (repeatableJob.endDate !== null && repeatableJob.endDate !== undefined) {
      opts.endDate = repeatableJob.endDate;
    }
    return opts;
  }

  /**
   * Transforms schedule configuration to BullMQ repeat options
   */
  private transformScheduleConfig(
    scheduleConfig: any,
  ): RepeatOptions | undefined {
    const { scheduleType, timezone = 'UTC' } = scheduleConfig;

    switch (scheduleType) {
      case CrawlingScheduleType.HOURLY:
        return {
          pattern: `${scheduleConfig.minute} */${scheduleConfig.interval || 1} * * *`,
          tz: timezone,
        };

      case CrawlingScheduleType.DAILY:
        return {
          pattern: `${scheduleConfig.minute} ${scheduleConfig.hour} * * *`,
          tz: timezone,
        };

      case CrawlingScheduleType.WEEKLY:
        const daysOfWeek = scheduleConfig.daysOfWeek.join(',');
        return {
          pattern: `${scheduleConfig.minute} ${scheduleConfig.hour} * * ${daysOfWeek}`,
          tz: timezone,
        };

      case CrawlingScheduleType.MONTHLY:
        return {
          pattern: `${scheduleConfig.minute} ${scheduleConfig.hour} ${scheduleConfig.dayOfMonth} * *`,
          tz: timezone,
        };

      case CrawlingScheduleType.CUSTOM:
        return {
          pattern: scheduleConfig.cronExpression,
          tz: timezone,
        };

      case CrawlingScheduleType.INTERVAL: {
        // intervalMinutes lives inside the nested scheduleConfig sub-object
        // (IIntervalCrawlingSchedule.scheduleConfig.intervalMinutes), not at
        // the top level of the ICrawlingSchedule envelope.
        const inner = scheduleConfig.scheduleConfig;
        const intervalMinutes = Number(inner?.intervalMinutes);
        if (!Number.isFinite(intervalMinutes) || intervalMinutes < 1) {
          throw new BadRequestError(
            'intervalMinutes must be a positive integer',
          );
        }
        return {
          every: Math.floor(intervalMinutes) * 60 * 1000,
          // Prefer the timezone from the inner config; fall back to the
          // top-level destructure (which defaults to 'UTC').
          tz: (inner?.timezone as string | undefined) ?? timezone,
        };
      }

      case CrawlingScheduleType.ONCE:
        return undefined; // One-time jobs don't use repeat

      default:
        throw new BadRequestError('Invalid schedule type');
    }
  }

  /**
   * Schedule a crawling job for a specific connector type
   */
  async scheduleJob(
    connector: string,
    connectorId: string,
    scheduleConfig: ICrawlingSchedule,
    orgId: string,
    userId: string,
    options: ScheduleJobOptions = {},
  ): Promise<Job<CrawlingJobData> | null> {
    const jobId = this.buildJobId(connector, connectorId, orgId);

    this.logger.debug('Scheduling crawling job', {
      job_id: jobId,
      connector_type: connector,
      connector_id: connectorId,
      org_id: orgId,
      scheduleType: scheduleConfig.scheduleType,
      isEnabled: scheduleConfig.isEnabled,
    });

    // A disabled schedule clears the existing one and creates nothing.
    if (!scheduleConfig.isEnabled) {
      await this.removeJob(connector, connectorId, orgId);
      return null;
    }

    const jobData: CrawlingJobData = {
      connector,
      connectorId,
      scheduleConfig,
      orgId,
      userId,
      timestamp: new Date(),
      metadata: options.metadata,
      requestId: getRootId(),
    };

    const jobOptions: JobsOptions = {
      priority: options.priority || 5,
      attempts: options.maxRetries || 3,
      removeOnComplete: 10, // Keep only last 10 completed jobs
      removeOnFail: 10, // Keep only last 10 failed jobs
    };

    // Handle different schedule types
    if (scheduleConfig.scheduleType === CrawlingScheduleType.ONCE) {
      const scheduledTime = this.onceScheduledTime(scheduleConfig);
      const delay = scheduledTime.getTime() - Date.now();

      if (Number.isNaN(delay)) {
        throw new BadRequestError(
          'Scheduled time is missing or is not a valid date',
        );
      }
      if (delay <= 0) {
        throw new BadRequestError('Scheduled time must be in the future');
      }

      jobOptions.delay = delay;
      jobOptions.jobId = jobId; // Use custom job ID for one-time jobs

      this.logger.debug('Scheduling one-time job', {
        job_id: jobId,
        scheduledTime: scheduledTime.toISOString(),
        delay,
      });
    } else {
      // For repeating jobs
      const repeatOptions = this.transformScheduleConfig(scheduleConfig);
      if (repeatOptions) {
        this.assertSchedulable(repeatOptions);
        jobOptions.repeat = repeatOptions;

        this.logger.debug('Scheduling repeating job', {
          job_id: jobId,
          pattern: repeatOptions.pattern,
          timezone: repeatOptions.tz,
        });
      }
    }

    // Only now that the new schedule is known to be usable is the old one
    // replaced; a rejected request leaves the existing schedule running.
    await this.removeJobInternal(connector, connectorId, orgId, {
      freeOnceJobId: scheduleConfig.scheduleType === CrawlingScheduleType.ONCE,
    });
    await this.pausedJobs.delete(jobId);

    const jobName = this.buildJobName(connector, connectorId);
    const job = await this.queue.add(jobName, jobData, jobOptions);

    // For repeatable jobs, store the mapping to the repeatable job key
    if (scheduleConfig.scheduleType !== CrawlingScheduleType.ONCE) {
      // Wait a moment for the repeatable job to be registered
      await new Promise((resolve) => setTimeout(resolve, 100));

      const repeatableJobs = await this.queue.getRepeatableJobs();
      const repeatOptions = this.transformScheduleConfig(scheduleConfig);
      const matchingRepeatableJob = repeatableJobs.find((rJob) =>
        this.repeatOptsMatch(rJob, repeatOptions),
      );

      if (matchingRepeatableJob) {
        this.repeatableJobMap.set(jobId, matchingRepeatableJob.key);
        this.logger.debug('Repeatable job mapping stored', {
          customJobId: jobId,
          repeatableJobKey: matchingRepeatableJob.key,
          pattern: matchingRepeatableJob.pattern,
        });
      }
    }

    this.logger.info('Crawling job scheduled successfully', {
      job_id: jobId,
      actualJobId: job.id,
      connector_type: connector,
      connector_id: connectorId,
      org_id: orgId,
      scheduleType: scheduleConfig.scheduleType,
    });

    return job;
  }

  /**
   * Remove a specific job (internal method with proper repeatable job handling)
   */
  private async removeJobInternal(
    connector: string,
    connectorId: string,
    orgId: string,
    { freeOnceJobId = false }: { freeOnceJobId?: boolean } = {},
  ): Promise<void> {
    const jobId = this.buildJobId(connector, connectorId, orgId);

    // Callers report success once this returns, so a queue that could not
    // be read must not look like a schedule that was removed.
    // First, remove any repeatable jobs for this connector/org
    const repeatableJobs = await this.queue.getRepeatableJobs();

    // Get all jobs to find which repeatable job belongs to our connector/org
    const allJobs = (await this.queue.getJobs([
      ...PENDING_STATES,
      'active',
    ])) as Job<CrawlingJobData>[];
    const matchingJobs = allJobs.filter(
      (job) =>
        sameConnectorType(job.data.connector, connector) &&
        job.data.connectorId === connectorId &&
        job.data.orgId === orgId,
    );

    // Remove repeatable jobs that match our connector/org
    for (const repeatableJob of repeatableJobs) {
      // Check if any of our matching jobs uses this repeatable schedule
      const jobUsesThisSchedule = matchingJobs.some((job) =>
        this.repeatOptsMatch(job.opts?.repeat as any, repeatableJob as any),
      );

      if (jobUsesThisSchedule) {
        try {
          await this.queue.removeRepeatable(
            this.buildJobName(connector, connectorId),
            this.buildRemoveRepeatableOpts(repeatableJob),
          );

          this.logger.debug('Removed repeatable job', {
            job_id: jobId,
            pattern: repeatableJob.pattern,
            key: repeatableJob.key,
          });
        } catch (error) {
          // Stop before its queued run goes too, so the schedule is left
          // whole and a retry still finds it. Logged once, with this cause, by whoever handles it.
          throw withCause(
            new InternalServerError(SCHEDULE_NOT_REMOVED_MESSAGE),
            error,
          );
        }
      }
    }

    const belongsToConnector = (job: Job<CrawlingJobData>): boolean =>
      sameConnectorType(job.data.connector, connector) &&
      job.data.connectorId === connectorId &&
      job.data.orgId === orgId;

    // Runs still waiting to fire go, whatever their number: a one-time run
    // has no repeatable entry, so nothing else removes it. A due run with a
    // priority sits in `prioritized`, not `waiting`.
    const pendingRuns = (
      (await this.queue.getJobs(PENDING_STATES)) as Job<CrawlingJobData>[]
    ).filter(belongsToConnector);

    const history = (
      (await this.queue.getJobs([
        'completed',
        'failed',
      ] as JobType[])) as Job<CrawlingJobData>[]
    )
      .filter(belongsToConnector)
      .sort((a, b) => b.timestamp - a.timestamp);

    // BullMQ ignores an add under a job id that is still taken, and a
    // one-time run keeps its fixed id after it finishes or while it runs.
    const pendingIds = new Set(pendingRuns.map((job) => job.id));
    const onceIdHolders = freeOnceJobId
      ? [...allJobs, ...history].filter(
          (job) => job.id === jobId && !pendingIds.has(job.id),
        )
      : [];
    const holderIds = new Set(onceIdHolders.map((job) => job.id));

    // Finished runs are history; keep the last 10.
    const oldHistory = history
      .filter((job) => !holderIds.has(job.id))
      .slice(10);

    const stillQueued: Job<CrawlingJobData>[] = [];
    for (const job of pendingRuns) {
      if (!(await this.removeJobInstance(job))) {
        if (await this.stillQueuedAfterFailedRemove(job)) {
          stillQueued.push(job);
        }
      }
    }
    const stillHoldingId: Job<CrawlingJobData>[] = [];
    let holderStillRunning = false;
    for (const job of onceIdHolders) {
      if (!(await this.removeJobInstance(job))) {
        const state = await this.readState(job);
        if (state !== 'unknown') {
          stillHoldingId.push(job);
          holderStillRunning ||= state === 'active';
        }
      }
    }
    for (const job of oldHistory) {
      await this.removeJobInstance(job);
    }

    if (stillQueued.length > 0) {
      throw new InternalServerError(RUN_NOT_CANCELLED_MESSAGE, {
        jobIds: stillQueued.map((job) => job.id),
      });
    }
    if (stillHoldingId.length > 0) {
      // A run still going is the connector's state (409); one we failed to clear is our queue failing (500).
      const Refusal = holderStillRunning ? ConflictError : InternalServerError;
      throw new Refusal(ONCE_ID_TAKEN_MESSAGE, {
        jobIds: stillHoldingId.map((job) => job.id),
      });
    }

    // Clean up the mapping
    this.repeatableJobMap.delete(jobId);
  }

  // Null when the state could not be read, which is not the same as BullMQ's
  // `unknown` for a job that no longer exists.
  private async readState(job: Job<CrawlingJobData>): Promise<string | null> {
    try {
      return await job.getState();
    } catch {
      return null;
    }
  }

  // A run a worker took in the meantime is no longer queued; a state that
  // cannot be read is treated as still queued.
  private async stillQueuedAfterFailedRemove(
    job: Job<CrawlingJobData>,
  ): Promise<boolean> {
    const state = await this.readState(job);
    return state === null || (PENDING_STATES as string[]).includes(state);
  }

  private async removeJobInstance(job: Job<CrawlingJobData>): Promise<boolean> {
    try {
      await job.remove();
      this.logger.debug('Removed old job instance', { job_id: job.id });
      return true;
    } catch (error) {
      this.logger.warn('Failed to remove job instance', {
        job_id: job.id,
        error,
      });
      return false;
    }
  }

  /**
   * Make this connector's repeating schedule match `scheduleConfig`. An
   * identical schedule is left alone; otherwise the new one is added before
   * the old ones are removed, so a failed add never leaves the connector with
   * no schedule at all.
   */
  async upsertRepeatingSchedule(
    connector: string,
    connectorId: string,
    scheduleConfig: ICrawlingSchedule,
    orgId: string,
    userId: string,
  ): Promise<'scheduled' | 'unchanged'> {
    const repeatOptions = this.transformScheduleConfig(scheduleConfig);
    if (!scheduleConfig.isEnabled || !repeatOptions) {
      throw new BadRequestError(
        'Only an enabled repeating schedule can be upserted',
      );
    }
    this.assertSchedulable(repeatOptions);

    const jobId = this.buildJobId(connector, connectorId, orgId);
    const jobName = this.buildJobName(connector, connectorId);
    const existing = (await this.listRepeatableSchedules()).filter(
      (r) => r.name === jobName,
    );
    const matching = existing.filter((r) =>
      this.repeatOptsMatch(r, repeatOptions),
    );
    const stale = existing.filter((r) => !matching.includes(r));

    if (matching.length === 0) {
      const jobData: CrawlingJobData = {
        connector,
        connectorId,
        scheduleConfig,
        orgId,
        userId,
        timestamp: new Date(),
        requestId: getRootId(),
      };
      await this.queue.add(jobName, jobData, {
        priority: 5,
        attempts: 3,
        removeOnComplete: 10,
        removeOnFail: 10,
        repeat: repeatOptions,
      });
    }
    for (const r of stale) {
      await this.removeRepeatableByKey(r.key);
    }
    await this.pausedJobs.delete(jobId);

    return matching.length === 0 ? 'scheduled' : 'unchanged';
  }

  /**
   * Remove every repeating schedule and queued run for this connector.
   * Repeatables are found by name, so one without a queued run is still
   * removed. Returns whether anything was scheduled.
   */
  async removeConnectorSchedules(
    connector: string,
    connectorId: string,
    orgId: string,
  ): Promise<boolean> {
    const jobName = this.buildJobName(connector, connectorId);
    const repeatables = (await this.listRepeatableSchedules()).filter(
      (r) => r.name === jobName,
    );
    for (const r of repeatables) {
      await this.removeRepeatableByKey(r.key);
    }
    await this.removeJobInternal(connector, connectorId, orgId);
    const wasPaused = await this.pausedJobs.delete(
      this.buildJobId(connector, connectorId, orgId),
    );
    return repeatables.length > 0 || wasPaused;
  }

  /**
   * Remove a job (public method)
   */
  async removeJob(
    connector: string,
    connectorId: string,
    orgId: string,
  ): Promise<void> {
    const jobId = this.buildJobId(connector, connectorId, orgId);

    this.logger.debug('Removing crawling job', {
      job_id: jobId,
      connector_type: connector,
      connector_id: connectorId,
      org_id: orgId,
    });

    await this.removeJobInternal(connector, connectorId, orgId);

    // Also remove from paused jobs if it exists
    await this.pausedJobs.delete(jobId);

    this.logger.info('Successfully removed crawling job', {
      job_id: jobId,
      connector_type: connector,
      connector_id: connectorId,
      org_id: orgId,
    });
  }

  /**
   * Remove every schedule a connector has: its repeatables by job name, then
   * the runs of each type read from the queued runs. A deleted connector's
   * type can't always be looked up: the connector service shows a personal
   * connector's config only to its creator, so an admin deleting a member's
   * connector never learns it.
   */
  async removeJobsForConnector(
    connectorId: string,
    orgId: string,
  ): Promise<void> {
    // Read before the repeatables go: removing one also drops its queued run.
    const connectorTypes = new Set<string>();
    const queued = (await this.queue.getJobs([
      ...PENDING_STATES,
      'active',
    ])) as Job<CrawlingJobData>[];
    for (const job of queued) {
      if (job.data.connectorId === connectorId && job.data.orgId === orgId) {
        connectorTypes.add(job.data.connector);
      }
    }
    for (const [, paused] of await this.pausedJobs.entries()) {
      if (paused.connectorId === connectorId && paused.orgId === orgId) {
        connectorTypes.add(paused.connector);
      }
    }

    const notRemoved: string[] = [];
    // Job names end in the connector id (a UUID), so a schedule with no queued run is found too.
    const suffix = `-${connectorId}`;
    for (const r of await this.listRepeatableSchedules()) {
      if (!r.name.endsWith(suffix)) continue;
      try {
        await this.removeRepeatableByKey(r.key);
      } catch (error) {
        notRemoved.push(r.name);
        this.logger.warn('Could not remove a schedule of a deleted connector', {
          job_name: r.name,
          connector_id: connectorId,
          org_id: orgId,
          error,
        });
      }
    }

    // One type's failure must not leave the others' schedules running.
    for (const connector of connectorTypes) {
      try {
        await this.removeJob(connector, connectorId, orgId);
      } catch (error) {
        notRemoved.push(connector);
        this.logger.warn('Could not remove a schedule of a deleted connector', {
          connector_type: connector,
          connector_id: connectorId,
          org_id: orgId,
          error,
        });
      }
    }
    if (notRemoved.length > 0) {
      throw new InternalServerError(SCHEDULE_NOT_REMOVED_MESSAGE, {
        connectorId,
        notRemoved,
      });
    }
  }

  /**
   * Get job status for a specific connector type
   */
  async getJobStatus(
    connector: string,
    connectorId: string,
    orgId: string,
  ): Promise<JobStatus | null> {
    const jobId = this.buildJobId(connector, connectorId, orgId);

    this.logger.debug('Getting job status', {
      job_id: jobId,
      connector_type: connector,
      connector_id: connectorId,
      org_id: orgId,
    });

    // First check if the job is paused
    const pausedJob = await this.pausedJobs.get(jobId);
    if (pausedJob) {
      this.logger.debug('Job is paused', {
        job_id: jobId,
        connector_type: connector,
        connector_id: connectorId,
        org_id: orgId,
      });
      return {
        id: jobId,
        name: this.buildJobName(connector, connectorId),
        data: {
          connector,
          connectorId,
          scheduleConfig: pausedJob.scheduleConfig,
          orgId,
          userId: pausedJob.userId,
          timestamp: pausedJob.pausedAt,
          metadata: pausedJob.options.metadata,
        },
        progress: 0,
        delay: undefined,
        timestamp: pausedJob.pausedAt.getTime(),
        attemptsMade: 0,
        finishedOn: undefined,
        processedOn: undefined,
        failedReason: undefined,
        state: 'paused',
      };
    }

    // Get all *active-schedule* jobs for this connector/org combination.
    // We intentionally exclude 'completed' because BullMQ keeps the last
    // completed record in Redis even after the repeatable schedule has been
    // removed (it is cleaned up by removeOnComplete TTL, not by removeJob).
    // Including 'completed' would make getJobStatus return a stale history
    // record and falsely report the job as still scheduled after it has been
    // deleted.
    const allJobs = (await this.queue.getJobs([
      ...PENDING_STATES,
      'active',
      'failed',
    ])) as Job<CrawlingJobData>[];

    const matchingJobs = allJobs.filter(
      (job) =>
        sameConnectorType(job.data.connector, connector) &&
        job.data.connectorId === connectorId &&
        job.data.orgId === orgId,
    );

    const mostRecentJob = matchingJobs.sort(
      (a, b) => (b.timestamp || 0) - (a.timestamp || 0),
    )[0];

    if (!mostRecentJob) {
      this.logger.debug('No jobs found', {
        job_id: jobId,
        connector_type: connector,
        connector_id: connectorId,
        org_id: orgId,
      });
      return null;
    }

    const jobState = await mostRecentJob.getState();

    const jobStatus: JobStatus = {
      id: mostRecentJob.id,
      name: mostRecentJob.name,
      data: publicJobData(mostRecentJob.data),
      progress: mostRecentJob.progress,
      delay: mostRecentJob.delay,
      timestamp: mostRecentJob.timestamp,
      attemptsMade: mostRecentJob.attemptsMade,
      finishedOn: mostRecentJob.finishedOn,
      processedOn: mostRecentJob.processedOn,
      failedReason: mostRecentJob.failedReason,
      state: jobState,
    };

    this.logger.debug('Job status retrieved', {
      job_id: jobId,
      actualJobId: mostRecentJob.id,
      state: jobState,
      progress: mostRecentJob.progress,
    });

    return jobStatus;
  }

  /**
   * Get all jobs for an organization (limited to last 10 per connector type),
   * or only those of `connectorIds` when it is given
   */
  async getAllJobs(
    orgId: string,
    connectorIds?: string[],
  ): Promise<JobStatus[]> {
    this.logger.debug('Getting all jobs for organization', { org_id: orgId });

    // Exclude 'completed' for the same reason as getJobStatus: after a
    // repeatable schedule is removed, BullMQ keeps the last completed record
    // in Redis until removeOnComplete TTL expires. Including 'completed' would
    // make deleted jobs still appear in this listing.
    const jobs = await this.queue.getJobs([
      ...PENDING_STATES,
      'active',
      'failed',
    ]);

    // Filter before the newest 10 are taken, so other connectors' jobs do not push these out
    const orgJobs = (jobs as Job<CrawlingJobData>[]).filter((job) =>
      isJobOf(job.data, orgId, connectorIds),
    );

    // Group jobs by connector type
    const jobsByConnector = new Map<string, Job<CrawlingJobData>[]>();

    for (const job of orgJobs) {
      const connector = job.data.connector;
      if (!jobsByConnector.has(connector)) {
        jobsByConnector.set(connector, []);
      }
      jobsByConnector.get(connector)!.push(job);
    }

    const jobStatuses: JobStatus[] = [];

    // For each connector type, keep only the last 10 jobs
    for (const [_connector, connectorJobs] of jobsByConnector) {
      const sortedJobs = connectorJobs.sort(
        (a, b) => (b.timestamp || 0) - (a.timestamp || 0),
      );
      const last10Jobs = sortedJobs.slice(0, 10);

      for (const job of last10Jobs) {
        const jobState = await job.getState();

        jobStatuses.push({
          id: job.id,
          name: job.name,
          data: publicJobData(job.data),
          progress: job.progress,
          delay: job.delay,
          timestamp: job.timestamp,
          attemptsMade: job.attemptsMade,
          finishedOn: job.finishedOn,
          processedOn: job.processedOn,
          failedReason: job.failedReason,
          state: jobState,
        });
      }
    }

    // Add paused jobs for this organization
    for (const [jobId, pausedJob] of await this.pausedJobs.entries()) {
      if (isJobOf(pausedJob, orgId, connectorIds)) {
        jobStatuses.push({
          id: jobId,
          name: this.buildJobName(pausedJob.connector, pausedJob.connectorId),
          data: {
            connector: pausedJob.connector,
            connectorId: pausedJob.connectorId,
            scheduleConfig: pausedJob.scheduleConfig,
            orgId: pausedJob.orgId,
            userId: pausedJob.userId,
            timestamp: pausedJob.pausedAt,
            metadata: pausedJob.options.metadata,
          },
          progress: 0,
          delay: undefined,
          timestamp: pausedJob.pausedAt.getTime(),
          attemptsMade: 0,
          finishedOn: undefined,
          processedOn: undefined,
          failedReason: undefined,
          state: 'paused',
        });
      }
    }

    this.logger.debug('Retrieved all jobs for organization', {
      org_id: orgId,
      jobCount: jobStatuses.length,
    });

    return jobStatuses;
  }

  /**
   * Get repeatable jobs, optionally filtered by organization
   */
  async getRepeatableJobs(orgId?: string): Promise<RepeatableJob[]> {
    this.logger.debug('Getting repeatable jobs', { org_id: orgId });

    const repeatableJobs = await this.queue.getRepeatableJobs();

    if (orgId) {
      // We need to check the actual job data to filter by orgId
      const filteredJobs: RepeatableJob[] = [];

      for (const repeatableJob of repeatableJobs) {
        // Get a sample job to check the data
        const jobs = await this.queue.getJobs([
          'waiting',
          'active',
          'delayed',
        ] as JobType[]);
        const sampleJob = jobs.find(
          (job) =>
            job.data.orgId === orgId &&
            this.repeatOptsMatch(job.opts?.repeat as any, repeatableJob as any),
        );

        if (sampleJob) {
          filteredJobs.push(repeatableJob);
        }
      }

      return filteredJobs;
    }

    return repeatableJobs;
  }

  /**
   * Pause a job by storing its configuration and removing the active job
   */
  async pauseJob(
    connector: string,
    connectorId: string,
    orgId: string,
  ): Promise<void> {
    const jobId = this.buildJobId(connector, connectorId, orgId);

    this.logger.debug('Pausing job', {
      job_id: jobId,
      connector_type: connector,
      org_id: orgId,
    });

    // First, get the current job to store its configuration
    const currentJobStatus = await this.getJobStatus(
      connector,
      connectorId,
      orgId,
    );

    if (!currentJobStatus) {
      throw new NotFoundError('No active job found to pause');
    }

    if (currentJobStatus.state === 'paused') {
      throw new ConflictError('Job is already paused');
    }

    // Store the job configuration for later resume
    const pausedJobInfo: PausedJobInfo = {
      connector,
      connectorId,
      scheduleConfig: currentJobStatus.data.scheduleConfig,
      orgId,
      userId: currentJobStatus.data.userId,
      options: {
        metadata: currentJobStatus.data.metadata,
      },
      pausedAt: new Date(),
    };

    // Marked paused only once its runs are gone, so a failed removal
    // leaves a schedule that still runs and says so.
    await this.removeJobInternal(connector, connectorId, orgId);
    await this.pausedJobs.set(jobId, pausedJobInfo);

    this.logger.info('Job paused successfully', {
      job_id: jobId,
      connector_type: connector,
      connector_id: connectorId,
      org_id: orgId,
      pausedAt: pausedJobInfo.pausedAt,
    });
  }

  /**
   * Resume a paused job using its stored configuration
   */
  async resumeJob(
    connector: string,
    connectorId: string,
    orgId: string,
  ): Promise<void> {
    const jobId = this.buildJobId(connector, connectorId, orgId);

    this.logger.debug('Resuming job', {
      job_id: jobId,
      connector_type: connector,
      org_id: orgId,
    });

    // Get the paused job configuration
    const pausedJobInfo = await this.pausedJobs.get(jobId);

    if (!pausedJobInfo) {
      throw new ConflictError('No paused job found to resume');
    }

    // Create a new job with the stored configuration
    await this.scheduleJob(
      connector,
      connectorId,
      pausedJobInfo.scheduleConfig,
      orgId,
      pausedJobInfo.userId,
      pausedJobInfo.options,
    );

    this.logger.info('Job resumed successfully', {
      job_id: jobId,
      connector_type: connector,
      connector_id: connectorId,
      org_id: orgId,
      resumedAt: new Date(),
    });
  }

  /**
   * Get queue statistics for an organization, or only for `connectorIds` when it is given
   */
  async getQueueStats(orgId: string, connectorIds?: string[]): Promise<any> {
    this.logger.debug('Getting queue statistics', { org_id: orgId });

    const ofOrg = (jobs: Job[]): Job<CrawlingJobData>[] =>
      (jobs as Job<CrawlingJobData>[]).filter((job) =>
        isJobOf(job.data, orgId, connectorIds),
      );
    const waiting = ofOrg(await this.queue.getWaiting());
    const active = ofOrg(await this.queue.getActive());
    const completed = ofOrg(await this.queue.getCompleted());
    const failed = ofOrg(await this.queue.getFailed());
    const delayed = ofOrg(await this.queue.getDelayed());
    // A schedule carries no job data: it is the org's when one of the org's
    // queued runs has its name and repeat options. The name matters because
    // orgs often pick the same cron pattern.
    const orgRuns = ofOrg(
      await this.queue.getJobs([...PENDING_STATES, 'active']),
    );
    const orgRunsByName = new Map<string, Job<CrawlingJobData>[]>();
    for (const job of orgRuns) {
      const runs = orgRunsByName.get(job.name);
      if (runs) runs.push(job);
      else orgRunsByName.set(job.name, [job]);
    }
    const repeatableJobs = (await this.queue.getRepeatableJobs()).filter(
      (repeatableJob) =>
        (orgRunsByName.get(repeatableJob.name) ?? []).some((job) =>
          this.repeatOptsMatch(job.opts.repeat, repeatableJob),
        ),
    );
    const paused = [...(await this.pausedJobs.entries())].filter(
      ([, pausedJob]) => isJobOf(pausedJob, orgId, connectorIds),
    ).length;

    const stats = {
      waiting: waiting.length,
      active: active.length,
      completed: completed.length,
      failed: failed.length,
      delayed: delayed.length,
      paused,
      repeatable: repeatableJobs.length,
      total:
        waiting.length +
        active.length +
        completed.length +
        failed.length +
        delayed.length +
        paused,
    };

    this.logger.debug('Queue statistics retrieved', stats);
    return stats;
  }

  /**
   * Remove all jobs for an organization
   */
  async removeAllJobs(orgId: string): Promise<void> {
    this.logger.debug('Removing all jobs for organization', { org_id: orgId });

    // Remove all repeatable jobs for this org
    const repeatableJobs = await this.queue.getRepeatableJobs();
    const processedJobNames = new Set<string>();
    // A schedule that could not be removed keeps its queued run, so it is
    // left whole and a retry still finds it.
    const keptJobNames = new Set<string>();
    let notRemoved = 0;

    for (const repeatableJob of repeatableJobs) {
      // Check if this repeatable job belongs to the org
      const jobs = (await this.queue.getJobs([
        ...PENDING_STATES,
        'active',
      ])) as Job<CrawlingJobData>[];
      const matchingJob = jobs.find(
        (job) =>
          job.data.orgId === orgId &&
          this.repeatOptsMatch(job.opts.repeat as any, repeatableJob as any),
      );

      if (matchingJob) {
        // Get the job name for this connector type
        const jobName = this.buildJobName(
          matchingJob.data.connector,
          matchingJob.data.connectorId,
        );
        try {
          // Skip if we already processed this job name
          if (processedJobNames.has(jobName)) continue;
          processedJobNames.add(jobName);

          await this.queue.removeRepeatable(
            jobName,
            this.buildRemoveRepeatableOpts(repeatableJob),
          );
          this.logger.debug('Removed repeatable job', {
            job_id: repeatableJob.id,
            jobName,
            org_id: orgId,
          });
        } catch (error) {
          notRemoved += 1;
          keptJobNames.add(jobName);
          this.logger.warn('Failed to remove repeatable job', {
            job_id: repeatableJob.id,
            jobName,
            org_id: orgId,
            error,
          });
        }
      }
    }

    const ofOrg = (jobs: Job<CrawlingJobData>[]): Job<CrawlingJobData>[] =>
      jobs.filter((job) => job.data.orgId === orgId);
    const pendingRuns = ofOrg(
      (await this.queue.getJobs(PENDING_STATES)) as Job<CrawlingJobData>[],
    ).filter((job) => !keptJobNames.has(job.name));
    // A running job is locked by its worker and finished ones are history,
    // so failing to remove those does not fail the request.
    const otherRuns = ofOrg(
      (await this.queue.getJobs([
        'active',
        'completed',
        'failed',
      ])) as Job<CrawlingJobData>[],
    );

    for (const job of pendingRuns) {
      if (
        !(await this.removeJobInstance(job)) &&
        (await this.stillQueuedAfterFailedRemove(job))
      ) {
        notRemoved += 1;
      }
    }
    for (const job of otherRuns) {
      await this.removeJobInstance(job);
    }

    // Remove all paused jobs for this org
    const pausedJobsToRemove: string[] = [];
    for (const [jobId, pausedJob] of await this.pausedJobs.entries()) {
      if (pausedJob.orgId === orgId) {
        pausedJobsToRemove.push(jobId);
      }
    }

    for (const jobId of pausedJobsToRemove) await this.pausedJobs.delete(jobId);

    // Clean up mappings for this org
    const keysToDelete: string[] = [];
    for (const [customJobId] of this.repeatableJobMap) {
      if (customJobId.includes(orgId)) {
        keysToDelete.push(customJobId);
      }
    }
    keysToDelete.forEach((key) => this.repeatableJobMap.delete(key));

    this.logger.debug('Cleaned up job mappings', {
      org_id: orgId,
      mappingsRemoved: keysToDelete.length,
      pausedJobsRemoved: pausedJobsToRemove.length,
    });

    if (notRemoved > 0) {
      throw new InternalServerError(ORG_SCHEDULES_NOT_REMOVED_MESSAGE, {
        notRemoved,
      });
    }

    this.logger.info('All jobs removed successfully', { org_id: orgId });
  }

  /**
   * Close the scheduler service
   */
  async close(): Promise<void> {
    this.logger.info('Closing CrawlingSchedulerService');

    await this.queue.close();
    this.repeatableJobMap.clear();
    this.logger.info('CrawlingSchedulerService closed successfully');
  }

  /** Name every repeatable job for this connector is registered under. */
  jobNameFor(connector: string, connectorId: string): string {
    return this.buildJobName(connector, connectorId);
  }

  /** Every repeatable schedule on the crawling queue, across all orgs. */
  async listRepeatableSchedules(): Promise<RepeatableJob[]> {
    return this.getRepeatableJobs();
  }

  /** Remove one repeatable schedule and its next queued run. */
  async removeRepeatableByKey(key: string): Promise<boolean> {
    // Schedules are added with `repeat`, which job-scheduler methods cannot see or remove.
    // eslint-disable-next-line @typescript-eslint/no-deprecated
    return this.queue.removeRepeatableByKey(key);
  }

  /**
   * Get current repeatable job mappings (useful for debugging)
   */
  getRepeatableJobMappings(): Map<string, string> {
    return new Map(this.repeatableJobMap);
  }

  /** Every paused schedule, across all orgs, by job id. */
  async getPausedJobs(): Promise<Map<string, PausedJobInfo>> {
    return new Map(await this.pausedJobs.entries());
  }

  /**
   * Get detailed job information for debugging
   */
  async getJobDebugInfo(
    connector: string,
    connectorId: string,
    orgId: string,
  ): Promise<any> {
    const customJobId = this.buildJobId(connector, connectorId, orgId);
    const repeatableJobKey = this.repeatableJobMap.get(customJobId);
    const pausedJobInfo = await this.pausedJobs.get(customJobId);

    const repeatableJobs = await this.queue.getRepeatableJobs();
    const relevantRepeatableJobs = repeatableJobs.filter(
      (job) => job.key === repeatableJobKey,
    );

    const allJobs = (await this.queue.getJobs([
      'waiting',
      'active',
      'delayed',
      'completed',
      'failed',
    ] as JobType[])) as Job<CrawlingJobData>[];
    const matchingJobs = allJobs.filter(
      (job) =>
        sameConnectorType(job.data.connector, connector) &&
        job.data.connectorId === connectorId &&
        job.data.orgId === orgId,
    );

    return {
      customJobId,
      repeatableJobKey,
      hasMapping: this.repeatableJobMap.has(customJobId),
      isPaused: pausedJobInfo !== undefined,
      pausedJobInfo,
      relevantRepeatableJobs,
      matchingJobInstances: matchingJobs.length,
      connector,
      connectorId,
      orgId,
    };
  }

  // BullMQ parses the cron pattern and timezone only inside queue.add; asking
  // it for the next run first turns a bad one into a 400.
  private assertSchedulable(repeat: RepeatOptions): void {
    let next: number | undefined;
    try {
      next = getNextMillis(Date.now(), repeat);
    } catch {
      next = undefined;
    }
    if (next === undefined) {
      throw new BadRequestError(UNSCHEDULABLE_MESSAGE);
    }
  }

  // The API validator and OpenAPI spec put scheduledTime at the top level; the
  // typed shape nests it under scheduleConfig. Accept either.
  private onceScheduledTime(schedule: IOnceCrawlingSchedule): Date {
    const { scheduledTime, scheduleConfig } =
      schedule as unknown as OnceScheduleInput;
    const value = scheduledTime ?? scheduleConfig?.scheduledTime;
    return new Date(
      value instanceof Date || typeof value === 'string' ? value : NaN,
    );
  }

  private buildJobName(connector: string, connectorId: string): string {
    return `crawl-${connectorTypeKey(connector)}-${connectorId}`;
  }
}
