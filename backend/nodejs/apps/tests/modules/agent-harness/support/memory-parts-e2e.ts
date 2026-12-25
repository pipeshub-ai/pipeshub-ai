/**
 * MEM-V2 V1.1 PR 3 end to end on a real Redis Streams broker (QA-P3-3; QA's probe `qa-p3-e2e.itest.ts`): the
 * production outbox lanes (`startOutboxDispatchers`), the real Redis producer, `PartChangeConsumer` with the production
 * consumer count in group `memory-part-registry`, a second unrelated group on the same stream, and injected outages
 * (each fails once and is retried). Shared by the correctness itest (`memory-parts-e2e.redis.itest.ts`, test:itest)
 * and the latency budget (`memory-parts-lag.perf.itest.ts`, perf-memory-parts.yml).
 *
 *   MONGO_IT_URI (replica set), REDIS_IT_URL (db 15 of it is flushed); PostgreSQL by hand: PARTS_E2E_STORE=pg
 *   DOC_STORE=postgres PG_TEST_*. PARTS_E2E_RATE (100) PARTS_E2E_SECONDS (20) PARTS_E2E_CONVS (50) PARTS_E2E_BACKLOG
 *   (1000) PARTS_E2E_FAIL (20)
 */
import 'reflect-metadata';
import { randomUUID } from 'crypto';
import mongoose from 'mongoose';
import { Redis } from 'ioredis';
import { expect } from 'chai';
import { startOutboxDispatchers } from '../../../../src/libs/services/outbox/outbox.dispatcher';
import { OutboxEvent } from '../../../../src/libs/repositories/outbox/schema/outbox.schema';
import { getOutboxRepository } from '../../../../src/libs/repositories/outbox';
import { createMessageProducerForBrokerType } from '../../../../src/libs/services/message-broker.factory';
import { BaseRedisStreamsConsumerConnection } from '../../../../src/libs/services/redis-streams.service';
import { Logger } from '../../../../src/libs/services/logger.service';
import {
  IMessageProducer,
  MessageBrokerType,
} from '../../../../src/libs/types/messaging.types';
import { MongoService } from '../../../../src/libs/services/mongo.service';
import { MongoConversationRepository } from '../../../../src/libs/repositories/conversation/mongo';
import { PgConversationRepository } from '../../../../src/libs/repositories/conversation/pg';
import type { ConversationRepository } from '../../../../src/libs/repositories/conversation';
import { createPartRegistry } from '../../../../src/libs/repositories/agent-harness/memory-parts';
import { PartIngestion } from '../../../../src/modules/agent-harness/application/memory-parts/part-ingestion';
import {
  PartChangeConsumer,
  PART_CONSUMER_TUNING,
  PART_REGISTRY_GROUP,
  partConsumerCount,
} from '../../../../src/modules/agent-harness/application/memory-parts/part-change-consumer';
import { ServiceUnavailableError } from '../../../../src/libs/errors/http.errors';
import {
  makeOrgContext,
  runWithOrgContext,
} from '../../../../src/libs/context/orgContext';
import {
  CONVERSATION_ORG_ARGS,
  OrgLedger,
  PG_BINS,
  PgStack,
  newId,
  scoped,
  startPgStack,
} from '../../../stores/pg-store-harness';

class E2eRedisConsumer extends BaseRedisStreamsConsumerConnection {}
const STORE = process.env.PARTS_E2E_STORE ?? 'mongo';
const env = (name: string, fallback: number): number =>
  Number(process.env[`PARTS_E2E_${name}`] ?? fallback);
const RATE = env('RATE', 100),
  SECONDS = env('SECONDS', 20);
const CONVS = env('CONVS', 50),
  BACKLOG = env('BACKLOG', 1000),
  FAIL = env('FAIL', 20);
const DB = 15;
const pct = (xs: number[], p: number) =>
  xs[Math.min(xs.length - 1, Math.floor((p / 100) * xs.length))] ?? NaN;
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

/** How long one drain of the outbox may take before the run fails, naming what kept it from finishing. */
const DRAIN_DEADLINE_MS = 600_000;
const silent = { debug() {}, info() {}, warn() {}, error() {} } as never;

export interface PartsE2eOptions {
  /** How long every written message has to be registered before the case fails. */
  registerDeadlineMs: number;
  /** The perf tier's latency budget (p95, ms) for write → registered, outbox → broker and the run dispatch; absent: none. */
  latencyBudgetMs?: number;
}

