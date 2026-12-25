/**
 * Contract every OutboxRepository and MailLogRepository must meet.
 * Store-neutral: the store under test supplies the repositories, a unit of
 * work, and raw-store helpers.
 */
import { expect } from 'chai';
import type {
  NewOutboxEvent,
  OutboxRepository,
  OutboxEventRow,
} from '../../../src/libs/repositories/outbox';
import type { MailLogRepository } from '../../../src/libs/repositories/mail-log';
import type { UnitOfWork } from '../../../src/libs/repositories/uow';
import { onOutboxAppended } from '../../../src/libs/repositories/outbox/wake';
import { runWithRequestContext } from '../../../src/libs/context/request-context';

export interface OutboxFixture {
  repo: OutboxRepository;
  /** Absent when the mail log is covered by its own suite. */
  mailLog?: MailLogRepository;
  uow: UnitOfWork;
  /** True when a rolled-back unit of work undoes its writes (a replica set). */
  transactional: boolean;
  /** Every outbox row, oldest first. */
  allRows(): Promise<OutboxEventRow[]>;
  /** Removes all outbox rows, so each test starts empty. */
  clear(): Promise<void>;
  setCreatedAt(id: string, at: Date): Promise<void>;
  setRow(id: string, set: Record<string, unknown>): Promise<void>;
  mailLogRows?(): Promise<Record<string, unknown>[]>;
  newId(): string;
  /**
   * Appends an event as the org would (PostgreSQL: in the org's unit; MongoDB names the org only in the event's
   * value); absent: `repo.append`.
   */
  appendIn?(orgId: string, event: NewOutboxEvent): Promise<void>;
  /**
   * True when a rolled-back unit wakes no dispatcher (PostgreSQL runs the wake as a commit hook). MongoDB wakes when the
   * session ends, which an abort also does: harmless, the pass finds nothing.
   */
  wakesOnlyOnCommit?: boolean;
  /** What a row id looks like in this store (an ObjectId by default; a database sequence number on PostgreSQL). */
  idPattern?: RegExp;
  /** How many store writes (insert commands or statements) `fn` sent. */
  countWrites<T>(fn: () => Promise<T>): Promise<{ out: T; writes: number }>;
}

const OPTS = { leaseMs: 60_000, candidateBatch: 2, maxScan: 20 };

