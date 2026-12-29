import 'reflect-metadata';
import { EventEmitter } from 'events';
import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import {
  OutboxDispatcher,
  changeLaneConcurrency,
  kickOutbox,
  wakeOutbox,
} from '../../../../src/libs/services/outbox/outbox.dispatcher';
import {
  setOutboxRepository,
  type OutboxEventRow,
  type OutboxRepository,
} from '../../../../src/libs/repositories/outbox';
import { OutboxEvent } from '../../../../src/libs/repositories/outbox/schema/outbox.schema';
import { ConnectionLost, PermissionDenied, PoolTimeout } from '../../../../src/libs/db/errors';
import { outboxAppended } from '../../../../src/libs/repositories/outbox/wake';
import {
  getRootId,
  runWithRequestContext,
  withRequestIdHeader,
} from '../../../../src/libs/context/request-context';

function makeLogger() {
  return {
    info: sinon.stub(),
    debug: sinon.stub(),
    warn: sinon.stub(),
    error: sinon.stub(),
  };
}

function makeProducer(overrides: Record<string, unknown> = {}) {
  return {
    isConnected: sinon.stub().returns(true),
    connect: sinon.stub().resolves(),
    publish: sinon.stub().resolves(),
    ...overrides,
  };
}

function row(extra: Record<string, unknown> = {}) {
  return {
    _id: new mongoose.Types.ObjectId(),
    topic: 'entity-events',
    key: 'userAdded',
    orderingKey: 'user:org-1:user-1',
    createdAt: new Date(),
    value: '{"eventType":"userAdded"}',
    headers: { eventType: 'userAdded' },
    attempts: 0,
    status: 'pending',
    ...extra,
  };
}

/**
 * Drives one claim per pass and then an empty queue, which is how the
 * dispatcher sees things: take the oldest unblocked row, deliver it, look
 * again, stop when there is nothing left.
 *
 * `blocked` decides what the ordering check finds: null means nothing older
 * about this entity is outstanding, so the row is free to go.
 */
function stubClaims(rows: unknown[], blocked: unknown = null) {
  const page = (rowsForPage: unknown[]) =>
    ({
      sort: () => ({
        skip: (n: number) => ({
          limit: () => ({ exec: async () => (n === 0 ? rowsForPage : []) }),
        }),
      }),
    }) as any;

  const find = sinon.stub(OutboxEvent, 'find');
  rows.forEach((r, i) => find.onCall(i).returns(page([r])));
  find.onCall(rows.length).returns(page([]));

  const exists = sinon.stub(OutboxEvent, 'exists').resolves(blocked as any);
  const claim = sinon.stub(OutboxEvent, 'findOneAndUpdate');
  rows.forEach((r, i) => claim.onCall(i).returns({ exec: async () => r } as any));
  return { find, exists, claim };
}

