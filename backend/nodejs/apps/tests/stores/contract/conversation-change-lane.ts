/**
 * The dispatch lane of conversation change rows (V1.1 PR 3), measured on a real store with the application's own
 * dispatchers (`startOutboxDispatchers`): change rows reach the broker within 2 s at p95 under 100 conversation writes a
 * second, and a 3,000-conversation bulk delete puts nothing in front of a run dispatch. The broker is an in-process
 * producer that takes 1 ms per publish: what is measured is the outbox and its dispatchers, not the broker.
 *
 * LANE_RATE (100), LANE_SECONDS (20), LANE_CONVERSATIONS (50), LANE_BACKLOG (3000) change the load.
 */
import { expect } from 'chai';
import { Logger } from '../../../src/libs/services/logger.service';
import { startOutboxDispatchers } from '../../../src/libs/services/outbox/outbox.dispatcher';
import type { OutboxDispatcher } from '../../../src/libs/services/outbox/outbox.dispatcher';
import type { IMessageProducer } from '../../../src/libs/types/messaging.types';
import type { ConversationRepository } from '../../../src/libs/repositories/conversation';
import type { NewOutboxEvent } from '../../../src/libs/repositories/outbox';

export interface ChangeLaneFixture {
  repo: ConversationRepository;
  newId(): string;
  /** Empties the outbox. */
  clear(): Promise<void>;
  /** Appends an event as the org's request would. */
  append(orgId: string, event: NewOutboxEvent): Promise<void>;
  /** publishedAt − createdAt of every row of `topic` created at or after `since`, in ms; Infinity for one not delivered. */
  lagsOf(topic: string, since: Date): Promise<number[]>;
  /** Rows of `topic` not delivered yet. */
  undelivered(topic: string): Promise<number>;
}

const num = (name: string, fallback: number): number => Number(process.env[name] ?? fallback);
const RATE = num('LANE_RATE', 100);
const SECONDS = num('LANE_SECONDS', 20);
const CONVERSATIONS = num('LANE_CONVERSATIONS', 50);
const BACKLOG = num('LANE_BACKLOG', 3000);
const CHANGES = 'conversation-changes';
const RUNS = 'agent-run-events';

const pct = (sorted: number[], p: number): number =>
  sorted[Math.min(sorted.length - 1, Math.floor((p / 100) * sorted.length))] ?? NaN;
const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

/** A broker that takes every message after 1 ms. */
const broker = (): IMessageProducer =>
  ({
    connect: async () => undefined,
    disconnect: async () => undefined,
    isConnected: () => true,
    publish: () => sleep(1),
    publishBatch: () => sleep(1),
    healthCheck: async () => true,
  }) as unknown as IMessageProducer;

export function describeConversationChangeLane(fx: ChangeLaneFixture): void {
  const logger = Logger.getInstance({ service: 'change-lane-itest' });
  let dispatchers: OutboxDispatcher[] = [];
  const start = () => {
    // a 2 s poll, as in production: a row not woken for waits for it
    dispatchers = startOutboxDispatchers(broker(), logger);
  };
  const until = async (done: () => Promise<boolean>, ms: number) => {
    const deadline = Date.now() + ms;
    while (!(await done()) && Date.now() < deadline) await sleep(50);
  };

  beforeEach(() => fx.clear());
  afterEach(async () => {
    await Promise.all(dispatchers.map((d) => d.stop()));
    dispatchers = [];
  });

  it(`change rows reach the broker within 2 s at p95 under ${String(RATE)} conversation writes a second`, async () => {
    const org = fx.newId();
    const user = fx.newId();
    const sessions: string[] = [];
    for (let i = 0; i < CONVERSATIONS; i += 1) {
      const s = await fx.repo.openSession(
        { orgId: org, userId: user, initiator: user, title: 't', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat' },
        { messageType: 'user_query', content: 'q', createdAt: new Date(), updatedAt: new Date() },
      );
      sessions.push(s._id);
    }
    await fx.clear();
    const since = new Date();
    start();
    const total = RATE * SECONDS;
    const writes: Promise<unknown>[] = [];
    const t0 = Date.now();
    for (let i = 0; i < total; i += 1) {
      const wait = t0 + (i * 1000) / RATE - Date.now();
      if (wait > 0) await sleep(wait);
      writes.push(
        fx.repo.appendMessages(sessions[i % sessions.length]!, org, [
          { messageType: 'bot_response', content: `answer ${String(i)}`, createdAt: new Date(), updatedAt: new Date() },
        ]),
      );
    }
    await Promise.all(writes);
    const achieved = total / ((Date.now() - t0) / 1000);
    await until(async () => (await fx.undelivered(CHANGES)) === 0, 60_000);
    const lags = (await fx.lagsOf(CHANGES, since)).sort((a, b) => a - b);
    const line = { rate: RATE, achieved: Math.round(achieved), rows: lags.length, p50: pct(lags, 50), p95: pct(lags, 95), max: lags.at(-1) };
    console.log(`CHANGE-LANE-LAG ${JSON.stringify(line)}`);
    expect(lags.length).to.equal(total);
    expect(achieved, 'the load was not offered at its rate').to.be.greaterThan(RATE * 0.9);
    expect(line.p95, 'p95 ms from write to broker').to.be.at.most(2000);
  });

  it(`a ${String(BACKLOG)}-conversation bulk delete puts nothing in front of a run dispatch`, async () => {
    const org = fx.newId();
    const user = fx.newId();
    for (let i = 0; i < BACKLOG; i += 100) {
      await Promise.all(
        Array.from({ length: Math.min(100, BACKLOG - i) }, () =>
          fx.repo.createSession({ orgId: org, userId: user, initiator: user, title: 't', lastActivityAt: Date.now(), status: 'Complete', sessionType: 'chat' }),
        ),
      );
    }
    await fx.clear();
    start();
    const since = new Date();
    await fx.repo.softDeleteByOwner(org, user, Date.now());
    await fx.append(org, {
      topic: RUNS,
      key: 'run-1',
      orderingKey: `run:${org}:run-1`,
      value: JSON.stringify({ eventType: 'runDispatch', payload: { orgId: org } }),
      status: 'pending',
      attempts: 0,
      nextAttemptAt: new Date(),
    });
    await until(async () => (await fx.undelivered(RUNS)) === 0, 120_000);
    const [runLag] = await fx.lagsOf(RUNS, since);
    const backlog = await fx.undelivered(CHANGES);
    await until(async () => (await fx.undelivered(CHANGES)) === 0, 120_000);
    const changeLags = (await fx.lagsOf(CHANGES, since)).sort((a, b) => a - b);
    const line = { backlog: changeLags.length, runDispatchMs: runLag, changeRowsLeftWhenRunWent: backlog, lastChangeRowMs: changeLags.at(-1) };
    console.log(`CHANGE-LANE-HOL ${JSON.stringify(line)}`);
    expect(changeLags.length).to.be.at.least(BACKLOG);
    expect(runLag, 'ms from the run dispatch row to the broker').to.be.below(1000);
  });
}
