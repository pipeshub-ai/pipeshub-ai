import { expect } from 'chai';
import { DAY_MS } from '../../../../src/libs/janitor/data-retention';
import {
  AttemptLedger,
  emptyState,
  loadState,
  saveState,
  stateFromStored,
} from '../../../../src/libs/services/janitor/state';
import { LEASE_TTL_MS, kvLeaseFactory, leaseKey } from '../../../../src/libs/services/janitor/lease';
import { readJanitorStatus } from '../../../../src/libs/services/janitor/status';
import { FakeKv } from './fake-kv';

describe('janitor state', () => {
  it('round-trips through the store', async () => {
    const kv = new FakeKv();
    const s = { ...emptyState(), cursor: { after: 'x' }, lastRunAt: 5, lastOutcome: 'finished', attempts: { 'org:1': { n: 2, first: 3 } } };
    await saveState(kv, 'fakeTask', s);
    expect(await loadState(kv, 'fakeTask')).to.deep.equal(s);
  });

  it('reads a Python state, even encoded twice, and drops malformed fields', () => {
    const python = { service: 'python', cursor: { beats: 2 }, lastRunAt: 10, lastCounts: { processed: 1, bad: 'x' }, attempts: { a: { n: 1 } } };
    const s = stateFromStored(JSON.stringify(JSON.stringify(python)));
    expect(s.service).to.equal('python');
    expect(s.cursor).to.deep.equal({ beats: 2 });
    expect(s.lastCounts).to.deep.equal({ processed: 1 });
    expect(s.attempts).to.deep.equal({});
  });
});

describe('AttemptLedger', () => {
  const now = 100 * DAY_MS;

  it('blocks an item after 5 failures and clears it on success', () => {
    const entries = {};
    const ledger = new AttemptLedger(entries, now);
    for (let i = 0; i < 4; i += 1) ledger.fail('org:1');
    expect(ledger.blocked('org:1')).to.equal(false);
    ledger.fail('org:1');
    expect(ledger.blocked('org:1')).to.equal(true);
    ledger.ok('org:1');
    expect(ledger.attempts('org:1')).to.equal(0);
  });

  it('retries an item 7 days after its first failure', () => {
    const entries = { 'org:1': { n: 5, first: now - 7 * DAY_MS + 1 } };
    expect(new AttemptLedger(entries, now).blocked('org:1')).to.equal(true);
    const later = new AttemptLedger(entries, now + 1);
    expect(later.blocked('org:1')).to.equal(false);
    expect(entries).to.deep.equal({});
    later.fail('org:1');
    expect(later.attempts('org:1')).to.equal(1);
  });

  it('drops the oldest entries at the cap', () => {
    const entries = { old: { n: 1, first: now - 3 }, mid: { n: 1, first: now - 2 } };
    const ledger = new AttemptLedger(entries, now, { cap: 2 });
    ledger.fail('new');
    expect(Object.keys(entries).sort()).to.deep.equal(['mid', 'new']);
  });
});

describe('janitor lease (key-value compare-and-set)', () => {
  it('is taken over once it lapses, and refresh fails for the old holder', async () => {
    const kv = new FakeKv();
    let now = 1000;
    const lease = kvLeaseFactory(kv, { clock: () => now });
    const a = lease('t', 'a');
    const b = lease('t', 'b');
    expect(await a.tryAcquire()).to.equal(true);
    expect(await a.refresh()).to.equal(true);
    expect(await b.tryAcquire()).to.equal(false);
    now += LEASE_TTL_MS + 1;
    expect(await b.tryAcquire()).to.equal(true);
    expect(await a.refresh()).to.equal(false);
    await a.release();
    expect(kv.json(leaseKey('t'))).to.include({ owner: 'b' });
  });

  it('loses a race on the same stored value', async () => {
    const kv = new FakeKv();
    const lease = kvLeaseFactory(kv, { clock: () => 1 });
    const original = kv.compareAndSet.bind(kv);
    kv.compareAndSet = async (key, expected, next) => {
      kv.data.set(key, JSON.stringify({ owner: 'other', expiresAt: 10 ** 12 }));
      return original(key, expected, next);
    };
    expect(await lease('t', 'a').tryAcquire()).to.equal(false);
  });
});

describe('janitor status', () => {
  it('lists every task state without cursors or attempts', async () => {
    const kv = new FakeKv();
    kv.data.set('/services/janitor/heartbeat/state', JSON.stringify({ service: 'python', lastOutcome: 'finished', lastCounts: { processed: 1 }, cursor: { org: 'o1' }, nextAt: 77, attempts: { 'org:o1': { n: 1, first: 1 } } }));
    kv.data.set('/services/janitor/heartbeat/lease', JSON.stringify({ owner: 'x', expiresAt: 1 }));
    kv.data.set('/services/janitor/ttlSweep/state', JSON.stringify({ service: 'node', dryRun: true, backlog: 4 }));
    const { tasks } = await readJanitorStatus(kv);
    expect(tasks.map((t) => t.name)).to.deep.equal(['heartbeat', 'ttlSweep']);
    expect(tasks[0]).to.deep.include({ service: 'python', lastOutcome: 'finished', lastCounts: { processed: 1, deleted: 0, skipped: 0, failed: 0 } });
    // When the next run may start is shown; the cursor and the attempt ledger, which name orgs and items, are not.
    expect(tasks[0]).to.deep.include({ nextAt: 77 });
    expect(tasks[0]).to.not.have.any.keys('attempts', 'cursor');
    expect(JSON.stringify(tasks)).to.not.include('o1');
    expect(tasks[1]).to.deep.include({ service: 'node', dryRun: true, backlog: 4, nextAt: null });
    expect(tasks[1]).to.not.have.any.keys('cursor');
  });
});
