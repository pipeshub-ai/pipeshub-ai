import 'reflect-metadata';
import { expect } from 'chai';
import { readFileSync } from 'fs';
import { join } from 'path';
import sinon from 'sinon';
import { getCurrentOrgId } from '../../../src/libs/context/orgContext';
import {
  MEMBERSHIP_ENDED,
  ORG_REMOVED,
  clearStrandedSessionEnds,
  replaySessionEnd,
  setHeldRecordGuard,
  orgSessionEndedKey,
  retryStrandedSessionEnds,
  sessionEndedKey,
  setSessionEndedLister,
  setSessionEndedReader,
  setSessionEndedRemover,
  setSessionEndedWriter,
  setSessionEndStoreReady,
  strandedCount,
  unsettledCount,
  refreshReplayRunning,
  REPLAY_STATE_KEY,
  parseReplayState,
  markReplayDone,
  markReplayOff,
  markReplayRunning,
  REPLAY_RUNNING_STALE_MS,
} from '../../../src/libs/utils/session-ended-marker';
import {
  ensureSessionClock,
  sessionNow,
  setSessionClockSource,
} from '../../../src/libs/utils/session-clock';
import { Logger } from '../../../src/libs/services/logger.service';
import { assertNotLogged } from '../../helpers/mock-logger';
import {
  type ReplayDeps,
  announceSessionEndReplay,
  defaultReplayDeps,
  erasedByNow,
  erasedSweepSettled,
  replaySessionEnds,
  replayWindowMs,
  resetSessionEndReplay,
  stopSessionEndReplay,
  withdrawSessionEndReplayAnnouncement,
  startSessionEndReplay,
} from '../../../src/libs/utils/session-end-replay';

// After a restart the session-end records are written again from the rows that hold them: each organisation's rows are read as
// that organisation, and every key is built from that organisation.

const A = 'a'.repeat(24);
const B = 'b'.repeat(24);
const U1 = '1'.repeat(24);
const U2 = '2'.repeat(24);
const HOUR = 3_600_000;
const WINDOW = 24 * HOUR;
const T = 1_700_000_000_000;

interface Seen {
  method: string;
  orgId: string;
  ambient: string | undefined;
  since: number;
  after: string | null;
}

function fakes(
  data: {
    orgs: Array<{ orgId: string; removedAt: Date | null }>;
    activities?: Record<
      string,
      Array<{ userId: string; activityType: string; createdAt: Date }>
    >;
    removed?: Record<string, Array<{ id: string; removedAt: Date }>>;
  },
  seen: Seen[] = [],
): ReplayDeps {
  const page = <R extends object>(
    rows: R[],
    key: (r: R) => string,
    after: string | null,
    limit: number,
  ) => {
    const rest = rows
      .filter((r) => after === null || key(r) > after)
      .sort((x, y) => (key(x) < key(y) ? -1 : 1));
    const out = rest.slice(0, limit);
    return {
      rows: out,
      next: out.length === limit ? key(out[out.length - 1]!) : null,
    };
  };
  return {
    identity: { orgsForSessionEnds: async () => data.orgs },
    activities: {
      listSessionEndingPage: async (orgId, since, after, limit) => {
        seen.push({
          method: 'activities',
          orgId,
          ambient: getCurrentOrgId(),
          since: since.getTime(),
          after,
        });
        return page(
          data.activities?.[orgId] ?? [],
          (r) => r.userId,
          after,
          limit,
        );
      },
    },
    users: {
      listRemovedSincePage: async (orgId, since, after, limit) => {
        seen.push({
          method: 'users',
          orgId,
          ambient: getCurrentOrgId(),
          since: since.getTime(),
          after,
        });
        return page(data.removed?.[orgId] ?? [], (r) => r.id, after, limit);
      },
    },
  };
}

