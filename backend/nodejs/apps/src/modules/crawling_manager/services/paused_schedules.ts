import type { IRedisConnectionProvider } from '../../../libs/services/redis/connectionProvider.interface';
import type {
  ICrawlingSchedule,
  ScheduleJobOptions,
} from '../schema/interface';

export interface PausedJobInfo {
  connector: string;
  connectorId: string;
  scheduleConfig: ICrawlingSchedule;
  orgId: string;
  userId: string;
  options: ScheduleJobOptions;
  pausedAt: Date;
}

/**
 * The paused schedules by job id, kept next to the queue and not in memory: a pause outlives a restart, and every Node
 * process, the one that repairs missing schedules included, knows of it.
 */
export interface PausedSchedules {
  get(jobId: string): Promise<PausedJobInfo | undefined>;
  entries(): Promise<Iterable<[string, PausedJobInfo]>>;
  set(jobId: string, info: PausedJobInfo): Promise<void>;
  /** Whether it was paused. */
  delete(jobId: string): Promise<boolean>;
}

export const readPaused = (raw: string): PausedJobInfo => {
  const info = JSON.parse(raw) as PausedJobInfo;
  return { ...info, pausedAt: new Date(info.pausedAt) };
};

/** One hash, so it lives in one Redis Cluster slot. */
export const redisPausedSchedules = (
  client: () => ReturnType<IRedisConnectionProvider['getClient']>,
  key: string,
): PausedSchedules => ({
  async get(jobId) {
    const raw = await client().hget(key, jobId);
    return raw === null ? undefined : readPaused(raw);
  },
  async entries() {
    const all = Object.entries(await client().hgetall(key));
    return all.map(([jobId, raw]) => [jobId, readPaused(raw)]);
  },
  async set(jobId, info) {
    await client().hset(key, jobId, JSON.stringify(info));
  },
  async delete(jobId) {
    return (await client().hdel(key, jobId)) > 0;
  },
});