describe('OutboxDispatcher', () => {
  let update: sinon.SinonStub;

  beforeEach(() => {
    update = sinon
      .stub(OutboxEvent, 'updateOne')
      .returns({ exec: async () => ({}) } as any);
  });

  afterEach(() => sinon.restore());

  it('publishes a queued event and marks it delivered', async () => {
    const event = row();
    stubClaims([event]);
    const producer = makeProducer();

    const delivered = await new OutboxDispatcher(
      producer as any,
      makeLogger() as any,
    ).drain();

    expect(delivered).to.equal(1);
    expect(producer.publish.calledOnce).to.equal(true);
    expect(producer.publish.firstCall.args[0]).to.equal('entity-events');
    expect(producer.publish.firstCall.args[1]).to.include({
      key: 'userAdded',
      value: '{"eventType":"userAdded"}',
    });
    expect(update.firstCall.args[1].$set.status).to.equal('published');
  });

  it('delivers an event under the id of the request that stored it, or a fresh sys- root', async () => {
    const stored = runWithRequestContext({ rootId: 'web-abc' }, () =>
      withRequestIdHeader({ eventType: 'userAdded' }),
    );
    expect(stored).to.deep.equal({ eventType: 'userAdded', 'x-request-id': 'web-abc' });
    expect(withRequestIdHeader({ eventType: 'x' })).to.deep.equal({ eventType: 'x' });

    stubClaims([row({ headers: stored }), row()]);
    const seen: (string | undefined)[] = [];
    const producer = makeProducer({
      publish: sinon.stub().callsFake(async () => {
        seen.push(getRootId());
      }),
    });
    await new OutboxDispatcher(producer as any, makeLogger() as any).drain();

    expect(seen[0]).to.equal('web-abc');
    expect(seen[1]).to.match(/^sys-/);
  });

  it('keeps a failed event for another try instead of losing it', async () => {
    // This is the whole point: the old code logged the failure and returned,
    // leaving the caller believing the event had been delivered.
    stubClaims([row()]);
    const producer = makeProducer({
      publish: sinon.stub().rejects(new Error('broker unreachable')),
    });

    const delivered = await new OutboxDispatcher(
      producer as any,
      makeLogger() as any,
    ).drain();

    expect(delivered).to.equal(0);
    const set = update.firstCall.args[1].$set;
    expect(set.status).to.equal('pending');
    expect(set.attempts).to.equal(1);
    expect(set.lastError).to.contain('broker unreachable');
    expect(set.nextAttemptAt).to.be.a('date');
  });

  it('backs off further on each successive failure', async () => {
    stubClaims([row({ attempts: 1 }), row({ attempts: 4 })]);
    const producer = makeProducer({
      publish: sinon.stub().rejects(new Error('still down')),
    });

    await new OutboxDispatcher(producer as any, makeLogger() as any).drain();

    const firstWait =
      update.firstCall.args[1].$set.nextAttemptAt.getTime() - Date.now();
    const laterWait =
      update.secondCall.args[1].$set.nextAttemptAt.getTime() - Date.now();
    expect(laterWait).to.be.greaterThan(firstWait);
  });

  it('never gives up on an event, however many times it has failed', async () => {
    // An earlier version parked a row as `failed` after enough attempts. The
    // claim query never looks at failed rows, so that was a silent drop in
    // disguise — precisely the bug this mechanism exists to remove.
    stubClaims([row({ attempts: 99 })]);
    const logger = makeLogger();
    const producer = makeProducer({
      publish: sinon.stub().rejects(new Error('still down')),
    });

    await new OutboxDispatcher(producer as any, logger as any).drain();

    expect(update.firstCall.args[1].$set.status).to.equal('pending');
    expect(update.firstCall.args[1].$set.attempts).to.equal(100);
    expect(logger.error.called).to.equal(true);
  });

  it('holds an event back while something older about the same entity is stuck', async () => {
    // A failed event returns to pending with a future retry time. Without
    // this check the next pass would deliver a later event about the same
    // user — an update, or a deletion — ahead of it.
    const { claim } = stubClaims([row()], { _id: 'an-older-row' });
    const producer = makeProducer();

    const delivered = await new OutboxDispatcher(
      producer as any,
      makeLogger() as any,
    ).drain();

    expect(delivered).to.equal(0);
    expect(claim.called).to.equal(false);
    expect(producer.publish.called).to.equal(false);
  });

  it('warns quietly at first and escalates to an error', async () => {
    stubClaims([row({ attempts: 0 })]);
    const early = makeLogger();
    await new OutboxDispatcher(
      makeProducer({ publish: sinon.stub().rejects(new Error('blip')) }) as any,
      early as any,
    ).drain();
    expect(early.warn.called).to.equal(true);
    expect(early.error.called).to.equal(false);

    sinon.restore();
    update = sinon
      .stub(OutboxEvent, 'updateOne')
      .returns({ exec: async () => ({}) } as any);
    stubClaims([row({ attempts: 8 })]);
    const persistent = makeLogger();
    await new OutboxDispatcher(
      makeProducer({ publish: sinon.stub().rejects(new Error('still down')) }) as any,
      persistent as any,
    ).drain();
    expect(persistent.error.called).to.equal(true);
  });

  it('claims only events that are due, and reclaims abandoned ones', async () => {
    const { find, exists } = stubClaims([]);
    await new OutboxDispatcher(
      makeProducer() as any,
      makeLogger() as any,
    ).drain();

    const query = find.firstCall.args[0] as { $or: Record<string, unknown>[] };
    // Due pending work.
    expect(query.$or[0]).to.have.property('status', 'pending');
    expect(query.$or[0]).to.have.property('nextAttemptAt');
    // And rows whose holder died mid-publish, which would otherwise stick.
    expect(query.$or[1]).to.have.property('status', 'publishing');
    expect(query.$or[1]).to.have.property('claimedAt');
    // And the ordering check is what keeps one entity's events in sequence.
    expect(exists.called).to.equal(false);
  });

  it('walks past a window full of blocked rows to reach one that can go', async () => {
    // Blocked rows are themselves due — it is their predecessor that is in
    // backoff — so after an outage they fill the front of the queue. Reading
    // one batch and stopping would starve every unrelated entity until those
    // predecessors came due, which can be five minutes.
    const blockedRows = Array.from({ length: 20 }, () =>
      row({ orderingKey: 'user:org-1:stuck' }),
    );
    const free = row({ orderingKey: 'user:org-1:free' });

    let call = 0;
    sinon.stub(OutboxEvent, 'find').callsFake(
      () =>
        ({
          sort: () => ({
            skip: (n: number) => ({
              limit: () => ({
                exec: async () => {
                  call += 1;
                  // Second pass of the drain loop: the queue is empty.
                  if (call > 2) return [];
                  return n === 0 ? blockedRows : [free];
                },
              }),
            }),
          }),
        }) as any,
    );
    sinon
      .stub(OutboxEvent, 'exists')
      .callsFake(async (q: any) =>
        q.orderingKey === 'user:org-1:stuck' ? ({ _id: 'older' } as any) : null,
      );
    sinon
      .stub(OutboxEvent, 'findOneAndUpdate')
      .returns({ exec: async () => free } as any);
    const producer = makeProducer();

    const delivered = await new OutboxDispatcher(
      producer as any,
      makeLogger() as any,
    ).drain();

    expect(delivered).to.equal(1);
    expect(producer.publish.calledOnce).to.equal(true);
  });

  it('re-asserts the due condition when taking a row, not just its status', async () => {
    // Otherwise two instances can take the same abandoned row: the first
    // refreshes claimedAt but leaves the status at `publishing`, so a match
    // on status alone would still succeed for the second and both would
    // publish the same event.
    const { claim } = stubClaims([row({ status: 'publishing' })]);

    await new OutboxDispatcher(
      makeProducer() as any,
      makeLogger() as any,
    ).drain();

    const predicate = claim.firstCall.args[0] as Record<string, unknown>;
    expect(predicate).to.have.property('_id');
    expect(predicate).to.have.property('$or');
    const branches = predicate.$or as Record<string, unknown>[];
    expect(branches[1]).to.have.property('claimedAt');
  });

  it('connects the producer if it is not connected yet', async () => {
    stubClaims([row()]);
    const producer = makeProducer({ isConnected: sinon.stub().returns(false) });

    await new OutboxDispatcher(producer as any, makeLogger() as any).drain();

    expect(producer.connect.calledOnce).to.equal(true);
    expect(producer.publish.calledOnce).to.equal(true);
  });

  it('survives a pass that fails for an unknown reason, and logs it as an ERROR', async () => {
    // A failing pass must not stop later ticks from running.
    sinon.stub(OutboxEvent, 'find').throws(new Error('no mongo'));
    const logger = makeLogger();

    const delivered = await new OutboxDispatcher(
      makeProducer() as any,
      logger as any,
    ).drain();

    expect(delivered).to.equal(0);
    expect(logger.error.called).to.equal(true);
  });

  it('does not start a second pass while one is running', async () => {
    let release: (() => void) | null = null;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    stubClaims([row(), row()]);
    const producer = makeProducer({
      publish: sinon.stub().callsFake(async () => gate),
    });
    const dispatcher = new OutboxDispatcher(producer as any, makeLogger() as any);

    const first = dispatcher.drain();
    const second = await dispatcher.drain();
    expect(second).to.equal(0);

    release!();
    await first;
  });

  describe('waking instead of waiting for the poll', () => {
    /** Lets the stubbed database calls of a pass run; nothing here waits on a timer. */
    const settle = async () => {
      for (let i = 0; i < 50; i += 1) await new Promise((resolve) => setImmediate(resolve));
    };
    /** A poll so long that only a wake can have delivered anything in a test. */
    const NEVER = 60 * 60 * 1000;
    let running: OutboxDispatcher[] = [];
    const startDispatcher = (producer: ReturnType<typeof makeProducer>, logger = makeLogger(), inserts: (() => unknown) | null = null) => {
      const dispatcher = new OutboxDispatcher(producer as any, logger as any, NEVER, undefined, { inserts: inserts as any });
      dispatcher.start();
      running.push(dispatcher);
      return dispatcher;
    };
    afterEach(async () => {
      await Promise.all(running.map((d) => d.stop()));
      running = [];
    });

    it('a row written outside a transaction goes out at once', async () => {
      stubClaims([row()]);
      const producer = makeProducer();
      startDispatcher(producer);

      wakeOutbox();
      await settle();

      expect(producer.publish.calledOnce).to.equal(true);
    });

    it('a row written in a transaction goes out once its session ends, never before the commit, and several rows wake it once', async () => {
      const { find } = stubClaims([row()]);
      const producer = makeProducer();
      startDispatcher(producer);
      const session = new EventEmitter();

      wakeOutbox(session as never);
      wakeOutbox(session as never);
      await settle();
      expect(find.called, 'nothing is looked for before the commit').to.equal(false);
      expect(session.listenerCount('ended')).to.equal(1);

      session.emit('ended');
      await settle();
      expect(producer.publish.calledOnce).to.equal(true);
    });

    it('a wake during a pass makes it look once more, so a row written meanwhile is not left for the poll', async () => {
      const first = row();
      const second = row({ orderingKey: 'user:org-1:user-2' });
      const page = (rows: unknown[]) =>
        ({ sort: () => ({ skip: (n: number) => ({ limit: () => ({ exec: async () => (n === 0 ? rows : []) }) }) }) }) as any;
      const find = sinon.stub(OutboxEvent, 'find');
      find.onCall(0).returns(page([first]));
      find.onCall(1).returns(page([]));
      find.onCall(2).returns(page([second]));
      find.returns(page([]));
      sinon.stub(OutboxEvent, 'exists').resolves(null as any);
      const claim = sinon.stub(OutboxEvent, 'findOneAndUpdate');
      claim.onCall(0).returns({ exec: async () => first } as any);
      claim.onCall(1).returns({ exec: async () => second } as any);
      let release!: () => void;
      const gate = new Promise<void>((resolve) => {
        release = resolve;
      });
      const producer = makeProducer({ publish: sinon.stub().onFirstCall().callsFake(() => gate).resolves() });
      const dispatcher = startDispatcher(producer);

      const pass = dispatcher.drain();
      await settle();
      // The second row is written while the first is being published.
      wakeOutbox();
      release();
      expect(await pass).to.equal(2);
      expect(producer.publish.args.map((a) => a[1].key)).to.deep.equal(['userAdded', 'userAdded']);
      expect(find.callCount).to.equal(4);
    });

    it('a row another instance wrote wakes it through the insert stream; a stream that breaks opens again while the poll carries on', async () => {
      const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] });
      try {
        stubClaims([row()]);
        const producer = makeProducer();
        const logger = makeLogger();
        const streams: Array<EventEmitter & { close: sinon.SinonStub }> = [];
        const open = sinon.stub().callsFake(() => {
          const stream = Object.assign(new EventEmitter(), { close: sinon.stub().resolves() });
          streams.push(stream);
          return stream;
        });
        const dispatcher = startDispatcher(producer, logger, open);
        expect(open.callCount).to.equal(1);

        streams[0]!.emit('change', { _id: { _data: 'token' } });
        await settle();
        expect(producer.publish.calledOnce).to.equal(true);

        streams[0]!.emit('error', new Error('primary stepped down'));
        expect(logger.warn.calledOnce).to.equal(true);
        expect(streams[0]!.close.calledOnce).to.equal(true);
        clock.tick(999);
        expect(open.callCount).to.equal(1);
        clock.tick(1);
        expect(open.callCount).to.equal(2);

        await dispatcher.stop();
        expect(streams[1]!.close.calledOnce).to.equal(true);
        clock.tick(60_000);
        expect(open.callCount).to.equal(2);
      } finally {
        clock.restore();
      }
    });

    it('a stopped dispatcher is not woken', async () => {
      const { find } = stubClaims([row()]);
      const dispatcher = startDispatcher(makeProducer());
      await dispatcher.stop();

      wakeOutbox();
      await settle();

      expect(find.called).to.equal(false);
    });

    it('opens no insert stream on a standalone server, where there are none', () => {
      const before = process.env.REPLICA_SET_AVAILABLE;
      process.env.REPLICA_SET_AVAILABLE = 'false';
      try {
        const logger = makeLogger();
        const dispatcher = new OutboxDispatcher(makeProducer() as any, logger as any, NEVER);
        dispatcher.start();
        running.push(dispatcher);
        expect(logger.info.firstCall.args[1]).to.deep.include({ wakesOnInsert: false });
      } finally {
        if (before === undefined) delete process.env.REPLICA_SET_AVAILABLE;
        else process.env.REPLICA_SET_AVAILABLE = before;
      }
    });

    // With the replica-set flag on, the insert stream opens exactly when the outbox lives on MongoDB.
    for (const [store, keep, wakes] of [
      ['postgres', undefined, false],
      ['postgres', 'outbox', true],
      ['mongo', undefined, true],
    ] as const) {
      it(`DOC_STORE=${store}${keep ? ` keeping ${keep} on MongoDB` : ''}: ${wakes ? 'opens' : 'opens no'} MongoDB insert stream`, () => {
        const before = { rs: process.env.REPLICA_SET_AVAILABLE, store: process.env.DOC_STORE, keep: process.env.DOC_STORE_MONGO_REPOS };
        process.env.REPLICA_SET_AVAILABLE = 'true';
        process.env.DOC_STORE = store;
        if (keep) process.env.DOC_STORE_MONGO_REPOS = keep;
        else delete process.env.DOC_STORE_MONGO_REPOS;
        // A fake stream, so the case that opens one touches no database; put back in `finally` whatever happens.
        const opened = sinon.stub(OutboxDispatcher.prototype as any, 'watchInserts');
        try {
          const logger = makeLogger();
          const dispatcher = new OutboxDispatcher(makeProducer() as any, logger as any, NEVER);
          dispatcher.start();
          running.push(dispatcher);
          expect(logger.info.firstCall.args[1]).to.deep.include({ wakesOnInsert: wakes });
        } finally {
          opened.restore();
          for (const [k, v] of [['REPLICA_SET_AVAILABLE', before.rs], ['DOC_STORE', before.store], ['DOC_STORE_MONGO_REPOS', before.keep]] as const) {
            if (v === undefined) delete process.env[k];
            else process.env[k] = v;
          }
        }
      });
    }
  });
});