export function describeOutboxContract(fx: OutboxFixture): void {
  const { repo } = fx;
  const ev = (over: Partial<NewOutboxEvent> = {}): NewOutboxEvent => ({
    topic: 'entity-events',
    key: 'userAdded',
    orderingKey: 'global',
    value: '{}',
    headers: { eventType: 'userAdded' },
    status: 'pending',
    attempts: 0,
    nextAttemptAt: new Date(Date.now() - 1000),
    ...over,
  });
  /** Appends events oldest first with distinct, increasing createdAt. */
  const appendAll = async (events: NewOutboxEvent[]): Promise<OutboxEventRow[]> => {
    for (const e of events) await repo.append(e);
    const rows = await fx.allRows();
    for (const [i, r] of rows.entries()) await fx.setCreatedAt(r._id, new Date(Date.now() - 100_000 + i * 1000));
    return fx.allRows();
  };

  beforeEach(() => fx.clear());

  describe('append', () => {
    it('stores a pending event with string id and its headers', async () => {
      await repo.append(ev({ key: 'k1', value: '{"a":1}' }));
      const [row] = await fx.allRows();
      expect(row!._id).to.match(fx.idPattern ?? /^[0-9a-f]{24}$/);
      expect(row).to.include({ topic: 'entity-events', key: 'k1', value: '{"a":1}', status: 'pending', attempts: 0 });
      expect(row!.headers).to.deep.equal({ eventType: 'userAdded' });
    });

    it('is stored with the change that caused it: a rolled-back unit of work leaves no event (replica set)', async () => {
      let thrown = false;
      try {
        await fx.uow.run(async (tx) => {
          await repo.append(ev({ key: 'in-tx' }), tx);
          throw new Error('abort');
        });
      } catch {
        thrown = true;
      }
      expect(thrown).to.equal(true);
      expect((await fx.allRows()).length).to.equal(fx.transactional ? 0 : 1);
    });

    it('a committed unit of work keeps it', async () => {
      await fx.uow.run((tx) => repo.append(ev({ key: 'kept' }), tx));
      expect((await fx.allRows()).map((r) => r.key)).to.deep.equal(['kept']);
    });
  });

  it('append and appendMany store the id of the request that wrote the row, and keep one the row already names', async () => {
    await runWithRequestContext({ rootId: 'web-abc' }, async () => {
      await repo.append(ev({ key: 'one' }));
      await repo.appendMany([
        ev({ key: 'many' }),
        ev({ key: 'bare', headers: undefined }),
        ev({ key: 'named', headers: { 'x-request-id': 'web-first' } }),
      ]);
    });
    const byKey = Object.fromEntries((await fx.allRows()).map((r) => [r.key, r.headers]));
    expect(byKey).to.deep.equal({
      one: { eventType: 'userAdded', 'x-request-id': 'web-abc' },
      many: { eventType: 'userAdded', 'x-request-id': 'web-abc' },
      bare: { 'x-request-id': 'web-abc' },
      named: { 'x-request-id': 'web-first' },
    });
  });

  describe("waking this process's dispatchers", () => {
    let wakes = 0;
    let off: () => void = () => undefined;
    beforeEach(() => {
      wakes = 0;
      off = onOutboxAppended(() => (wakes += 1));
    });
    afterEach(() => off());

    it('a row appended in a unit of work wakes them once the unit commits, not before (replica set)', async () => {
      let before = -1;
      await fx.uow.run(async (tx) => {
        await repo.appendMany([ev({ key: 'w1' }), ev({ key: 'w2' })], tx);
        await repo.append(ev({ key: 'w3' }), tx);
        before = wakes;
      });
      await new Promise((resolve) => setImmediate(resolve));
      if (fx.transactional) expect(before).to.equal(0);
      expect(wakes).to.be.greaterThan(0);
    });

    it('a row appended outside a unit of work wakes them at once', async () => {
      await repo.append(ev({ key: 'now' }));
      expect(wakes).to.be.greaterThan(0);
    });

    // registered only where it holds, so a store job sees no skip
    if (fx.wakesOnlyOnCommit)
    it('a rolled-back unit wakes nobody', async () => {
      // The append must succeed: only this abort may roll it back, or the test proves nothing.
      const abort = new Error('abort after the append');
      const thrown = await fx.uow
        .run(async (tx) => {
          await repo.appendMany([ev({ key: 'gone' })], tx);
          throw abort;
        })
        .then(
          () => null,
          (e: unknown) => e,
        );
      expect(thrown).to.equal(abort);
      await new Promise((resolve) => setImmediate(resolve));
      expect(wakes).to.equal(0);
    });
  });

  describe('appendMany', () => {
    it('stores the events in one write, in the order given; none for an empty list', async () => {
      expect((await fx.countWrites(() => repo.appendMany([]))).writes, 'no write for none').to.equal(0);
      expect(await fx.allRows()).to.deep.equal([]);
      const { writes } = await fx.countWrites(() =>
        repo.appendMany([ev({ key: 'a' }), ev({ key: 'b' }), ev({ key: 'c', headers: undefined })]),
      );
      expect(writes, 'one write for three').to.equal(1);
      const rows = await fx.allRows();
      expect(rows.map((r) => r.key)).to.deep.equal(['a', 'b', 'c']);
      expect(rows[2]).to.not.have.property('headers');
    });

    it('a rolled-back unit of work leaves none of them (replica set)', async () => {
      // The append itself must succeed: only this abort may roll it back.
      const abort = new Error('abort after the append');
      let thrown: unknown;
      try {
        await fx.uow.run(async (tx) => {
          // Sent in the unit (the app's PostgreSQL role may insert but not read the outbox, so the write is counted):
          // the rollback below is what takes the rows away.
          const { writes } = await fx.countWrites(() => repo.appendMany([ev({ key: 'x' }), ev({ key: 'y' })], tx));
          expect(writes, 'written in the unit').to.equal(1);
          throw abort;
        });
      } catch (e) {
        thrown = e;
      }
      expect(thrown).to.equal(abort);
      expect((await fx.allRows()).length).to.equal(fx.transactional ? 0 : 2);
    });
  });

  describe('eraseTopicForOrg', () => {
    it("removes the org's events of one topic, delivered or not, in batches; never another topic's or another org's", async () => {
      const [org, elsewhere] = [fx.newId(), fx.newId()];
      const append = (orgId: string, key: string, topic: string) =>
        (fx.appendIn ?? ((_o: string, e: NewOutboxEvent) => repo.append(e)))(
          orgId,
          ev({ key, topic, orderingKey: `conversation:${orgId}:s`, value: JSON.stringify({ eventType: key, payload: { orgId } }) }),
        );
      await append(org, 'sent', 'conversation-changes');
      await append(org, 'pending', 'conversation-changes');
      await append(org, 'other-topic', 'entity-events');
      await append(elsewhere, 'theirs', 'conversation-changes');
      const sent = (await fx.allRows()).find((row) => row.key === 'sent');
      await fx.setRow(sent!._id, { status: 'published' });
      expect(await repo.eraseTopicForOrg(org, 'conversation-changes', 0), 'a zero limit erases nothing').to.equal(0);
      expect((await fx.allRows()).length).to.equal(4);
      expect(await repo.eraseTopicForOrg(org, 'conversation-changes', 1)).to.equal(1);
      expect(await repo.eraseTopicForOrg(org, 'conversation-changes', 5)).to.equal(1);
      expect(await repo.eraseTopicForOrg(org, 'conversation-changes', 5)).to.equal(0);
      expect((await fx.allRows()).map((row) => row.key).sort()).to.deep.equal(['other-topic', 'theirs']);
    });
  });

  describe('eraseDeliveredForOrg (WP114-FU-OUTBOX)', () => {
    it("removes the org's delivered events in batches, never one still on its way, nor another org's", async () => {
      const [org, elsewhere] = [fx.newId(), fx.newId()];
      const append = (orgId: string, key: string) =>
        (fx.appendIn ?? ((_o: string, e: NewOutboxEvent) => repo.append(e)))(
          orgId,
          ev({ key, orderingKey: `org:${orgId}`, value: JSON.stringify({ eventType: key, payload: { orgId } }) }),
        );
      for (const key of ['sent-1', 'sent-2', 'on-its-way']) await append(org, key);
      await append(elsewhere, 'theirs');
      for (const row of await fx.allRows()) {
        if (row.key !== 'on-its-way') await fx.setRow(row._id, { status: 'published' });
      }
      expect(await repo.eraseDeliveredForOrg(org, 1)).to.equal(1);
      expect(await repo.eraseDeliveredForOrg(org, 1)).to.equal(1);
      expect(await repo.eraseDeliveredForOrg(org, 1)).to.equal(0);
      expect((await fx.allRows()).map((row) => row.key).sort()).to.deep.equal(['on-its-way', 'theirs']);
      expect((await repo.claimNext(OPTS))?.key).to.equal('on-its-way');
    });
  });

  describe('deleteAllForOrg / countForOrg', () => {
    it("removes and counts every event of the org, delivered or not, never another org's", async () => {
      const [org, elsewhere] = [fx.newId(), fx.newId()];
      const append = (orgId: string, key: string, orderingKey: string) =>
        (fx.appendIn ?? ((_o: string, e: NewOutboxEvent) => repo.append(e)))(
          orgId,
          ev({ key, orderingKey, value: JSON.stringify({ eventType: key, payload: { orgId } }) }),
        );
      await append(org, 'sent', `org:${org}`);
      await append(org, 'pending', `user:${org}:${fx.newId()}`);
      await append(elsewhere, 'theirs', `org:${elsewhere}`);
      await append(elsewhere, 'their-person', `user:${elsewhere}:${fx.newId()}`);
      const sent = (await fx.allRows()).find((row) => row.key === 'sent');
      await fx.setRow(sent!._id, { status: 'published' });
      expect(await repo.countForOrg(org)).to.equal(2);
      expect(await repo.deleteAllForOrg(org)).to.equal(2);
      expect(await repo.countForOrg(org)).to.equal(0);
      expect(await repo.deleteAllForOrg(org)).to.equal(0);
      expect(await repo.countForOrg(elsewhere)).to.equal(2);
      expect((await fx.allRows()).map((row) => row.key).sort()).to.deep.equal(['their-person', 'theirs']);
    });
  });

  describe('deleteAllForOrg / countForOrg: events named by their payload', () => {
    it("removes and counts the org's control-plane and run-keyed events too, never another org's", async () => {
      const [org, elsewhere] = [fx.newId(), fx.newId()];
      const append = (orgId: string, key: string, orderingKey: string) =>
        (fx.appendIn ?? ((_o: string, e: NewOutboxEvent) => repo.append(e)))(
          orgId,
          ev({ key, orderingKey, value: JSON.stringify({ eventType: key, payload: { orgId, runId: orderingKey } }) }),
        );
      for (const orgId of [org, elsewhere]) {
        await append(orgId, `cp-${orgId}`, `cp:${orgId}`);
        await append(orgId, `run-${orgId}`, fx.newId());
      }
      expect(await repo.countForOrg(org)).to.equal(2);
      expect(await repo.deleteAllForOrg(org)).to.equal(2);
      expect(await repo.countForOrg(org)).to.equal(0);
      expect(await repo.countForOrg(elsewhere)).to.equal(2);
      expect((await fx.allRows()).map((row) => row.key).sort()).to.deep.equal([`cp-${elsewhere}`, `run-${elsewhere}`].sort());
    });
  });

  describe('the org of an event is its own top-level payload.orgId, never one nested deeper', () => {
    const appendFor = (orgId: string, key: string, payload: Record<string, unknown>) =>
      (fx.appendIn ?? ((_o: string, e: NewOutboxEvent) => repo.append(e)))(
        orgId,
        ev({ key, orderingKey: `org:${orgId}`, value: JSON.stringify({ eventType: key, payload }) }),
      );
    // org B's event is about org A (an org named inside its payload, written before B's own orgId)
    const seed = async () => {
      const [a, b] = [fx.newId(), fx.newId()];
      await appendFor(a, 'a-own', { orgId: a });
      await appendFor(b, 'b-about-a', { subject: { orgId: a }, orgId: b });
      return { a, b };
    };

    it('countForOrg and deleteAllForOrg of A leave B\'s event that names A inside its payload', async () => {
      const { a, b } = await seed();
      expect(await repo.countForOrg(a)).to.equal(1);
      expect(await repo.deleteAllForOrg(a)).to.equal(1);
      expect((await fx.allRows()).map((row) => row.key)).to.deep.equal(['b-about-a']);
      expect(await repo.countForOrg(b)).to.equal(1);
    });

    it('eraseDeliveredForOrg of A leaves B\'s delivered event that names A inside its payload', async () => {
      const { a } = await seed();
      for (const row of await fx.allRows()) await fx.setRow(row._id, { status: 'published' });
      expect(await repo.eraseDeliveredForOrg(a, 10)).to.equal(1);
      expect(await repo.eraseDeliveredForOrg(a, 10)).to.equal(0);
      expect((await fx.allRows()).map((row) => row.key)).to.deep.equal(['b-about-a']);
    });
  });

  describe('claimNext', () => {
    it('takes the oldest due event first and marks it publishing', async () => {
      const [a, b] = await appendAll([ev({ key: 'a', orderingKey: 'o1' }), ev({ key: 'b', orderingKey: 'o2' })]);
      const first = await repo.claimNext(OPTS);
      expect(first?._id).to.equal(a!._id);
      expect(first?.status).to.equal('publishing');
      expect(first?.claimedAt).to.be.instanceOf(Date);
      expect((await repo.claimNext(OPTS))?._id).to.equal(b!._id);
      expect(await repo.claimNext(OPTS)).to.equal(null);
    });

    it('skips events that are not due yet', async () => {
      await appendAll([ev({ nextAttemptAt: new Date(Date.now() + 3600_000) })]);
      expect(await repo.claimNext(OPTS)).to.equal(null);
    });

    it('holds back a later event while an older one about the same entity is undelivered, but not other entities', async () => {
      const [blocker, blocked, free] = await appendAll([
        ev({ key: 'first', orderingKey: 'user-1', nextAttemptAt: new Date(Date.now() + 3600_000) }),
        ev({ key: 'second', orderingKey: 'user-1' }),
        ev({ key: 'other', orderingKey: 'user-2' }),
      ]);
      expect((await repo.claimNext(OPTS))?._id).to.equal(free!._id);
      expect(await repo.claimNext(OPTS)).to.equal(null);
      await fx.setRow(blocker!._id, { nextAttemptAt: new Date(Date.now() - 1) });
      expect((await repo.claimNext(OPTS))?._id).to.equal(blocker!._id);
      expect(await repo.claimNext(OPTS)).to.equal(null);
      await repo.markPublished(blocker!._id);
      expect((await repo.claimNext(OPTS))?._id).to.equal(blocked!._id);
    });

    it('events of one entity created at the same instant are delivered in id order: the second waits for the first', async () => {
      const [first, second] = await appendAll([ev({ key: 'one', orderingKey: 'user-t' }), ev({ key: 'two', orderingKey: 'user-t' })]);
      const same = new Date(Date.now() - 100_000);
      await fx.setCreatedAt(first!._id, same);
      await fx.setCreatedAt(second!._id, same);
      expect((await repo.claimNext(OPTS))?._id).to.equal(first!._id);
      // the first is still publishing, so the second must not be handed to another dispatcher
      expect(await repo.claimNext(OPTS)).to.equal(null);
      await repo.markPublished(first!._id);
      expect((await repo.claimNext(OPTS))?._id).to.equal(second!._id);
    });

    it('walks past a full batch of blocked rows to reach an unblocked one', async () => {
      const rows = await appendAll([
        ev({ key: 'stuck', orderingKey: 'u1', nextAttemptAt: new Date(Date.now() + 3600_000) }),
        ev({ key: 'b1', orderingKey: 'u1' }),
        ev({ key: 'b2', orderingKey: 'u1' }),
        ev({ key: 'b3', orderingKey: 'u1' }),
        ev({ key: 'free', orderingKey: 'u2' }),
      ]);
      expect((await repo.claimNext(OPTS))?._id).to.equal(rows[4]!._id);
    });

    it('of several instances claiming at once, no event goes to two of them', async () => {
      await appendAll(Array.from({ length: 6 }, (_, i) => ev({ key: `e${i}`, orderingKey: `o${i}` })));
      const claimed = (await Promise.all(Array.from({ length: 12 }, () => repo.claimNext(OPTS)))).filter(Boolean) as OutboxEventRow[];
      // A pass that loses a race may come back empty while a row is left (the
      // next tick takes it), so only exclusivity is promised, then completeness.
      for (let next = await repo.claimNext(OPTS); next; next = await repo.claimNext(OPTS)) claimed.push(next);
      const ids = claimed.map((c) => c._id);
      expect(new Set(ids).size).to.equal(ids.length);
      expect(ids.length).to.equal(6);
    });

    it('a lane claims only its topics, and a lane that excepts them never claims them', async () => {
      const [entity, change, other] = await appendAll([
        ev({ key: 'entity', orderingKey: 'l1' }),
        ev({ key: 'change', topic: 'conversation-changes', orderingKey: 'l2' }),
        ev({ key: 'other', topic: 'agent-run-events', orderingKey: 'l3' }),
      ]);
      const lane = { ...OPTS, topics: { only: ['conversation-changes'] } };
      const rest = { ...OPTS, topics: { except: ['conversation-changes'] } };
      expect((await repo.claimNext(lane))?._id).to.equal(change!._id);
      expect(await repo.claimNext(lane)).to.equal(null);
      expect((await repo.claimNext(rest))?._id).to.equal(entity!._id);
      expect((await repo.claimNext(rest))?._id).to.equal(other!._id);
      expect(await repo.claimNext(rest)).to.equal(null);
    });

    it('a lane keeps the hold-back rule: a later row of the same entity waits for the older one', async () => {
      const [first, second] = await appendAll([
        ev({ key: 'one', topic: 'conversation-changes', orderingKey: 'conversation:o:s' }),
        ev({ key: 'two', topic: 'conversation-changes', orderingKey: 'conversation:o:s' }),
      ]);
      const lane = { ...OPTS, topics: { only: ['conversation-changes'] } };
      expect((await repo.claimNext(lane))?._id).to.equal(first!._id);
      expect(await repo.claimNext(lane)).to.equal(null);
      await repo.markPublished(first!._id);
      expect((await repo.claimNext(lane))?._id).to.equal(second!._id);
    });

    it('claimBatch takes up to its limit of due rows, oldest first, one per entity, of its lane only', async () => {
      const rows = await appendAll([
        ev({ key: 'a1', topic: 'conversation-changes', orderingKey: 'ca' }),
        ev({ key: 'a2', topic: 'conversation-changes', orderingKey: 'ca' }),
        ev({ key: 'b1', topic: 'conversation-changes', orderingKey: 'cb' }),
        ev({ key: 'x', orderingKey: 'cx' }),
        ev({ key: 'c1', topic: 'conversation-changes', orderingKey: 'cc' }),
        ev({ key: 'late', topic: 'conversation-changes', orderingKey: 'cd', nextAttemptAt: new Date(Date.now() + 3600_000) }),
      ]);
      const lane = { ...OPTS, topics: { only: ['conversation-changes'] } };
      const first = await repo.claimBatch(lane, 2);
      expect(first.map((r) => r.key)).to.deep.equal(['a1', 'b1']);
      expect(first.every((r) => r.status === 'publishing')).to.equal(true);
      // a1 is still on its way, so a2 waits; c1 is free
      expect((await repo.claimBatch(lane, 10)).map((r) => r.key)).to.deep.equal(['c1']);
      await repo.markPublishedMany(first.map((r) => r._id));
      expect((await repo.claimBatch(lane, 10)).map((r) => r.key)).to.deep.equal(['a2']);
      expect(await repo.claimBatch(lane, 10)).to.deep.equal([]);
      const published = (await fx.allRows()).filter((r) => r.status === 'published');
      expect(published.map((r) => r.key).sort()).to.deep.equal(['a1', 'b1']);
      expect(published.every((r) => r.publishedAt instanceof Date && r.claimedAt === undefined)).to.equal(true);
      expect(rows).to.have.length(6);
    });

    it('claimBatch reads past a window full of rows held back behind a head in backoff', async () => {
      const later = new Date(Date.now() + 3600_000);
      // The oldest row of one conversation waits for a retry; its 4 successors are due but held back behind it.
      await appendAll([
        ev({ key: 'held-head', topic: 'conversation-changes', orderingKey: 'conversation:o:held', nextAttemptAt: later }),
        ...[1, 2, 3, 4].map((i) => ev({ key: `held-${String(i)}`, topic: 'conversation-changes', orderingKey: 'conversation:o:held' })),
        ev({ key: 'free', topic: 'conversation-changes', orderingKey: 'conversation:o:free' }),
      ]);
      // A window of 3 rows sees only held-back successors; the free head is in a later window.
      const lane = { ...OPTS, maxScan: 3, topics: { only: ['conversation-changes'] } };
      expect((await repo.claimBatch(lane, 10)).map((r) => r.key)).to.deep.equal(['free']);
    });

    it('of several instances taking batches at once, no event goes to two of them', async () => {
      await appendAll(Array.from({ length: 12 }, (_, i) => ev({ key: `e${i}`, orderingKey: `o${i}` })));
      const batches = await Promise.all(Array.from({ length: 6 }, () => repo.claimBatch(OPTS, 4)));
      const claimed = batches.flat();
      for (let next = await repo.claimBatch(OPTS, 4); next.length > 0; next = await repo.claimBatch(OPTS, 4)) claimed.push(...next);
      const ids = claimed.map((c) => c._id);
      expect(new Set(ids).size).to.equal(ids.length);
      expect(ids.length).to.equal(12);
    });

    it('takes back an abandoned claim, but not a fresh one', async () => {
      const [a] = await appendAll([ev()]);
      await repo.claimNext(OPTS);
      expect(await repo.claimNext(OPTS)).to.equal(null);
      await fx.setRow(a!._id, { claimedAt: new Date(Date.now() - 120_000) });
      expect((await repo.claimNext(OPTS))?._id).to.equal(a!._id);
    });
  });

  describe('delivery outcome', () => {
    it('markPublished records the time and clears the claim and error', async () => {
      const [a] = await appendAll([ev()]);
      await repo.claimNext(OPTS);
      await repo.markFailed(a!._id, { attempts: 1, nextAttemptAt: new Date(Date.now() - 1), lastError: 'boom' });
      await repo.claimNext(OPTS);
      await repo.markPublished(a!._id);
      const [row] = await fx.allRows();
      expect(row!.status).to.equal('published');
      expect(row!.publishedAt).to.be.instanceOf(Date);
      expect(row).to.not.have.property('claimedAt');
      expect(row).to.not.have.property('lastError');
    });

    it('markFailed puts it back to pending with the next attempt later, and it is not claimed until then', async () => {
      const [a] = await appendAll([ev()]);
      await repo.claimNext(OPTS);
      const later = new Date(Date.now() + 3600_000);
      await repo.markFailed(a!._id, { attempts: 2, nextAttemptAt: later, lastError: 'broker down' });
      const [row] = await fx.allRows();
      expect(row).to.include({ status: 'pending', attempts: 2, lastError: 'broker down' });
      expect(row!.nextAttemptAt.getTime()).to.equal(later.getTime());
      expect(row).to.not.have.property('claimedAt');
      expect(await repo.claimNext(OPTS)).to.equal(null);
    });

    it('statusCounts counts every status, zero for none', async () => {
      expect(await repo.statusCounts()).to.deep.equal({ pending: 0, publishing: 0, published: 0, failed: 0 });
      const rows = await appendAll([ev({ orderingKey: 'a' }), ev({ orderingKey: 'b' }), ev({ orderingKey: 'c' }), ev({ orderingKey: 'd' })]);
      await repo.claimNext(OPTS);
      await repo.markPublished(rows[2]!._id);
      await fx.setRow(rows[3]!._id, { status: 'failed' });
      expect(await repo.statusCounts()).to.deep.equal({ pending: 1, publishing: 1, published: 1, failed: 1 });
    });
  });

  (fx.mailLog ? describe : describe.skip)('mail log', () => {
    it('records what was sent, with the cc list and the org', async () => {
      const org = fx.newId();
      await fx.mailLog!.record({
        orgId: org, subject: 'Hello', from: 'noreply@example.com', to: ['a@example.com', 'b@example.com'],
        cc: [], emailTemplateType: 'welcome',
      });
      const rows = await fx.mailLogRows!();
      const row = rows.find((r) => String(r.orgId) === org);
      expect(row).to.include({ subject: 'Hello', from: 'noreply@example.com', emailTemplateType: 'welcome' });
      expect(row?.to).to.deep.equal(['a@example.com', 'b@example.com']);
      expect(row?.cc).to.deep.equal([]);
      expect(row?.createdAt).to.be.instanceOf(Date);
    });

    it('a record without a sender is refused, so the caller can log the failure', async () => {
      let err: unknown;
      try {
        await fx.mailLog!.record({ to: ['a@example.com'], emailTemplateType: 'welcome' } as never);
      } catch (e) {
        err = e;
      }
      expect(err).to.be.instanceOf(Error);
    });

    it('a record without recipients is stored with an empty list', async () => {
      const org = fx.newId();
      await fx.mailLog!.record({ orgId: org, from: 'x@example.com', emailTemplateType: 'welcome' });
      const row = (await fx.mailLogRows!()).find((r) => String(r.orgId) === org);
      expect(row?.to).to.deep.equal([]);
    });
  });
}
