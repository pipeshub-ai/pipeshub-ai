import 'reflect-metadata';
import { expect } from 'chai';
import { Queue, Worker } from 'bullmq';
import IORedis from 'ioredis';
import { CRAWLING_WORKER_DRAIN_DELAY_SECONDS } from '../../../../src/modules/crawling_manager/services/crawling_queue';

const REDIS_URL = process.env.REDIS_URL ?? 'redis://127.0.0.1:6379';
const IDLE_WINDOW_MS = 20_000;
const MAX_IDLE_COMMANDS_PER_SECOND = 0.8; // a drainDelay of 5 s costs about 1.7

async function commandCount(client: IORedis): Promise<number> {
  const stats = await client.info('commandstats');
  let total = 0;
  for (const m of stats.matchAll(/cmdstat_(?!info:)\w+:calls=(\d+)/g)) total += Number(m[1]);
  return total;
}

describe('BullMQ crawling worker, idle Redis polling (redis itest)', function () {
  this.timeout(60_000);
  const name = `idle-polling-${process.pid}`;
  let observer: IORedis;
  let queue: Queue;
  let worker: Worker;
  const conns: IORedis[] = [];
  const connect = () => {
    const c = new IORedis(REDIS_URL, { maxRetriesPerRequest: null });
    conns.push(c);
    return c;
  };

  before(async () => {
    observer = connect();
    await observer.ping(); // fails, not skips, when Redis is missing
    queue = new Queue(name, { connection: connect() });
    worker = new Worker(name, async () => undefined, {
      connection: connect(),
      concurrency: 5,
      maxStalledCount: 3,
      stalledInterval: 30_000,
      drainDelay: CRAWLING_WORKER_DRAIN_DELAY_SECONDS,
    });
    await worker.waitUntilReady();
  });

  after(async () => {
    await worker.close();
    await queue.obliterate({ force: true }).catch(() => undefined);
    await queue.close();
    await Promise.all(conns.map((c) => c.quit().catch(() => undefined)));
  });

  it('issues at most 0.8 Redis commands a second while idle', async () => {
    await new Promise((r) => setTimeout(r, 2_000));
    const before = await commandCount(observer);
    await new Promise((r) => setTimeout(r, IDLE_WINDOW_MS));
    const after = await commandCount(observer);
    const perSecond = (after - before) / (IDLE_WINDOW_MS / 1000);
    expect(perSecond).to.be.at.most(MAX_IDLE_COMMANDS_PER_SECOND);
  });

  it('still runs a delayed job at its due time', async () => {
    const due = Date.now() + 3_000;
    const ran = new Promise<number>((resolve) => worker.once('completed', () => resolve(Date.now())));
    await queue.add('later', {}, { delay: 3_000 });
    const at = await ran;
    expect(at - due).to.be.within(-50, 1_500);
  });

  it('still runs an immediate job at once', async () => {
    const start = Date.now();
    const ran = new Promise<number>((resolve) => worker.once('completed', () => resolve(Date.now())));
    await queue.add('now', {});
    expect((await ran) - start).to.be.below(1_000);
  });
});