/**
 * A queue whose claim hands each row out once, as the stores' atomic claims do
 * (PostgreSQL FOR UPDATE SKIP LOCKED, MongoDB findOneAndUpdate). `onEmpty` runs
 * when a claim finds nothing, before it answers.
 */
function memoryOutbox(onEmpty: () => void = () => {}) {
  const pending: OutboxEventRow[] = [];
  const published: string[] = [];
  const repo = {
    claimNext: async () => {
      const next = pending.shift();
      if (next) return next;
      onEmpty();
      return null;
    },
    markPublished: async (id: string) => {
      published.push(id);
    },
    markFailed: async () => {},
  } as unknown as OutboxRepository;
  const add = (id: string) =>
    pending.push({
      _id: id,
      topic: 'entity-events',
      key: 'userAdded',
      orderingKey: `user:org-1:${id}`,
      value: '{}',
      status: 'pending',
      attempts: 0,
      nextAttemptAt: new Date(),
      createdAt: new Date(),
    });
  return { repo, add, published };
}

async function until(check: () => boolean, ms = 2000): Promise<void> {
  const deadline = Date.now() + ms;
  while (!check()) {
    if (Date.now() > deadline) throw new Error('timed out');
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
}

describe('kickOutbox', () => {
  const HOUR = 60 * 60 * 1000;
  let dispatcher: OutboxDispatcher | null = null;

  afterEach(async () => {
    await dispatcher?.stop();
    dispatcher = null;
    setOutboxRepository();
    sinon.restore();
  });

  it('delivers what was just committed without waiting for the timer', async () => {
    const outbox = memoryOutbox();
    setOutboxRepository(outbox.repo);
    const producer = makeProducer();
    dispatcher = new OutboxDispatcher(producer as any, makeLogger() as any, HOUR);
    dispatcher.start();

    outbox.add('org-created');
    outbox.add('admin-added');
    kickOutbox();

    await until(() => outbox.published.length === 2);
    expect(outbox.published).to.deep.equal(['org-created', 'admin-added']);
    expect(producer.publish.callCount).to.equal(2);
  });

  it('makes a running pass look again when the kick lands after its last empty claim', async () => {
    // The pass in flight found the queue empty just before the new rows
    // committed; without another look they would wait for the next tick.
    let kicked = false;
    const outbox = memoryOutbox(() => {
      if (kicked) return;
      kicked = true;
      outbox.add('admin-added');
      kickOutbox();
    });
    setOutboxRepository(outbox.repo);
    const producer = makeProducer();
    dispatcher = new OutboxDispatcher(producer as any, makeLogger() as any, HOUR);
    dispatcher.start();
    outbox.add('org-created');

    expect(await dispatcher.drain()).to.equal(2);
    expect(outbox.published).to.deep.equal(['org-created', 'admin-added']);
  });

  it('never sends an event twice, however many kicks and ticks overlap', async () => {
    let emptyClaims = 0;
    const outbox = memoryOutbox(() => {
      emptyClaims += 1;
    });
    setOutboxRepository(outbox.repo);
    const producer = makeProducer();
    dispatcher = new OutboxDispatcher(producer as any, makeLogger() as any, 5);
    dispatcher.start();
    outbox.add('org-created');

    kickOutbox();
    kickOutbox();
    await Promise.all([dispatcher.drain(), dispatcher.drain()]);
    // Two more passes found the queue empty: timer ticks ran after the kicks and drains.
    const afterDrains = emptyClaims;
    await until(() => emptyClaims >= afterDrains + 2);

    expect(producer.publish.callCount).to.equal(1);
    expect(outbox.published).to.deep.equal(['org-created']);
  });

  it('leaves the timer running as the fallback', async () => {
    let emptyClaims = 0;
    const outbox = memoryOutbox(() => {
      emptyClaims += 1;
    });
    setOutboxRepository(outbox.repo);
    const producer = makeProducer();
    dispatcher = new OutboxDispatcher(producer as any, makeLogger() as any, 10);
    dispatcher.start();
    kickOutbox();
    // The kick's pass is over before the row lands, so only a tick can deliver it.
    await until(() => emptyClaims >= 1);

    outbox.add('later');
    await until(() => outbox.published.length === 1);
    expect(outbox.published).to.deep.equal(['later']);
  });

  it('does nothing once the dispatcher has stopped', async () => {
    const outbox = memoryOutbox();
    setOutboxRepository(outbox.repo);
    const producer = makeProducer();
    const stopped = new OutboxDispatcher(producer as any, makeLogger() as any, HOUR);
    stopped.start();
    await stopped.stop();
    outbox.add('org-created');

    kickOutbox();
    expect(producer.publish.called).to.equal(false);
  });
});

describe('a pass that fails', () => {
  const FAILED = 'Outbox dispatcher pass failed';
  const serverAway = (): Error =>
    new mongoose.mongo.MongoServerSelectionError('getaddrinfo ENOTFOUND db', {} as never);
  let clock: sinon.SinonFakeTimers;
  let failure: Error | null;
  let logger: ReturnType<typeof makeLogger>;

  beforeEach(() => {
    clock = sinon.useFakeTimers({ now: 1_000_000, toFake: ['Date'] });
    failure = null;
    logger = makeLogger();
    setOutboxRepository({
      claimNext: async () => {
        if (failure) throw failure;
        return null;
      },
    } as unknown as OutboxRepository);
  });

  afterEach(() => {
    clock.restore();
    setOutboxRepository();
    sinon.restore();
  });

  const make = (concurrency = 1) =>
    new OutboxDispatcher(makeProducer() as any, logger as any, 60_000, undefined, { inserts: null, concurrency });

  it('warns while the database is away, with one ERROR once that has lasted 30 seconds', async () => {
    const d = make(4);
    failure = serverAway();

    await d.drain();
    expect(logger.error.called).to.equal(false);
    expect(logger.warn.callCount).to.equal(4);
    expect(logger.warn.firstCall.args).to.deep.equal([FAILED, { error: 'getaddrinfo ENOTFOUND db', down_ms: 0 }]);

    clock.tick(30_000);
    await d.drain();
    await d.drain();
    expect(logger.error.callCount).to.equal(1);
    expect(logger.error.firstCall.args).to.deep.equal([FAILED, { error: 'getaddrinfo ENOTFOUND db', down_ms: 30_000 }]);
    expect(logger.warn.callCount).to.equal(11);
  });

  it('a claim that succeeds ends the outage, so the next one warns first and can alert again', async () => {
    const d = make();
    failure = serverAway();
    await d.drain();
    clock.tick(30_000);
    await d.drain();
    expect(logger.error.callCount).to.equal(1);

    failure = null;
    await d.drain();
    failure = serverAway();
    await d.drain();
    expect(logger.error.callCount).to.equal(1);
    expect(logger.warn.lastCall.args[1]).to.include({ down_ms: 0 });

    clock.tick(30_000);
    await d.drain();
    expect(logger.error.callCount).to.equal(2);
  });

  for (const [what, lost] of [
    ['a dropped MongoDB connection', () => new mongoose.mongo.MongoNetworkError('connection closed')],
    ['an operation Mongoose buffered', () => new mongoose.Error('Operation `outbox.find()` buffering timed out after 10000ms')],
    ['a lost PostgreSQL connection', () => new ConnectionLost(false)],
    ['no PostgreSQL connection in time', () => new PoolTimeout()],
  ] as const) {
    it(`${what} is an outage: a WARNING`, async () => {
      failure = lost();
      await make().drain();
      expect(logger.error.called).to.equal(false);
      expect(logger.warn.calledOnce).to.equal(true);
    });
  }

  for (const [what, refused] of [
    ['a query MongoDB refused', () => new mongoose.mongo.MongoServerError({ message: 'not authorized', code: 13 })],
    ['a statement PostgreSQL refused', () => new PermissionDenied()],
    ['a bug of ours', () => new TypeError('x is not a function')],
  ] as const) {
    it(`${what} is an ERROR each time`, async () => {
      const d = make();
      failure = refused();
      await d.drain();
      await d.drain();
      expect(logger.warn.called).to.equal(false);
      expect(logger.error.callCount).to.equal(2);
      expect(logger.error.firstCall.args).to.deep.equal([FAILED, { error: failure.message }]);
    });
  }
});

describe('dispatch lanes', () => {
  const HOUR = 60 * 60 * 1000;
  let dispatchers: OutboxDispatcher[] = [];
  const make = (producer: unknown, options: ConstructorParameters<typeof OutboxDispatcher>[4]) => {
    const d = new OutboxDispatcher(producer as any, makeLogger() as any, HOUR, undefined, { inserts: null, ...options });
    dispatchers.push(d);
    return d;
  };

  afterEach(async () => {
    await Promise.all(dispatchers.map((d) => d.stop()));
    dispatchers = [];
    setOutboxRepository();
    sinon.restore();
  });

  it('asks the store only for its lane’s topics; a dispatcher without a lane asks for every topic', async () => {
    const claims: unknown[] = [];
    setOutboxRepository({ claimNext: async (o: unknown) => (claims.push(o), null) } as unknown as OutboxRepository);
    await make(makeProducer(), { topics: { only: ['conversation-changes'] } }).drain();
    await make(makeProducer(), {}).drain();
    expect((claims[0] as { topics?: unknown }).topics).to.deep.equal({ only: ['conversation-changes'] });
    expect(claims[1]).to.not.have.property('topics');
  });

  it('with concurrency K publishes K rows at once, and stop waits for every pass', async () => {
    const outbox = memoryOutbox();
    setOutboxRepository(outbox.repo);
    for (let i = 0; i < 8; i += 1) outbox.add(`r${i}`);
    let inFlight = 0;
    let most = 0;
    const gate: Array<() => void> = [];
    const producer = makeProducer({
      publish: sinon.stub().callsFake(async () => {
        inFlight += 1;
        most = Math.max(most, inFlight);
        await new Promise<void>((resolve) => gate.push(resolve));
        inFlight -= 1;
      }),
    });
    const d = make(producer, { concurrency: 4 });
    const drained = d.drain();
    await until(() => gate.length === 4);
    expect(most).to.equal(4);
    while (outbox.published.length < 8) {
      gate.splice(0).forEach((open) => open());
      await new Promise((resolve) => setImmediate(resolve));
    }
    expect(await drained).to.equal(8);
    expect(most).to.equal(4);
  });

  it('a store that committed rows in this process wakes every started dispatcher, and a stopped one no more', async () => {
    const outbox = memoryOutbox();
    setOutboxRepository(outbox.repo);
    const producer = makeProducer();
    const d = make(producer, { topics: { only: ['conversation-changes'] } });
    d.start();
    outbox.add('change');
    outboxAppended();
    await until(() => outbox.published.length === 1);
    await d.stop();
    outbox.add('later');
    outboxAppended();
    await new Promise((resolve) => setTimeout(resolve, 30));
    expect(outbox.published).to.deep.equal(['change']);
  });

  it('the change lane’s concurrency: 4 by default, held to 1..16', () => {
    expect(changeLaneConcurrency(undefined)).to.equal(4);
    expect(changeLaneConcurrency('nope')).to.equal(4);
    expect(changeLaneConcurrency('0')).to.equal(1);
    expect(changeLaneConcurrency('8')).to.equal(8);
    expect(changeLaneConcurrency('99')).to.equal(16);
  });
});

describe('dispatch lanes: batches', () => {
  afterEach(() => {
    setOutboxRepository();
    sinon.restore();
  });

  it('with a batch, publishes each claim’s rows together, marks the sent ones and leaves a failed one for its retry', async () => {
    const rowOf = (id: string, topic = 'conversation-changes') =>
      ({ _id: id, topic, key: id, orderingKey: id, value: '{}', status: 'publishing', attempts: 0, nextAttemptAt: new Date(), createdAt: new Date() }) as OutboxEventRow;
    const claims = [[rowOf('a'), rowOf('b'), rowOf('bad')], []];
    const limits: number[] = [];
    const marked: string[][] = [];
    const failed: string[] = [];
    setOutboxRepository({
      claimBatch: async (_o: unknown, limit: number) => (limits.push(limit), claims.shift() ?? []),
      markPublished: async (id: string) => void marked.push([id]),
      markPublishedMany: async (ids: string[]) => void marked.push([...ids]),
      markFailed: async (id: string) => void failed.push(id),
    } as unknown as OutboxRepository);
    const producer = makeProducer({
      publish: sinon.stub().callsFake(async (_t: string, m: { key: string }) => {
        if (m.key === 'bad') throw new Error('broker refused');
      }),
    });
    const delivered = await new OutboxDispatcher(producer as any, makeLogger() as any, 60_000, undefined, { inserts: null, batch: 50 }).drain();
    expect(limits).to.deep.equal([50, 50]);
    expect(delivered).to.equal(2);
    expect(marked.flat().sort()).to.deep.equal(['a', 'b']);
    expect(failed).to.deep.equal(['bad']);
  });

  const batchRow = (id: string) =>
    ({ _id: id, topic: 'conversation-changes', key: id, orderingKey: id, value: '{}', status: 'publishing', attempts: 0, nextAttemptAt: new Date(), createdAt: new Date() }) as OutboxEventRow;

  it('marks a row once it is out, without waiting for a slower row of its claim', async () => {
    const claims = [[batchRow('fast'), batchRow('slow')], []];
    const marked: string[] = [];
    setOutboxRepository({
      claimBatch: async () => claims.shift() ?? [],
      markPublished: async (id: string) => void marked.push(id),
      markPublishedMany: async (ids: string[]) => void marked.push(...ids),
    } as unknown as OutboxRepository);
    let release!: () => void;
    const slow = new Promise<void>((resolve) => (release = resolve));
    const producer = makeProducer({
      publish: sinon.stub().callsFake(async (_t: string, m: { key: string }) => {
        if (m.key === 'slow') await slow;
      }),
    });
    const drained = new OutboxDispatcher(producer as any, makeLogger() as any, 60_000, undefined, { inserts: null, batch: 50 }).drain();
    await until(() => marked.includes('fast'));
    expect(marked).to.deep.equal(['fast']);
    release();
    expect(await drained).to.equal(2);
    expect(marked).to.deep.equal(['fast', 'slow']);
  });

  it('a failure that cannot be recorded ends the pass only after the claim’s other publishes have settled', async () => {
    const claims = [[batchRow('bad'), batchRow('slow')], []];
    setOutboxRepository({
      claimBatch: async () => claims.shift() ?? [],
      markPublished: async () => undefined,
      markPublishedMany: async () => undefined,
      markFailed: async () => {
        throw new Error('store down');
      },
    } as unknown as OutboxRepository);
    let release!: () => void;
    const slow = new Promise<void>((resolve) => (release = resolve));
    let slowDone = false;
    const producer = makeProducer({
      publish: sinon.stub().callsFake(async (_t: string, m: { key: string }) => {
        if (m.key === 'bad') throw new Error('broker refused');
        await slow;
        slowDone = true;
      }),
    });
    const d = new OutboxDispatcher(producer as any, makeLogger() as any, 60_000, undefined, { inserts: null, batch: 50 });
    let ended = false;
    const drained = d.drain().then((n) => ((ended = true), n));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(ended).to.equal(false);
    release();
    await drained;
    expect(slowDone).to.equal(true);
  });
});