export function describePartsE2e(
  title: string,
  options: PartsE2eOptions,
): void {
  describe(`${title} (${STORE})`, function () {
    this.timeout(60 * 60_000);
    let mongo: MongoService | undefined;
    let stack: PgStack | undefined;
    let producer: IMessageProducer;
    let redis: Redis;
    const url = new URL(process.env.REDIS_IT_URL ?? 'redis://127.0.0.1:6379');
    const logger = Logger.getInstance({ service: 'parts-e2e' });

    before(async () => {
      if (STORE === 'mongo') {
        mongo = new MongoService({
          uri: process.env.MONGO_IT_URI!,
          db: `pipeshub_parts_e2e_${randomUUID().slice(0, 8)}`,
        });
        await mongo.initialize();
        for (const model of Object.values(mongoose.models))
          await model.createCollection().catch(() => undefined);
        for (const model of Object.values(mongoose.models))
          await model.syncIndexes().catch(() => undefined);
      } else
        stack = await startPgStack(PG_BINS[0]!, 'parts_e2e', {
          jobs: true,
          pool: 8,
          clientPool: 24,
        });
      redis = new Redis({
        host: url.hostname,
        port: Number(url.port || 6379),
        db: DB,
      });
      await redis.flushdb();
      producer = createMessageProducerForBrokerType(
        MessageBrokerType.REDIS,
        undefined,
        {
          type: MessageBrokerType.REDIS,
          host: url.hostname,
          port: Number(url.port || 6379),
          db: DB,
        },
        logger,
      );
    });
    // What a test started, stopped here too when it fails part-way: before the producer and stores below go.
    const started: Array<() => Promise<unknown>> = [];
    const stopStarted = async (): Promise<void> => {
      for (const stop of started.splice(0)) await stop();
    };
    after(async () => {
      await stopStarted().catch(() => undefined);
      await producer?.disconnect();
      redis?.disconnect();
      if (mongo?.isConnected()) {
        await mongo.getConnection().dropDatabase();
        await mongo.destroy();
      }
      await stack?.stop();
    });

    it('lag, registration, bulk head-of-line, isolation, redelivery', async () => {
      const repo: ConversationRepository = scoped(
        STORE === 'mongo'
          ? new MongoConversationRepository()
          : new PgConversationRepository(),
        new OrgLedger(),
        CONVERSATION_ORG_ARGS,
      );
      const stored = createPartRegistry(null);
      // When each message's holder write committed (after the write, not the `registeredAt` the store set before it).
      const committedAt = new Map<string, number>();
      const registry = new Proxy(stored, {
        get: (target, name, receiver) => {
          if (name !== 'putHolders') {
            const value: unknown = Reflect.get(target, name, receiver);
            return typeof value === 'function' ? value.bind(target) : value;
          }
          return async (...args: Parameters<typeof stored.putHolders>) => {
            await target.putHolders(...args);
            const now = Date.now();
            for (const { holder } of args[1])
              if (!committedAt.has(holder.messageId))
                committedAt.set(holder.messageId, now);
          };
        },
      });
      const ingestion = new PartIngestion(repo, registry);
      // failure injection: the first FAIL distinct changes throw once
      const failed = new Set<string>();
      let injected = 0;
      const real = ingestion.syncMany.bind(ingestion);
      (ingestion as { syncMany: typeof real }).syncMany = async (
        orgId,
        targets,
      ) => {
        const key = targets
          .map((t) => `${t.sessionId}:${(t.messageIds ?? []).join(',')}`)
          .join(';');
        if (injected < FAIL && !failed.has(key)) {
          failed.add(key);
          injected += 1;
          throw new ServiceUnavailableError('injected outage');
        }
        return real(orgId, targets);
      };
      const redisCfg = (clientId: string, groupId: string) =>
        ({
          type: MessageBrokerType.REDIS,
          host: url.hostname,
          port: Number(url.port || 6379),
          db: DB,
          clientId,
          groupId,
          ...PART_CONSUMER_TUNING.redis,
          claimMinIdleMs: 3000,
        }) as never;
      const consumer = new PartChangeConsumer(
        ingestion,
        (i) =>
          new E2eRedisConsumer(
            redisCfg(`e2e-${String(i)}`, PART_REGISTRY_GROUP),
            logger,
          ),
        silent,
        partConsumerCount(),
      );
      started.push(() => consumer.stop());
      // an unrelated group on the same stream
      let otherSeen = 0;
      const other = new E2eRedisConsumer(
        redisCfg('e2e-other', 'e2e-other-group'),
        logger,
      );
      // Not gated on isConnected(): that is false while the connection is down, and disconnect also stops the loop.
      started.push(() => other.disconnect());
      const oid = (): string =>
        STORE === 'mongo'
          ? new mongoose.Types.ObjectId().toHexString()
          : newId();
      const org = oid(),
        user = oid();
      const as = <T>(fn: () => Promise<T>) =>
        runWithOrgContext(
          makeOrgContext({
            orgId: org,
            userId: user,
            kind: 'user',
            source: 'jwt',
          }),
          fn,
        );
      const msg = (content: string, type = 'bot_response') =>
        ({
          messageType: type,
          content,
          createdAt: new Date(),
          updatedAt: new Date(),
        }) as never;

      const sessions: string[] = [];
      for (let i = 0; i < CONVS; i += 1)
        sessions.push(
          (
            await repo.openSession(
              {
                orgId: org,
                userId: user,
                initiator: user,
                title: 't',
                lastActivityAt: Date.now(),
                status: 'Complete',
                sessionType: 'chat',
                harnessVersion: 'durable-v1',
              } as never,
              msg('q', 'user_query'),
            )
          )._id,
        );

      const [all, lane] = startOutboxDispatchers(producer, logger);
      started.push(() => Promise.all([all.stop(), lane.stop()]));
      await consumer.start();
      await other.connect();
      await other.subscribe(['conversation-changes' as never], true);
      await other.consume(async () => {
        otherSeen += 1;
      });

      // steady load
      const startMark = new Date();
      const writtenAt = new Map<string, number>();
      const total = RATE * SECONDS;
      const inflight: Promise<void>[] = [];
      let failedWrites = 0;
      // Why each failed write failed (class, code, labels): a failure is a product write that did not land.
      const writeFailures = new Map<string, number>();
      const t0 = Date.now();
      // As the product writes: one writer per conversation, each append after the one before it (a run appends its turn
      // in order), many conversations at once. Fired without waiting, a stalled runner stacks dozens of transactions on
      // one conversation's sequence counter, and the driver surfaces those still conflicting after its retry window.
      const tails = new Map<string, Promise<void>>();
      for (let i = 0; i < total; i += 1) {
        const wait = t0 + (i * 1000) / RATE - Date.now();
        if (wait > 0) await sleep(wait);
        const sessionId = sessions[i % CONVS]!;
        const write = (tails.get(sessionId) ?? Promise.resolve()).then(() =>
          repo
            .appendMessages(sessionId, org, [
              msg(`answer ${String(i)} ${randomUUID()}`),
            ])
            .then(
              (rows) => {
                for (const r of rows) writtenAt.set(r._id, Date.now());
              },
              (error: unknown) => {
                failedWrites += 1;
                const e = error as {
                  name?: string;
                  code?: unknown;
                  errorLabels?: unknown;
                  cause?: { name?: string; code?: unknown };
                };
                const why = [
                  e.name,
                  e.code,
                  e.cause?.name,
                  e.cause?.code,
                  JSON.stringify(e.errorLabels ?? null),
                ]
                  .map(String)
                  .join('/');
                writeFailures.set(why, (writeFailures.get(why) ?? 0) + 1);
              },
            ),
        );
        tails.set(sessionId, write);
        inflight.push(write);
      }
      await Promise.all(inflight);
      const unpublished = async (): Promise<string> =>
        JSON.stringify(
          STORE === 'mongo'
            ? await OutboxEvent.aggregate([
                { $match: { status: { $ne: 'published' } } },
                {
                  $group: {
                    _id: { topic: '$topic', status: '$status' },
                    n: { $sum: 1 },
                    first: { $first: '$_id' },
                  },
                },
              ])
            : await stack!.admin(
                async (c) =>
                  (
                    await c.query(
                      "SELECT topic, status, count(*) AS n, min(id) AS first FROM platform.outbox WHERE status <> 'published' GROUP BY topic, status",
                    )
                  ).rows,
              ),
        );
      // Bounded: a row the dispatcher leaves `failed` stays unpublished, and the run fails naming it, not at the suite timeout.
      const until = async (
        what: string,
        done: () => Promise<boolean>,
        everyMs: number,
      ): Promise<void> => {
        const end = Date.now() + DRAIN_DEADLINE_MS;
        while (!(await done())) {
          if (Date.now() > end)
            throw new Error(
              `${what}: not done after ${String(DRAIN_DEADLINE_MS)} ms; unpublished outbox rows: ${await unpublished()}`,
            );
          await sleep(everyMs);
        }
      };
      const pending = async (): Promise<number> =>
        STORE === 'mongo'
          ? OutboxEvent.countDocuments({
              topic: 'conversation-changes',
              status: { $ne: 'published' },
            })
          : stack!.admin(async (c) =>
              Number(
                (
                  await c.query(
                    "SELECT count(*) AS n FROM platform.outbox WHERE topic = 'conversation-changes' AND status <> 'published'",
                  )
                ).rows[0].n,
              ),
            );
      await until(
        "the writes' change rows",
        async () => (await pending()) === 0,
        100,
      );
      const lags: number[] =
        STORE === 'mongo'
          ? (
              await OutboxEvent.find(
                {
                  topic: 'conversation-changes',
                  createdAt: { $gte: startMark },
                },
                { createdAt: 1, publishedAt: 1 },
              ).lean()
            ).map(
              (r) =>
                new Date(r.publishedAt as Date).getTime() -
                new Date(r.createdAt as Date).getTime(),
            )
          : await stack!.admin(async (c) =>
              (
                await c.query<{ lag: string }>(
                  "SELECT EXTRACT(EPOCH FROM (published_at - created_at)) * 1000 AS lag FROM platform.outbox WHERE topic = 'conversation-changes' AND created_at >= $1",
                  [startMark],
                )
              ).rows.map((r) => Number(r.lag)),
            );
      lags.sort((a, b) => a - b);
      // registration: wait until every written message is held (bounded: injected failures wait for XAUTOCLAIM)
      const expectHolders = CONVS * 1 + writtenAt.size; // each session: its question, plus every answer
      const regStart = Date.now();
      let counts = await as(() => registry.counts(org));
      while (
        counts.holders < expectHolders &&
        Date.now() - regStart < options.registerDeadlineMs
      ) {
        await sleep(500);
        counts = await as(() => registry.counts(org));
      }
      const regLags: number[] = [];
      for (const sid of sessions) {
        const holders = await as(() => registry.holdersOfSession(org, sid));
        const rows = await as(() =>
          registry.byContentKeys(
            org,
            holders.map((h) => h.contentKey),
          ),
        );
        const held = new Set(rows.map((r) => r.contentKey));
        for (const h of holders) {
          const w = writtenAt.get(h.messageId);
          const r = committedAt.get(h.messageId);
          if (w !== undefined && r !== undefined && held.has(h.contentKey))
            regLags.push(r - w);
        }
      }
      regLags.sort((a, b) => a - b);

      // bulk: BACKLOG registered durable conversations of another owner deleted at once; a run dispatch right behind
      const owner = oid();
      const bulk: string[] = [];
      for (let i = 0; i < BACKLOG; i += 100)
        bulk.push(
          ...(
            await Promise.all(
              Array.from({ length: Math.min(100, BACKLOG - i) }, () =>
                repo.openSession(
                  {
                    orgId: org,
                    userId: owner,
                    initiator: owner,
                    title: 'b',
                    lastActivityAt: Date.now(),
                    status: 'Complete',
                    sessionType: 'chat',
                    harnessVersion: 'durable-v1',
                  } as never,
                  msg('bulk q', 'user_query'),
                ),
              ),
            )
          ).map((s) => s._id),
        );
      await until(
        "the bulk conversations' change rows",
        async () => (await pending()) === 0,
        200,
      );
      // every bulk conversation's question registered before the delete (the registry may lag the outbox)
      const w0 = Date.now();
      let heldBefore = (await as(() => registry.counts(org))).holders;
      while (
        heldBefore < counts.holders + BACKLOG &&
        Date.now() - w0 < 600_000
      ) {
        await sleep(500);
        heldBefore = (await as(() => registry.counts(org))).holders;
      }
      const bulkRegisterMs = Date.now() - w0;
      const b0 = Date.now();
      await repo.softDeleteByOwner(org, owner, Date.now());
      const bulkMs = Date.now() - b0;
      await as(() =>
        getOutboxRepository().append({
          topic: 'agent-run-events',
          key: 'qa-run',
          orderingKey: 'qa-run',
          value: JSON.stringify({ eventType: 'qa', payload: { orgId: org } }),
          status: 'pending',
          attempts: 0,
          nextAttemptAt: new Date(),
        } as never),
      );
      const d0 = Date.now();
      const runPending = async () =>
        STORE === 'mongo'
          ? (await OutboxEvent.countDocuments({
              orderingKey: 'qa-run',
              status: { $ne: 'published' },
            })) > 0
          : stack!.admin(
              async (c) =>
                Number(
                  (
                    await c.query(
                      "SELECT count(*) AS n FROM platform.outbox WHERE ordering_key = 'qa-run' AND status <> 'published'",
                    )
                  ).rows[0].n,
                ) > 0,
            );
      await until(
        'the run dispatch behind the bulk delete',
        async () => !(await runPending()),
        20,
      );
      const runMs = Date.now() - d0;
      await until(
        "the bulk delete's change rows",
        async () => (await pending()) === 0,
        100,
      );
      const rowsOutMs = Date.now() - d0;
      let held = (await as(() => registry.counts(org))).holders;
      const c0 = Date.now();
      while (held > heldBefore - BACKLOG && Date.now() - c0 < 300_000) {
        await sleep(500);
        held = (await as(() => registry.counts(org))).holders;
      }
      const bulkRegistryMs = Date.now() - c0 + rowsOutMs;

      const readGroups = async () =>
        (
          (await redis.xinfo('GROUPS', 'conversation-changes')) as unknown[][]
        ).map((row) => {
          const o: Record<string, unknown> = {};
          for (let i = 0; i < row.length; i += 2)
            o[String(row[i])] = row[i + 1];
          return {
            name: o['name'],
            pending: o['pending'],
            lag: o['lag'],
            consumers: o['consumers'],
          };
        });
      // Every group has acknowledged what it was given (XACK follows the handler) and has nothing left to read.
      let g = await readGroups();
      await until(
        `the stream's groups settled (${JSON.stringify(g)})`,
        async () => {
          g = await readGroups();
          return g.every((x) => Number(x.pending) === 0 && Number(x.lag) === 0);
        },
        200,
      );
      const xlen = await redis.xlen('conversation-changes');
      await stopStarted();
      const report = {
        store: STORE,
        rate: RATE,
        seconds: SECONDS,
        failedWrites,
        writeFailures: Object.fromEntries(writeFailures),
        injectedFailures: injected,
        outboxLagMs: {
          p50: pct(lags, 50),
          p95: pct(lags, 95),
          p99: pct(lags, 99),
          max: lags.at(-1),
          n: lags.length,
        },
        writeToRegisteredMs: {
          p50: pct(regLags, 50),
          p95: pct(regLags, 95),
          p99: pct(regLags, 99),
          max: regLags.at(-1),
          n: regLags.length,
        },
        holders: { expected: expectHolders, got: counts.holders },
        bulk: {
          conversations: BACKLOG,
          registerBeforeDeleteWaitMs: bulkRegisterMs,
          heldBefore,
          deleteMs: bulkMs,
          runDispatchPublishedAfterMs: runMs,
          changeRowsOutMs: rowsOutMs,
          registryCaughtUpMs: bulkRegistryMs,
          holdersLeft: held - (heldBefore - BACKLOG),
        },
        redis: { xlen, groups: g, otherGroupSeen: otherSeen },
      };
      console.log(`PARTS-E2E ${JSON.stringify(report)}`);
      expect(
        failedWrites,
        JSON.stringify(Object.fromEntries(writeFailures)),
      ).to.equal(0);
      expect(counts.holders, 'every written message registered').to.equal(
        expectHolders,
      );
      const budget = options.latencyBudgetMs;
      if (budget !== undefined) {
        expect(
          report.writeToRegisteredMs.p95,
          'write → registered p95',
        ).to.be.at.most(budget);
        expect(report.outboxLagMs.p95, 'outbox → broker p95').to.be.at.most(
          budget,
        );
        expect(runMs, 'a run dispatch behind the bulk delete').to.be.at.most(
          budget,
        );
      }
      expect(
        report.bulk.holdersLeft,
        'the bulk delete removed every holder',
      ).to.equal(0);
      for (const group of g)
        expect([group.name, group.lag, group.pending]).to.deep.equal([
          group.name,
          0,
          0,
        ]);
    });
  });
}