describe('session-end records rewritten at start-up', () => {
  let store: Map<string, string>;
  let writes: Array<[string, { at: number; type: string }]>;

  beforeEach(() => {
    store = new Map();
    writes = [];
    setSessionClockSource(async () => T);
    setSessionEndedReader(async (key) => store.get(key) ?? null);
    setSessionEndedWriter(async (key, value) => {
      store.set(key, value);
      writes.push([key, JSON.parse(value)]);
    });
    resetSessionEndReplay();
  });

  afterEach(() => {
    setSessionEndedWriter();
    setSessionEndedReader();
    setSessionEndedLister();
    setSessionEndedRemover();
    setSessionEndStoreReady();
    setSessionClockSource(async () => Date.now());
    clearStrandedSessionEnds();
    sinon.restore();
  });

  const keys = (): string[] =>
    writes
      .map(([k]) => k)
      .filter((k) => k !== REPLAY_STATE_KEY)
      .sort();
  const state = () => parseReplayState(store.get(REPLAY_STATE_KEY));

  it('keys each record by its own organisation, read as that organisation (two organisations, one person id in both)', async () => {
    const seen: Seen[] = [];
    const deps = fakes(
      {
        orgs: [
          { orgId: A, removedAt: null },
          { orgId: B, removedAt: null },
        ],
        activities: {
          [A]: [
            {
              userId: U1,
              activityType: 'LOGOUT',
              createdAt: new Date(T - HOUR),
            },
          ],
          [B]: [
            {
              userId: U1,
              activityType: 'PASSWORD CHANGED',
              createdAt: new Date(T - 2 * HOUR),
            },
          ],
        },
        removed: { [B]: [{ id: U2, removedAt: new Date(T - 3 * HOUR) }] },
      },
      seen,
    );
    const r = await replaySessionEnds(WINDOW, deps);
    expect(r).to.deep.equal({ complete: true, orgs: 2, records: 3 });
    expect(writes).to.deep.include.members([
      [sessionEndedKey(A, U1), { at: T - HOUR, type: 'LOGOUT' }],
      [sessionEndedKey(B, U1), { at: T - 2 * HOUR, type: 'PASSWORD CHANGED' }],
      [sessionEndedKey(B, U2), { at: T - 3 * HOUR, type: MEMBERSHIP_ENDED }],
    ]);
    expect(writes).to.have.length(3);
    expect(keys().filter((k) => k.includes(`/${A}/`))).to.deep.equal([
      sessionEndedKey(A, U1),
    ]);
    // every read ran as the organisation it asked about, and only that one
    expect(seen).to.not.be.empty;
    for (const s of seen) expect(s.ambient, s.method).to.equal(s.orgId);
    expect(
      seen.filter((s) => s.orgId === A).map((s) => s.method),
    ).to.deep.equal(['activities', 'users']);
  });

  it('reads rows no older than the window', async () => {
    const seen: Seen[] = [];
    await replaySessionEnds(
      WINDOW,
      fakes({ orgs: [{ orgId: A, removedAt: null }] }, seen),
    );
    // the shared clock runs on from the time it was read, so allow the few milliseconds the pass took
    expect(
      seen.every((s) => Math.abs(s.since - (T - WINDOW)) < 5_000),
    ).to.equal(true);
    expect(seen).to.not.be.empty;
  });

  it('writes an organisation that was removed once, and reads none of its members', async () => {
    const seen: Seen[] = [];
    const removedAt = new Date(T - HOUR);
    const r = await replaySessionEnds(
      WINDOW,
      fakes(
        {
          orgs: [{ orgId: A, removedAt }],
          activities: {
            [A]: [
              { userId: U1, activityType: 'LOGOUT', createdAt: new Date(T) },
            ],
          },
        },
        seen,
      ),
    );
    expect(r.complete).to.equal(true);
    expect(writes).to.deep.equal([
      [orgSessionEndedKey(A), { at: removedAt.getTime(), type: ORG_REMOVED }],
    ]);
    expect(seen).to.deep.equal([]);
  });

  it('skips empty, upper-case and malformed ids: no record, no read', async () => {
    const seen: Seen[] = [];
    const bad = ['', 'A'.repeat(24), 'abc', 'g'.repeat(24)];
    const deps = fakes(
      {
        orgs: [
          ...bad.map((orgId) => ({ orgId, removedAt: null })),
          { orgId: A, removedAt: null },
        ],
        activities: {
          [A]: [
            ...bad.map((userId) => ({
              userId,
              activityType: 'LOGOUT',
              createdAt: new Date(T),
            })),
            { userId: U1, activityType: 'LOGOUT', createdAt: new Date(T) },
          ],
        },
        removed: { [A]: bad.map((id) => ({ id, removedAt: new Date(T) })) },
      },
      seen,
    );
    const r = await replaySessionEnds(WINDOW, deps);
    expect(r.complete).to.equal(true);
    expect(keys()).to.deep.equal([sessionEndedKey(A, U1)]);
    expect(new Set(seen.map((s) => s.orgId))).to.deep.equal(new Set([A]));
  });

  it('pages through more people than one page holds', async () => {
    const rows = Array.from({ length: 1200 }, (_, i) => ({
      userId: i.toString(16).padStart(24, '0'),
      activityType: 'LOGOUT',
      createdAt: new Date(T - HOUR),
    }));
    const seen: Seen[] = [];
    const r = await replaySessionEnds(
      WINDOW,
      fakes(
        { orgs: [{ orgId: A, removedAt: null }], activities: { [A]: rows } },
        seen,
      ),
    );
    expect(r).to.deep.equal({ complete: true, orgs: 1, records: 1200 });
    expect(writes).to.have.length(1200);
    expect(seen.filter((s) => s.method === 'activities')).to.have.length(3);
  });

  it('never moves a newer stored record back', async () => {
    store.set(
      sessionEndedKey(A, U1),
      JSON.stringify({ at: T, type: 'LOGOUT' }),
    );
    await replaySessionEnds(
      WINDOW,
      fakes({
        orgs: [{ orgId: A, removedAt: null }],
        activities: {
          [A]: [
            {
              userId: U1,
              activityType: 'ROLE CHANGED',
              createdAt: new Date(T - HOUR),
            },
          ],
        },
        removed: { [A]: [{ id: U2, removedAt: new Date(T - HOUR) }] },
      }),
    );
    expect(JSON.parse(store.get(sessionEndedKey(A, U1))!)).to.deep.equal({
      at: T,
      type: 'LOGOUT',
    });
    expect(keys()).to.deep.equal([sessionEndedKey(A, U2)]);
  });

  it('holds records the store refuses and writes them once it is back', async () => {
    const error = sinon.stub(Logger.prototype, 'error');
    const clock = sinon.useFakeTimers({ toFake: ['setTimeout'] });
    try {
      let up = false;
      setSessionEndedWriter(async (key, value) => {
        if (!up) throw new TypeError('store down');
        store.set(key, value);
        writes.push([key, JSON.parse(value)]);
      });
      const run = replaySessionEnds(
        WINDOW,
        fakes({
          orgs: [{ orgId: A, removedAt: null }],
          activities: {
            [A]: [
              { userId: U1, activityType: 'LOGOUT', createdAt: new Date(T) },
            ],
          },
        }),
      );
      let done = false;
      void run.then(() => (done = true));
      while (!done) await clock.tickAsync(1000);
      expect((await run).complete).to.equal(true);
      expect(strandedCount()).to.equal(1);
      expect(writes).to.deep.equal([]);
      up = true;
      expect(await retryStrandedSessionEnds()).to.equal(0);
      expect(keys()).to.deep.equal([sessionEndedKey(A, U1)]);
    } finally {
      clock.restore();
      error.restore();
    }
  });

  it('stops with an unfinished pass when too many records are held', async () => {
    const error = sinon.stub(Logger.prototype, 'error');
    const clock = sinon.useFakeTimers({ toFake: ['setTimeout'] });
    try {
      setSessionEndedWriter(async () => {
        throw new TypeError('store down');
      });
      const rows = Array.from({ length: 5200 }, (_, i) => ({
        userId: i.toString(16).padStart(24, '0'),
        activityType: 'LOGOUT',
        createdAt: new Date(T),
      }));
      const seen: Seen[] = [];
      const run = replaySessionEnds(
        WINDOW,
        fakes(
          { orgs: [{ orgId: A, removedAt: null }], activities: { [A]: rows } },
          seen,
        ),
      );
      let result: Awaited<typeof run> | undefined;
      void run.then((r) => (result = r));
      while (result === undefined) await clock.tickAsync(1000);
      expect(result.complete).to.equal(false);
      expect(strandedCount()).to.be.greaterThan(5000);
      expect(strandedCount()).to.be.lessThan(5200);
    } finally {
      clock.restore();
      error.restore();
    }
  });

  it('does nothing and reports an unfinished pass while the store is not ready', async () => {
    setSessionEndStoreReady(() => false);
    const seen: Seen[] = [];
    const r = await replaySessionEnds(
      WINDOW,
      fakes({ orgs: [{ orgId: A, removedAt: null }] }, seen),
    );
    expect(r.complete).to.equal(false);
    expect(seen).to.deep.equal([]);
  });

  it('never throws; a failing read is logged with its error type only, and the other organisations still run', async () => {
    const error = sinon.stub(Logger.prototype, 'error');
    const deps = fakes({
      orgs: [
        { orgId: A, removedAt: null },
        { orgId: B, removedAt: null },
      ],
      activities: {
        [B]: [{ userId: U1, activityType: 'LOGOUT', createdAt: new Date(T) }],
      },
    });
    const inner = deps.activities.listSessionEndingPage;
    deps.activities.listSessionEndingPage = async (orgId, ...rest) => {
      if (orgId === A) throw new RangeError(`boom for ${A} user@example.com`);
      return inner(orgId, ...rest);
    };
    const r = await replaySessionEnds(WINDOW, deps);
    expect(r.complete).to.equal(false);
    expect(keys()).to.deep.equal([sessionEndedKey(B, U1)]);
    const line = error
      .getCalls()
      .find((c) => c.args[0] === 'session_end_replay.org_failed');
    expect(line?.args[1]).to.deep.equal({ error_type: 'RangeError' });
    assertNotLogged(
      { error },
      `boom for ${A} user@example.com`,
      'user@example.com',
      A,
    );
    error.restore();

    const failing: ReplayDeps = {
      ...deps,
      identity: {
        orgsForSessionEnds: async () => {
          throw new TypeError('down');
        },
      },
    };
    expect((await replaySessionEnds(WINDOW, failing)).complete).to.equal(false);
  });

  it('is not complete while the shared clock cannot be read', async () => {
    const error = sinon.stub(Logger.prototype, 'error');
    setSessionClockSource(async () => {
      throw new Error('no clock');
    });
    const seen: Seen[] = [];
    const r = await replaySessionEnds(
      WINDOW,
      fakes({ orgs: [{ orgId: A, removedAt: null }] }, seen),
    );
    expect(r.complete).to.equal(false);
    expect(seen).to.deep.equal([]);
    error.restore();
  });

  describe('startSessionEndReplay', () => {
    const useStoreListing = (): string[] => {
      const removed: string[] = [];
      setSessionEndedLister(async (dir) =>
        [...store.keys()].filter((k) => k.startsWith(dir)),
      );
      setSessionEndedRemover(async (key) => {
        removed.push(key);
        store.delete(key);
      });
      return removed;
    };

    it('removes what an earlier process left of an erased organisation, and nothing of another', async () => {
      const removed = useStoreListing();
      // left behind: the earlier process stopped before its cleanup, or every try of it failed
      store.set(sessionEndedKey(B, U1), JSON.stringify({ at: T - HOUR, type: 'LOGOUT' }));
      store.set(orgSessionEndedKey(B), JSON.stringify({ at: T - HOUR, type: ORG_REMOVED }));
      store.set(sessionEndedKey(A, U1), JSON.stringify({ at: T - HOUR, type: 'LOGOUT' }));
      const deps = { ...fakes({ orgs: [] }), erased: async (orgId: string) => orgId === B };
      await startSessionEndReplay({ windowMs: WINDOW, deps });
      await erasedSweepSettled();
      expect(removed.sort()).to.deep.equal([orgSessionEndedKey(B), sessionEndedKey(B, U1)].sort());
      expect(store.has(sessionEndedKey(A, U1))).to.equal(true);
      expect(state()?.state).to.equal('done');
    });

    it('also clears them with the rewrite switched off', async () => {
      useStoreListing();
      store.set(sessionEndedKey(B, U1), JSON.stringify({ at: T - HOUR, type: 'LOGOUT' }));
      const deps = { ...fakes({ orgs: [] }), erased: async (orgId: string) => orgId === B };
      await startSessionEndReplay({ windowMs: 0, deps });
      await erasedSweepSettled();
      expect(store.has(sessionEndedKey(B, U1))).to.equal(false);
    });

    for (const [what, failOnce] of [
      ['listing', 'list'],
      ['erase check', 'check'],
      ['removal', 'remove'],
    ] as const) {
      it(`a clearing whose ${what} fails once is tried again after a rewrite that completed`, async () => {
        const removed = useStoreListing();
        store.set(sessionEndedKey(B, U1), JSON.stringify({ at: T - HOUR, type: 'LOGOUT' }));
        let failed = false;
        const once = (step: typeof failOnce): void => {
          if (step === failOnce && !failed) {
            failed = true;
            throw new Error('store down');
          }
        };
        setSessionEndedLister(async (dir) => {
          once('list');
          return [...store.keys()].filter((k) => k.startsWith(dir));
        });
        setSessionEndedRemover(async (key) => {
          once('remove');
          removed.push(key);
          store.delete(key);
        });
        sinon.stub(Logger.prototype, 'warn');
        const deps = {
          ...fakes({ orgs: [{ orgId: A, removedAt: null }] }),
          erased: async (orgId: string) => {
            once('check');
            return orgId === B;
          },
        };
        await startSessionEndReplay({ windowMs: WINDOW, deps, delaysMs: [1] });
        expect(state()?.state, 'the rewrite completed on its first pass').to.equal('done');
        await erasedSweepSettled();
        expect(failed).to.equal(true);
        expect(store.has(sessionEndedKey(B, U1))).to.equal(false);
        expect(removed).to.deep.equal([sessionEndedKey(B, U1)]);
      });
    }

    it('the clearing starts when the store is not ready in time, and runs once it is', async () => {
      useStoreListing();
      store.set(sessionEndedKey(B, U1), JSON.stringify({ at: T - HOUR, type: 'LOGOUT' }));
      let up = false;
      setSessionEndStoreReady(() => up);
      setSessionEndedLister(async (dir) => {
        if (!up) throw new Error('store down');
        return [...store.keys()].filter((k) => k.startsWith(dir));
      });
      const error = sinon.stub(Logger.prototype, 'error');
      sinon.stub(Logger.prototype, 'warn');
      const deps = { ...fakes({ orgs: [] }), erased: async (orgId: string) => orgId === B };
      await startSessionEndReplay({ windowMs: WINDOW, deps, pollMs: 1, storeWaitMs: 20, delaysMs: [5] });
      expect(error.getCalls().some((c) => c.args[0] === 'session_end_replay.gave_up'), 'the rewrite gave up').to.equal(true);
      expect(store.has(sessionEndedKey(B, U1))).to.equal(true);
      up = true;
      await erasedSweepSettled();
      expect(store.has(sessionEndedKey(B, U1))).to.equal(false);
    });

    for (const windowMs of [WINDOW, 0]) {
      it(`the clearing runs when the start-up's announcement keeps failing (rewrite ${windowMs === 0 ? 'off' : 'on'})`, async () => {
        useStoreListing();
        store.set(sessionEndedKey(B, U1), JSON.stringify({ at: T - HOUR, type: 'LOGOUT' }));
        setSessionEndedWriter(async (key, value) => {
          if (key === REPLAY_STATE_KEY) throw new Error('store down');
          store.set(key, value);
        });
        const error = sinon.stub(Logger.prototype, 'error');
        const deps = { ...fakes({ orgs: [] }), erased: async (orgId: string) => orgId === B };
        await startSessionEndReplay({ windowMs, deps, delaysMs: [1] });
        await erasedSweepSettled();
        expect(store.has(REPLAY_STATE_KEY), 'nothing was announced').to.equal(false);
        if (windowMs !== 0)
          expect(error.getCalls().some((c) => c.args[0] === 'session_end_replay.gave_up')).to.equal(true);
        expect(store.has(sessionEndedKey(B, U1))).to.equal(false);
      });
    }

    it('with the rewrite switched off, a clearing that fails is still tried again', async () => {
      useStoreListing();
      store.set(sessionEndedKey(B, U1), JSON.stringify({ at: T - HOUR, type: 'LOGOUT' }));
      let listings = 0;
      setSessionEndedLister(async (dir) => {
        if (++listings === 1) throw new Error('store down');
        return [...store.keys()].filter((k) => k.startsWith(dir));
      });
      sinon.stub(Logger.prototype, 'warn');
      const deps = { ...fakes({ orgs: [] }), erased: async (orgId: string) => orgId === B };
      await startSessionEndReplay({ windowMs: 0, deps, delaysMs: [1] });
      await erasedSweepSettled();
      expect(listings).to.equal(2);
      expect(store.has(sessionEndedKey(B, U1))).to.equal(false);
    });

    it('a clearing that fails does not hold up the rewrite, and is tried again on the next try of the start-up', async () => {
      const removed = useStoreListing();
      store.set(sessionEndedKey(B, U1), JSON.stringify({ at: T - HOUR, type: 'LOGOUT' }));
      let listings = 0;
      setSessionEndedLister(async (dir) => {
        if (++listings === 1) throw new Error('store down');
        return [...store.keys()].filter((k) => k.startsWith(dir));
      });
      const warn = sinon.stub(Logger.prototype, 'warn');
      // the first pass fails too, so the start-up runs a second time
      const deps = { ...fakes({ orgs: [{ orgId: A, removedAt: null }] }), erased: async (orgId: string) => orgId === B };
      const original = deps.identity.orgsForSessionEnds;
      let passes = 0;
      deps.identity.orgsForSessionEnds = async (s) => {
        if (++passes === 1) throw new TypeError('down');
        return original(s);
      };
      sinon.stub(Logger.prototype, 'error');
      await startSessionEndReplay({ windowMs: WINDOW, deps, delaysMs: [1] });
      await erasedSweepSettled();
      expect(warn.getCalls().some((c) => c.args[0] === 'session_end_replay.erased_sweep_failed')).to.equal(true);
      expect(removed).to.deep.equal([sessionEndedKey(B, U1)]);
      expect(listings).to.equal(2);
      expect(state()?.state).to.equal('done');
    });

    it('runs once per process', async () => {
      const seen: Seen[] = [];
      const deps = fakes({ orgs: [{ orgId: A, removedAt: null }] }, seen);
      await startSessionEndReplay({ windowMs: WINDOW, deps });
      const first = seen.length;
      expect(first).to.be.greaterThan(0);
      await startSessionEndReplay({ windowMs: WINDOW, deps });
      expect(seen).to.have.length(first);
    });

    it('gives up after waiting for a store that is not ready, reading nothing, and never rejects', async () => {
      const error = sinon.stub(Logger.prototype, 'error');
      let calls = 0;
      const deps = fakes({ orgs: [{ orgId: A, removedAt: null }] });
      const original = deps.identity.orgsForSessionEnds;
      deps.identity.orgsForSessionEnds = async (s) => {
        calls++;
        return original(s);
      };
      setSessionEndStoreReady(() => false);
      await startSessionEndReplay({
        windowMs: WINDOW,
        deps,
        pollMs: 1,
        storeWaitMs: 20,
      });
      expect(calls).to.equal(0);
      expect(
        error
          .getCalls()
          .some((c) => c.args[0] === 'session_end_replay.gave_up'),
      ).to.equal(true);
      expect(store.has(REPLAY_STATE_KEY)).to.equal(false);
      error.restore();
    });

    it('runs the pass again after each wait: three passes for two delays, then gives up', async () => {
      const error = sinon.stub(Logger.prototype, 'error');
      let calls = 0;
      const deps = fakes({ orgs: [] });
      deps.identity.orgsForSessionEnds = async () => {
        calls++;
        throw new TypeError('down');
      };
      await startSessionEndReplay({ windowMs: WINDOW, deps, delaysMs: [1, 1] });
      expect(calls).to.equal(3);
      expect(
        error
          .getCalls()
          .filter((c) => c.args[0] === 'session_end_replay.gave_up'),
      ).to.have.length(1);
      error.restore();
    });

    it('stops repeating once a pass completes', async () => {
      const info = sinon.stub(Logger.prototype, 'info');
      const error = sinon.stub(Logger.prototype, 'error');
      let calls = 0;
      const deps = fakes({
        orgs: [{ orgId: A, removedAt: null }],
        activities: {
          [A]: [{ userId: U1, activityType: 'LOGOUT', createdAt: new Date(T) }],
        },
      });
      const inner = deps.identity.orgsForSessionEnds;
      deps.identity.orgsForSessionEnds = async (since) => {
        calls++;
        if (calls === 1) throw new TypeError('down');
        return inner(since);
      };
      await startSessionEndReplay({
        windowMs: WINDOW,
        deps,
        delaysMs: [1, 1, 1],
      });
      expect(calls).to.equal(2);
      expect(keys()).to.deep.equal([sessionEndedKey(A, U1)]);
      expect(
        info.getCalls().some((c) => c.args[0] === 'session_end_replay.done'),
      ).to.equal(true);
      info.restore();
      error.restore();
    });

    it('says once, without ids, when the window is shorter than a session can live', async () => {
      const warn = sinon.stub(Logger.prototype, 'warn');
      const old = process.env.REFRESH_TOKEN_EXPIRY;
      try {
        process.env.REFRESH_TOKEN_EXPIRY = '5000h';
        await startSessionEndReplay({ deps: fakes({ orgs: [] }) });
        const lines = warn
          .getCalls()
          .filter(
            (c) =>
              c.args[0] ===
              'session_end_replay.window_shorter_than_session_lifetime',
          );
        expect(lines).to.have.length(1);
        expect(lines[0]!.args[1]).to.deep.equal({
          window_hours: 2160,
          lifetime_hours: 5000,
        });
        warn.resetHistory();
        resetSessionEndReplay();
        process.env.REFRESH_TOKEN_EXPIRY = '720h';
        await startSessionEndReplay({ deps: fakes({ orgs: [] }) });
        expect(
          warn
            .getCalls()
            .filter(
              (c) =>
                c.args[0] ===
                'session_end_replay.window_shorter_than_session_lifetime',
            ),
        ).to.have.length(0);
      } finally {
        if (old === undefined) delete process.env.REFRESH_TOKEN_EXPIRY;
        else process.env.REFRESH_TOKEN_EXPIRY = old;
        warn.restore();
      }
    });

    it('logs when it gives up, without ids', async () => {
      const error = sinon.stub(Logger.prototype, 'error');
      const deps = fakes({ orgs: [] });
      deps.identity.orgsForSessionEnds = async () => {
        throw new TypeError('down');
      };
      await startSessionEndReplay({ windowMs: WINDOW, deps, delaysMs: [] });
      expect(
        error
          .getCalls()
          .some((c) => c.args[0] === 'session_end_replay.gave_up'),
      ).to.equal(true);
      error.restore();
    });

    it('is started from start() without being awaited, so start-up never waits for it', () => {
      const source = readFileSync(
        join(__dirname, '../../../src/app.ts'),
        'utf8',
      );
      expect(source).to.contain('this.sessionEndReplay = startSessionEndReplay()');
      expect(source).to.not.match(/await\s+startSessionEndReplay/);
    });

    it('does nothing when switched off', async () => {
      const seen: Seen[] = [];
      await startSessionEndReplay({
        windowMs: 0,
        deps: fakes({ orgs: [{ orgId: A, removedAt: null }] }, seen),
      });
      expect(seen).to.deep.equal([]);
      expect(keys()).to.deep.equal([]);
    });
  });

  describe('the state the Python services read before they reuse Node answers', () => {
    const orgsDeps = (): ReplayDeps =>
      fakes({ orgs: [{ orgId: A, removedAt: null }] });

    it('writes running before the server listens, and a stored running is a state with a time and the process', async () => {
      await announceSessionEndReplay({ windowMs: WINDOW });
      const s = state();
      expect(s?.state).to.equal('running');
      expect(s?.at).to.be.a('number');
      expect(s?.instance).to.match(/^[0-9a-f]{16}$/);
      expect(REPLAY_STATE_KEY).to.equal(
        '/services/platform/sessionEnded/_replay',
      );
    });

    it('is called, and awaited, before the server listens in start()', () => {
      const source = readFileSync(
        join(__dirname, '../../../src/app.ts'),
        'utf8',
      );
      const announce = source.indexOf('await announceSessionEndReplay()');
      expect(announce).to.be.greaterThan(-1);
      expect(announce).to.be.lessThan(source.indexOf('this.server.listen('));
    });

    it('waits no longer than its bound for a store that does not answer, and never throws', async () => {
      const clock = sinon.useFakeTimers({
        toFake: ['setTimeout', 'clearTimeout'],
      });
      try {
        setSessionEndedReader(() => new Promise(() => undefined));
        let settled = false;
        const announcing = announceSessionEndReplay({
          windowMs: WINDOW,
          timeoutMs: 30,
        }).then(() => {
          settled = true;
        });
        await clock.tickAsync(29);
        expect(settled, 'still waiting before its bound').to.equal(false);
        await clock.tickAsync(1);
        await announcing;
        expect(settled).to.equal(true);
      } finally {
        clock.restore();
      }
    });

    it('logs the error type only when the write fails, and lets start-up go on', async () => {
      const error = sinon.stub(Logger.prototype, 'error');
      setSessionEndedReader(async () => {
        throw new RangeError('store said secret@example.com');
      });
      await announceSessionEndReplay({ windowMs: WINDOW });
      const line = error
        .getCalls()
        .find((c) => c.args[0] === 'session_end_replay.announce_failed');
      expect(line?.args[1]).to.deep.equal({ error_type: 'RangeError' });
      assertNotLogged(
        { error },
        'secret@example.com',
        'store said secret@example.com',
      );
      error.restore();
    });

    it('writes done after a completed pass, over its own running', async () => {
      await announceSessionEndReplay({ windowMs: WINDOW });
      const running = state()!;
      await startSessionEndReplay({ windowMs: WINDOW, deps: orgsDeps() });
      const done = state()!;
      expect(done.state).to.equal('done');
      expect(done.instance).to.equal(running.instance);
      expect(
        writes
          .filter(([k]) => k === REPLAY_STATE_KEY)
          .map(([, v]) => (v as unknown as { state: string }).state),
      ).to.deep.equal(['running', 'done']);
    });

    it('writes running itself when the announcement before listening did not land, then done', async () => {
      await startSessionEndReplay({ windowMs: WINDOW, deps: orgsDeps() });
      expect(
        writes
          .filter(([k]) => k === REPLAY_STATE_KEY)
          .map(([, v]) => (v as unknown as { state: string }).state),
      ).to.deep.equal(['running', 'done']);
    });

    it('leaves running in place when the pass did not complete', async () => {
      const deps = orgsDeps();
      deps.identity.orgsForSessionEnds = async () => {
        throw new TypeError('down');
      };
      const error = sinon.stub(Logger.prototype, 'error');
      await startSessionEndReplay({ windowMs: WINDOW, deps, delaysMs: [1] });
      error.restore();
      expect(state()?.state).to.equal('running');
    });

    it('writes done at start when the rewrite is switched off and nothing is stored', async () => {
      await announceSessionEndReplay({ windowMs: 0 });
      expect(state()?.state).to.equal('done');
      resetSessionEndReplay();
      store.delete(REPLAY_STATE_KEY);
      await startSessionEndReplay({ windowMs: 0, deps: orgsDeps() });
      expect(state()?.state).to.equal('done');
    });

    it('does not write done over a running when the rewrite is switched off', async () => {
      const running = { state: 'running', at: T - 1_000, instance: 'other' };
      store.set(REPLAY_STATE_KEY, JSON.stringify(running));
      await announceSessionEndReplay({ windowMs: 0 });
      resetSessionEndReplay();
      await startSessionEndReplay({ windowMs: 0, deps: orgsDeps() });
      expect(JSON.parse(store.get(REPLAY_STATE_KEY)!)).to.deep.equal(running);
      expect(await markReplayOff('me')).to.equal(false);
      store.set(REPLAY_STATE_KEY, 'not json');
      expect(await markReplayOff('me')).to.equal(true);
    });

    it('writes running within a poll of the store coming back, before any pass', async () => {
      let up = false;
      setSessionEndStoreReady(() => up);
      const run = startSessionEndReplay({
        windowMs: WINDOW,
        deps: orgsDeps(),
        pollMs: 1,
        storeWaitMs: 5_000,
      });
      await new Promise((r) => setTimeout(r, 30));
      expect(store.has(REPLAY_STATE_KEY)).to.equal(false);
      up = true;
      await run;
      expect(
        writes
          .filter(([k]) => k === REPLAY_STATE_KEY)
          .map(([, v]) => (v as unknown as { state: string }).state),
      ).to.deep.equal(['running', 'done']);
      expect(writes[0]![0]).to.equal(REPLAY_STATE_KEY);
    });

    it('retries only the done write when it fails, without running the pass again', async () => {
      const error = sinon.stub(Logger.prototype, 'error');
      let passes = 0;
      const deps = orgsDeps();
      const inner = deps.identity.orgsForSessionEnds;
      deps.identity.orgsForSessionEnds = async (s) => {
        passes++;
        return inner(s);
      };
      let failDone = 1;
      setSessionEndedWriter(async (key, value) => {
        if (
          key === REPLAY_STATE_KEY &&
          JSON.parse(value).state === 'done' &&
          failDone-- > 0
        )
          throw new TypeError('down');
        store.set(key, value);
        writes.push([key, JSON.parse(value)]);
      });
      await startSessionEndReplay({ windowMs: WINDOW, deps, delaysMs: [1, 1] });
      error.restore();
      expect(passes).to.equal(1);
      expect(state()?.state).to.equal('done');
    });

    it('does not write done while a record is held, and writes it once the held record is written', async () => {
      let up = false;
      setSessionEndedWriter(async (key, value) => {
        if (key !== REPLAY_STATE_KEY && !up) throw new TypeError('down');
        store.set(key, value);
        writes.push([key, JSON.parse(value)]);
        return true;
      });
      const error = sinon.stub(Logger.prototype, 'error');
      const deps = fakes({
        orgs: [{ orgId: A, removedAt: null }],
        activities: {
          [A]: [
            {
              userId: U1,
              activityType: 'LOGOUT',
              createdAt: new Date(T - 1_000),
            },
          ],
        },
      });
      const run = startSessionEndReplay({
        windowMs: WINDOW,
        deps,
        pollMs: 5,
        doneWaitMs: 20_000,
      });
      const waitFor = async (what: () => boolean): Promise<void> => {
        for (let i = 0; i < 1_000 && !what(); i++)
          await new Promise((r) => setTimeout(r, 5));
      };
      await waitFor(() => strandedCount() > 0);
      expect(strandedCount()).to.equal(1);
      await new Promise((r) => setTimeout(r, 60));
      expect(state()?.state, 'a held record: not done').to.equal('running');
      up = true;
      await retryStrandedSessionEnds();
      await run;
      error.restore();
      expect(strandedCount()).to.equal(0);
      expect(keys()).to.deep.equal([sessionEndedKey(A, U1)]);
      expect(state()?.state).to.equal('done');
    });

    it('does not write done while a held record is being retried and not yet stored', async () => {
      let mode: 'down' | 'gate' | 'up' = 'down';
      let release: () => void = () => undefined;
      setSessionEndedWriter(async (key, value) => {
        if (key !== REPLAY_STATE_KEY) {
          if (mode === 'down') throw new TypeError('down');
          if (mode === 'gate') {
            await new Promise<void>((resolve) => {
              release = resolve;
            });
          }
        }
        store.set(key, value);
        writes.push([key, JSON.parse(value)]);
        return true;
      });
      const error = sinon.stub(Logger.prototype, 'error');
      const deps = fakes({
        orgs: [{ orgId: A, removedAt: null }],
        activities: {
          [A]: [
            {
              userId: U1,
              activityType: 'LOGOUT',
              createdAt: new Date(T - 1_000),
            },
          ],
        },
      });
      const run = startSessionEndReplay({
        windowMs: WINDOW,
        deps,
        pollMs: 5,
        doneWaitMs: 20_000,
      });
      const waitFor = async (what: () => boolean): Promise<void> => {
        for (let i = 0; i < 1_000 && !what(); i++)
          await new Promise((r) => setTimeout(r, 5));
      };
      await waitFor(() => strandedCount() > 0);
      mode = 'gate';
      const retry = retryStrandedSessionEnds();
      await waitFor(() => mode === 'gate' && unsettledCount() > 0);
      await new Promise((r) => setTimeout(r, 80));
      expect(
        unsettledCount(),
        'still held while its write is under way',
      ).to.equal(1);
      expect(keys()).to.deep.equal([]);
      expect(state()?.state, 'not done before the record is stored').to.equal(
        'running',
      );
      mode = 'up';
      release();
      await retry;
      await run;
      error.restore();
      expect(unsettledCount()).to.equal(0);
      expect(keys()).to.deep.equal([sessionEndedKey(A, U1)]);
      expect(state()?.state).to.equal('done');
    });

    it('renews its own running while a pass lasts, and only its own', async () => {
      let tick = T;
      setSessionClockSource(async () => (tick += 1_000));
      setSessionEndedWriter(async (key, value, expected) => {
        if (key !== REPLAY_STATE_KEY) throw new TypeError('down');
        if ((store.get(key) ?? null) !== expected) return false;
        store.set(key, value);
        return true;
      });
      const error = sinon.stub(Logger.prototype, 'error');
      const deps = fakes({
        orgs: [{ orgId: A, removedAt: null }],
        activities: {
          [A]: [
            {
              userId: U1,
              activityType: 'LOGOUT',
              createdAt: new Date(T - 1_000),
            },
          ],
        },
      });
      const run = startSessionEndReplay({
        windowMs: WINDOW,
        deps,
        pollMs: 5,
        refreshMs: 10,
        delaysMs: [],
        doneWaitMs: 400,
        recheckMs: 5,
      });
      const waitFor = async (what: () => boolean): Promise<void> => {
        for (let i = 0; i < 1_000 && !what(); i++)
          await new Promise((r) => setTimeout(r, 5));
      };
      await waitFor(() => state()?.state === 'running');
      const first = state()!;
      await waitFor(() => (state()?.at ?? 0) > first.at + 3_000);
      expect(state()?.state).to.equal('running');
      expect(state()?.instance).to.equal(first.instance);
      expect(state()!.at).to.be.greaterThan(first.at);
      await run;
      error.restore();
      clearStrandedSessionEnds();
      store.set(
        REPLAY_STATE_KEY,
        JSON.stringify({ state: 'running', at: 1, instance: 'other' }),
      );
      expect(await refreshReplayRunning(first.instance)).to.equal(false);
      store.set(
        REPLAY_STATE_KEY,
        JSON.stringify({ state: 'done', at: 1, instance: first.instance }),
      );
      expect(await refreshReplayRunning(first.instance)).to.equal(false);
    });

    it('leaves no timer of the replay once it is stopped, whether it waits for the store or for held records', async () => {
      const clock = sinon.useFakeTimers({
        toFake: ['setTimeout', 'setInterval', 'clearTimeout', 'clearInterval'],
      });
      try {
        // the store never becomes ready: the run polls
        setSessionEndStoreReady(() => false);
        const waiting = startSessionEndReplay({
          windowMs: WINDOW,
          deps: orgsDeps(),
          pollMs: 1_000,
          storeWaitMs: 3_600_000,
        });
        await clock.tickAsync(3_000);
        expect(
          clock.countTimers(),
          'the store poll is waiting',
        ).to.be.greaterThan(0);
        stopSessionEndReplay();
        await waiting;
        expect(clock.countTimers()).to.equal(0);
        await clock.tickAsync(120_000);
        expect(clock.countTimers()).to.equal(0);

        // a pass is running with a held record: the renewal timer, the poll and the retry timer exist
        resetSessionEndReplay();
        setSessionEndStoreReady(() => true);
        setSessionEndedReader(async (k) => store.get(k) ?? null);
        setSessionEndedWriter(async (k, v) => {
          if (k !== REPLAY_STATE_KEY) throw new TypeError('down');
          store.set(k, v);
          return true;
        });
        const holding = startSessionEndReplay({
          windowMs: WINDOW,
          deps: fakes({
            orgs: [{ orgId: A, removedAt: null }],
            activities: {
              [A]: [
                {
                  userId: U1,
                  activityType: 'LOGOUT',
                  createdAt: new Date(T - 1_000),
                },
              ],
            },
          }),
          pollMs: 1_000,
          refreshMs: 60_000,
        });
        await clock.tickAsync(5_000);
        expect(strandedCount()).to.equal(1);
        expect(
          clock.countTimers(),
          'renewal, poll and retry timers',
        ).to.be.greaterThan(1);
        stopSessionEndReplay();
        await holding;
        expect(clock.countTimers()).to.equal(0);
        await clock.tickAsync(600_000);
        expect(clock.countTimers()).to.equal(0);
      } finally {
        clock.restore();
      }
    });

    it('does not write the record of a removed organisation that has been erased since the list was read', async () => {
      store.clear();
      writes.length = 0;
      const deps = {
        ...fakes({ orgs: [{ orgId: A, removedAt: new Date(T - 1_000) }] }),
        erased: async () => true,
      };
      const result = await replaySessionEnds(WINDOW, deps);
      expect(result.complete).to.equal(true);
      expect(keys()).to.deep.equal([]);
      const live = {
        ...fakes({ orgs: [{ orgId: A, removedAt: new Date(T - 1_000) }] }),
        erased: async () => false,
      };
      writes.length = 0;
      await replaySessionEnds(WINDOW, live);
      expect(keys()).to.deep.equal([orgSessionEndedKey(A)]);
      store.clear();
      writes.length = 0;
      const failing = {
        ...fakes({ orgs: [{ orgId: A, removedAt: new Date(T - 1_000) }] }),
        erased: async (): Promise<boolean> => {
          throw new TypeError('store down');
        },
      };
      const error = sinon.stub(Logger.prototype, 'error');
      const failed = await replaySessionEnds(WINDOW, failing);
      error.restore();
      expect(failed.complete, 'unknown: not written, pass run again').to.equal(
        false,
      );
      expect(keys()).to.deep.equal([]);
    });

    it('reads the erase state of a removed organisation by default', () => {
      expect(defaultReplayDeps().erased).to.equal(erasedByNow);
    });

    it('a late announcement waits for the one under way and never puts running over a done', async () => {
      let release: () => void = () => undefined;
      let slow = true;
      const stored = new Map<string, string>();
      setSessionEndedReader(async (k) => stored.get(k) ?? null);
      setSessionEndedWriter(async (k, v, expected) => {
        if (slow) {
          slow = false;
          await new Promise<void>((resolve) => {
            release = resolve;
          });
        }
        if ((stored.get(k) ?? null) !== expected) return false;
        stored.set(k, v);
        return true;
      });
      const before = announceSessionEndReplay({
        windowMs: WINDOW,
        timeoutMs: 20,
      });
      await before; // returned at its bound; the write is still under way
      const run = startSessionEndReplay({
        windowMs: WINDOW,
        deps: orgsDeps(),
        pollMs: 5,
        recheckMs: 5,
      });
      await new Promise((r) => setTimeout(r, 40));
      expect(
        stored.has(REPLAY_STATE_KEY),
        'nothing written while the first write is under way',
      ).to.equal(false);
      release();
      await run;
      expect(parseReplayState(stored.get(REPLAY_STATE_KEY))?.state).to.equal(
        'done',
      );
    });

    it('puts the earlier state back when the start fails, only while the stored state is still its own', async () => {
      const earlier = JSON.stringify({
        state: 'done',
        at: T - 1_000,
        instance: 'other',
      });
      setSessionEndedReader(async (k) => store.get(k) ?? null);
      setSessionEndedWriter(async (k, v, expected) => {
        if ((store.get(k) ?? null) !== expected) return false;
        store.set(k, v);
        return true;
      });
      store.set(REPLAY_STATE_KEY, earlier);
      await announceSessionEndReplay({ windowMs: WINDOW });
      expect(state()?.state).to.equal('running');
      await withdrawSessionEndReplayAnnouncement();
      expect(store.get(REPLAY_STATE_KEY)).to.equal(earlier);

      // a later start replaced it: left alone
      resetSessionEndReplay();
      await announceSessionEndReplay({ windowMs: WINDOW });
      const later = JSON.stringify({
        state: 'running',
        at: T + 60_000,
        instance: 'later',
      });
      store.set(REPLAY_STATE_KEY, later);
      await withdrawSessionEndReplayAnnouncement();
      expect(store.get(REPLAY_STATE_KEY)).to.equal(later);
    });

    it('does not wait longer than its bound to put the earlier state back when the store does not answer', async () => {
      const clock = sinon.useFakeTimers({
        toFake: ['setTimeout', 'clearTimeout'],
      });
      try {
        setSessionEndedReader(async (k) => store.get(k) ?? null);
        setSessionEndedWriter(async (k, v, expected) => {
          if ((store.get(k) ?? null) !== expected) return false;
          store.set(k, v);
          return true;
        });
        store.set(
          REPLAY_STATE_KEY,
          JSON.stringify({ state: 'done', at: T - 1_000, instance: 'other' }),
        );
        await announceSessionEndReplay({ windowMs: WINDOW });
        setSessionEndedReader(() => new Promise(() => undefined));
        let settled = false;
        const withdrawing = withdrawSessionEndReplayAnnouncement(50).then(
          () => {
            settled = true;
          },
        );
        await clock.tickAsync(49);
        expect(settled).to.equal(false);
        await clock.tickAsync(1);
        await withdrawing;
        expect(settled).to.equal(true);
      } finally {
        clock.restore();
      }
    });

    it('forgets the guard for held records when it is stopped or reset', async () => {
      for (const end of [stopSessionEndReplay, resetSessionEndReplay]) {
        let asked = 0;
        setHeldRecordGuard(async () => {
          asked++;
          return false;
        });
        end();
        resetSessionEndReplay();
        let up = false;
        setSessionEndedReader(async () => {
          if (!up) throw new Error('down');
          return null;
        });
        setSessionEndedWriter(async () => {
          if (!up) throw new Error('down');
          return true;
        });
        const error = sinon.stub(Logger.prototype, 'error');
        await replaySessionEnd(sessionEndedKey(A, U1), T, 'LOGOUT');
        error.restore();
        up = true;
        expect(await retryStrandedSessionEnds()).to.equal(0);
        expect(asked).to.equal(0);
      }
    });

    it('asks for no further page when stopped during the last write of a page', async () => {
      let pages = 0;
      const base = fakes({
        orgs: [{ orgId: A, removedAt: null }],
        activities: {
          [A]: [
            {
              userId: U1,
              activityType: 'LOGOUT',
              createdAt: new Date(T - 1_000),
            },
          ],
        },
      });
      const deps: ReplayDeps = {
        ...base,
        activities: {
          listSessionEndingPage: async (...args) => {
            pages++;
            const page = await base.activities.listSessionEndingPage(...args);
            return {
              ...page,
              next:
                page.rows.length > 0
                  ? (page.rows[page.rows.length - 1]?.userId ?? null)
                  : null,
            };
          },
        },
      };
      setSessionEndedReader(async (k) => store.get(k) ?? null);
      setSessionEndedWriter(async (k, v) => {
        stopSessionEndReplay(); // the shutdown arrives while the last chunk is written
        store.set(k, v);
        return true;
      });
      const result = await replaySessionEnds(WINDOW, deps);
      expect(result.complete).to.equal(false);
      expect(pages).to.equal(1);
    });

    it('starts no further page or write once it is stopped while a page is being read', async () => {
      let release: () => void = () => undefined;
      let pages = 0;
      const base = fakes({
        orgs: [{ orgId: A, removedAt: null }],
        activities: {
          [A]: [
            {
              userId: U1,
              activityType: 'LOGOUT',
              createdAt: new Date(T - 1_000),
            },
          ],
        },
      });
      const deps: ReplayDeps = {
        ...base,
        activities: {
          listSessionEndingPage: async (...args) => {
            pages++;
            await new Promise<void>((resolve) => {
              release = resolve;
            });
            return base.activities.listSessionEndingPage(...args);
          },
        },
      };
      const pass = replaySessionEnds(WINDOW, deps);
      for (let i = 0; i < 200 && pages === 0; i++)
        await new Promise((r) => setTimeout(r, 5));
      stopSessionEndReplay();
      release();
      const result = await pass;
      expect(result.complete).to.equal(false);
      expect(pages).to.equal(1);
      expect(keys()).to.deep.equal([]);
    });

    it('writes no renewal once the run has finished or given up', async () => {
      let tick = T;
      setSessionClockSource(async () => (tick += 1_000));
      const stateWrites: unknown[] = [];
      setSessionEndedWriter(async (key, value, expected) => {
        if (key !== REPLAY_STATE_KEY) throw new TypeError('down');
        if ((store.get(key) ?? null) !== expected) return false;
        store.set(key, value);
        stateWrites.push(JSON.parse(value));
        return true;
      });
      const error = sinon.stub(Logger.prototype, 'error');
      const deps = fakes({
        orgs: [{ orgId: A, removedAt: null }],
        activities: {
          [A]: [
            {
              userId: U1,
              activityType: 'LOGOUT',
              createdAt: new Date(T - 1_000),
            },
          ],
        },
      });
      await startSessionEndReplay({
        windowMs: WINDOW,
        deps,
        pollMs: 5,
        refreshMs: 10,
        delaysMs: [],
        doneWaitMs: 60,
        recheckMs: 5,
      });
      error.restore();
      clearStrandedSessionEnds();
      const after = stateWrites.length;
      const last = state();
      await new Promise((r) => setTimeout(r, 120));
      expect(
        stateWrites.length,
        'nothing written after the run ended',
      ).to.equal(after);
      expect(state()).to.deep.equal(last);
    });

    it('gives up leaving a later running in place when it does not finish in time', async () => {
      const error = sinon.stub(Logger.prototype, 'error');
      store.set(
        REPLAY_STATE_KEY,
        JSON.stringify({
          state: 'running',
          at: Date.now() + 3_600_000,
          instance: 'later',
        }),
      );
      await startSessionEndReplay({
        windowMs: WINDOW,
        deps: orgsDeps(),
        delaysMs: [],
        doneWaitMs: 40,
        recheckMs: 5,
        pollMs: 5,
      });
      expect(state()?.instance).to.equal('later');
      expect(
        error
          .getCalls()
          .some((c) => c.args[0] === 'session_end_replay.gave_up'),
      ).to.equal(true);
      error.restore();
    });

    describe('compare rules', () => {
      const set = (v: object): void => {
        store.set(REPLAY_STATE_KEY, JSON.stringify(v));
      };
      it('a done replaces a running written before the pass began, by any process', async () => {
        set({ state: 'running', at: T - 5_000, instance: 'someone-else' });
        expect(await markReplayDone('me', T)).to.equal('written');
        expect(state()?.state).to.equal('done');
      });
      it('a done leaves a running written after the pass began', async () => {
        set({ state: 'running', at: T + 5_000, instance: 'later' });
        expect(await markReplayDone('me', T)).to.equal('later-running');
        expect(state()?.state).to.equal('running');
        expect(state()?.instance).to.equal('later');
      });
      it('a done is not written over a done', async () => {
        set({ state: 'done', at: T - 1, instance: 'x' });
        expect(await markReplayDone('me', T)).to.equal('already-done');
        expect(state()?.instance).to.equal('x');
      });
      it('a done is written when nothing, or something unreadable, is stored', async () => {
        expect(await markReplayDone('me', T)).to.equal('written');
        store.set(REPLAY_STATE_KEY, 'not json');
        expect(await markReplayDone('me', T)).to.equal('written');
        expect(state()?.state).to.equal('done');
      });
      it('a done leaves a running written after the pass began by an instance with a quicker clock reading', async () => {
        const t0 = Date.now();
        setSessionClockSource(async () => {
          await new Promise((resolve) => setTimeout(resolve, 400));
          return Date.now(); // a store that answers late
        });
        await ensureSessionClock();
        const passStart = sessionNow();
        setSessionClockSource(async () => Date.now());
        await markReplayRunning('later');
        expect(await markReplayDone('me', passStart)).to.equal('later-running');
        expect(Date.now() - t0).to.be.lessThan(REPLAY_RUNNING_STALE_MS);
      });
      it('a running does not replace a later running, and does replace a done', async () => {
        set({
          state: 'running',
          at: Date.now() + 3_600_000,
          instance: 'later',
        });
        expect(await markReplayRunning('me')).to.equal(undefined);
        expect(state()?.instance).to.equal('later');
        set({ state: 'done', at: 1, instance: 'old' });
        expect((await markReplayRunning('me'))?.at).to.be.a('number');
        expect(state()?.state).to.equal('running');
      });
      it('a done replaces a running that was written longer ago than the bound, even after the pass began', async () => {
        set({
          state: 'running',
          at: T - REPLAY_RUNNING_STALE_MS + 1_000,
          instance: 'gone',
        });
        const passStart = T - REPLAY_RUNNING_STALE_MS - 1_000;
        expect(await markReplayDone('me', passStart)).to.equal('later-running');
        setSessionClockSource(async () => T + 2_000);
        expect(await markReplayDone('me', passStart)).to.equal('written');
        expect(state()?.state).to.equal('done');
      });
      it('a done replaces its own running even when renewed after the pass began', async () => {
        set({ state: 'running', at: T + 5_000, instance: 'me' });
        expect(await markReplayDone('me', T)).to.equal('written');
        expect(state()?.state).to.equal('done');
      });
      it('a running written after the pass began and not yet old is left', async () => {
        set({ state: 'running', at: T - 5 * 60_000, instance: 'busy' });
        expect(await markReplayDone('me', T - 20 * 60_000)).to.equal(
          'later-running',
        );
        expect(state()?.instance).to.equal('busy');
      });
      it('writes with the value it read as the condition, and reads again when another process wrote in between', async () => {
        set({ state: 'running', at: T - 5_000, instance: 'a' });
        let first = true;
        setSessionEndedWriter(async (key, value, expected) => {
          if (first) {
            first = false;
            // the condition sent is the value that was read
            expect(expected).to.equal(store.get(key));
            set({ state: 'running', at: T + 9_000, instance: 'raced' });
            return false;
          }
          expect(expected).to.equal(store.get(key));
          store.set(key, value);
          return true;
        });
        expect(await markReplayDone('me', T)).to.equal('later-running');
        expect(state()?.instance).to.equal('raced');
      });
    });
  });

  describe('replayWindowMs', () => {
    const life = (h: number) => () => h * HOUR;
    it('defaults to the refresh-token lifetime', () => {
      expect(replayWindowMs({}, life(720))).to.equal(720 * HOUR);
      expect(
        replayWindowMs({ SESSION_END_REPLAY_HOURS: '' }, life(48)),
      ).to.equal(48 * HOUR);
    });
    it('is set in whole hours, 0 switches it off, and it stays between 1 and 2160', () => {
      expect(
        replayWindowMs({ SESSION_END_REPLAY_HOURS: '6' }, life(720)),
      ).to.equal(6 * HOUR);
      expect(
        replayWindowMs({ SESSION_END_REPLAY_HOURS: '0' }, life(720)),
      ).to.equal(0);
      expect(
        replayWindowMs({ SESSION_END_REPLAY_HOURS: '99999' }, life(720)),
      ).to.equal(2160 * HOUR);
      expect(replayWindowMs({}, life(5000))).to.equal(2160 * HOUR);
      expect(replayWindowMs({}, life(0.1))).to.equal(1 * HOUR);
    });
    it('falls back to the default for anything that is not a number', () => {
      for (const v of ['abc', '-5', '1.5', ' '])
        expect(
          replayWindowMs({ SESSION_END_REPLAY_HOURS: v }, life(720)),
          v,
        ).to.equal(720 * HOUR);
    });
    it('reads REFRESH_TOKEN_EXPIRY the way token signing does', () => {
      const old = process.env.REFRESH_TOKEN_EXPIRY;
      try {
        process.env.REFRESH_TOKEN_EXPIRY = '48h';
        expect(replayWindowMs({})).to.equal(48 * HOUR);
        process.env.REFRESH_TOKEN_EXPIRY = '7d';
        expect(replayWindowMs({})).to.equal(168 * HOUR);
        process.env.REFRESH_TOKEN_EXPIRY = '.1y';
        expect(replayWindowMs({})).to.equal(877 * HOUR);
        process.env.REFRESH_TOKEN_EXPIRY = 'not a duration';
        expect(replayWindowMs({})).to.equal(720 * HOUR);
        delete process.env.REFRESH_TOKEN_EXPIRY;
        expect(replayWindowMs({})).to.equal(720 * HOUR);
      } finally {
        if (old === undefined) delete process.env.REFRESH_TOKEN_EXPIRY;
        else process.env.REFRESH_TOKEN_EXPIRY = old;
      }
    });
  });
});
