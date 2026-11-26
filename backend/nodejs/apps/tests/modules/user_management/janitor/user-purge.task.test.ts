import { expect } from 'chai';
import { resolveDataRetention } from '../../../../src/libs/janitor/data-retention';
import { AttemptLedger } from '../../../../src/libs/services/janitor';
import type { JanitorContext } from '../../../../src/libs/services/janitor/types';
import type { UserDto, UserPurgeState } from '../../../../src/libs/repositories/user';
import {
  createUserPurgeTask,
  purgeResultKey,
  userPurgeGraceMs,
} from '../../../../src/modules/user_management/janitor/user-purge.task';
import type { Event } from '../../../../src/modules/user_management/services/entity_events.service';
import { createGroupPurgeTask } from '../../../../src/modules/user_management/janitor/group-purge.task';
import type { GroupDto } from '../../../../src/libs/repositories/group';

const ORG = '65a000000000000000000001';
const U1 = '65a0000000000000000000a1';
const HEIR = '65a0000000000000000000b1';
const NOW = new Date('2026-11-26T12:00:00Z');
const DAY = 24 * 3600_000;
const DELETED = new Date(NOW.getTime() - 40 * DAY);

const silent = { info() {}, warn() {}, error() {}, debug() {} } as never;

const ctx = (dryRun = false, over: Partial<JanitorContext> = {}): JanitorContext => ({
  settings: resolveDataRetention({}, {}),
  task: { enabled: true, dryRun },
  cursor: {},
  attempts: new AttemptLedger({}, NOW.getTime()),
  now: NOW,
  logger: silent,
  ...over,
});

function world(user: Partial<UserDto> = {}) {
  const kv = new Map<string, string>();
  const calls: string[] = [];
  const published: Event[] = [];
  let row: UserDto | null = {
    _id: U1,
    orgId: ORG,
    email: 'u1@test.local',
    isDeleted: true,
    deletedAt: DELETED,
    purge: { heirUserId: HEIR },
    ...user,
  };
  const users = {
    async stampDeletedAt() {
      calls.push('stamp');
      return 0;
    },
    async listPurgeDue(_org: string, cutoff: Date) {
      return row && row.deletedAt && row.deletedAt <= cutoff ? [row] : [];
    },
    async setPurgeState(_o: string, _id: string, at: Date, purge: UserPurgeState | null) {
      if (!row || row.deletedAt?.getTime() !== at.getTime()) return false;
      row = { ...row, purge: purge ?? undefined };
      calls.push(purge ? 'request' : 'clear');
      return true;
    },
    async hardDeleteIfStillDeleted() {
      calls.push('hardDelete');
      row = null;
      return true;
    },
  };
  const heirs: { heir: string | null } = { heir: HEIR };
  const task = createUserPurgeTask(
    {
      get: async <T>(key: string) => (kv.get(key) ?? null) as T | null,
      delete: async (key: string) => {
        kv.delete(key);
      },
    },
    {
      orgs: async () => [ORG],
      publish: async (e) => {
        published.push(e);
      },
      heirOf: async () => heirs.heir,
      users: () => users,
      eraseDocs: async () => {
        calls.push('docs');
      },
      hooks: {
        eligible: () => true,
        deleteCredential: async () => {
          calls.push('credential');
        },
        afterPurge: async () => {
          calls.push('after');
        },
      },
    },
  );
  return {
    task,
    kv,
    calls,
    published,
    heirs,
    get row() {
      return row;
    },
  };
}

const key = purgeResultKey(ORG, U1);

describe('userPurge janitor task', () => {
  afterEach(() => {
    delete process.env.USER_PURGE_GRACE_SECONDS;
  });

  it('stamps deletedAt on legacy soft-deleted users and does not purge them', async () => {
    const w = world({ deletedAt: NOW, purge: undefined });
    const r = await w.task.runBatch(ctx());
    expect(w.calls).to.deep.equal(['stamp']);
    expect(w.published).to.have.length(0);
    expect(r.processed).to.equal(0);
  });

  it('dry run publishes a dryRun event and writes nothing', async () => {
    const w = world({ purge: undefined });
    await w.task.runBatch(ctx(true));
    expect(w.calls).to.deep.equal([]);
    expect(w.published).to.have.length(1);
    expect(w.published[0]!.eventType).to.equal('userPurged');
    expect(w.published[0]!.payload).to.include({ dryRun: true, heirUserId: HEIR, userId: U1 });
    expect(w.row?.purge?.requestedAt).to.equal(undefined);
  });

  it('a dry-run result is logged, its key removed, and nothing is purged', async () => {
    const w = world();
    w.kv.set(key, JSON.stringify({ state: 'dryRun', counts: { connectors: 2 } }));
    const r = await w.task.runBatch(ctx(true));
    expect(r.deleted).to.equal(1);
    expect(w.kv.has(key)).to.equal(false);
    expect(w.calls).to.not.include('hardDelete');
  });

  it('first run requests the purge, then a done result runs finish in order and deletes the result key', async () => {
    const w = world();
    await w.task.runBatch(ctx());
    expect(w.calls).to.deep.equal(['stamp', 'request']);
    expect(w.published[0]!.payload).to.include({ dryRun: false, deletedAt: DELETED.getTime() });
    expect(w.row?.purge?.requestedAt).to.equal(NOW.getTime());
    w.kv.set(key, JSON.stringify({ state: 'done', counts: {} }));
    const r = await w.task.runBatch(ctx());
    expect(w.calls.slice(2)).to.deep.equal(['stamp', 'docs', 'credential', 'hardDelete', 'after']);
    expect(r.deleted).to.equal(1);
    expect(w.kv.has(key)).to.equal(false);
  });

  it('missing result after the wait re-requests and counts attempts', async () => {
    const w = world({ purge: { heirUserId: HEIR, requestedAt: NOW.getTime() - 3 * 3600_000, attempts: 1 } });
    await w.task.runBatch(ctx());
    expect(w.row?.purge?.attempts).to.equal(2);
    expect(w.published).to.have.length(1);
  });

  it('busy result within the wait does nothing', async () => {
    const w = world({ purge: { heirUserId: HEIR, requestedAt: NOW.getTime() - 60_000, attempts: 1 } });
    w.kv.set(key, JSON.stringify({ state: 'busy' }));
    await w.task.runBatch(ctx());
    expect(w.published).to.have.length(0);
    expect(w.row?.purge?.attempts).to.equal(1);
  });

  it('refused result clears purge', async () => {
    const w = world({ purge: { heirUserId: HEIR, requestedAt: NOW.getTime() - 60_000, attempts: 1 } });
    w.kv.set(key, JSON.stringify({ state: 'refused' }));
    await w.task.runBatch(ctx());
    expect(w.calls).to.include('clear');
    expect(w.row?.purge).to.equal(undefined);
    expect(w.kv.has(key)).to.equal(false);
  });

  it('no heir skips the user', async () => {
    const w = world({ purge: {} });
    w.heirs.heir = null;
    const r = await w.task.runBatch(ctx());
    expect(r.skipped).to.equal(1);
    expect(w.published).to.have.length(0);
  });

  it('USER_PURGE_GRACE_SECONDS overrides the days setting', () => {
    process.env.USER_PURGE_GRACE_SECONDS = '120';
    expect(userPurgeGraceMs(ctx())).to.equal(120_000);
    delete process.env.USER_PURGE_GRACE_SECONDS;
    expect(userPurgeGraceMs(ctx())).to.equal(30 * DAY);
  });

  it('a pass over every org ends with an empty cursor', async () => {
    const w = world();
    const first = await w.task.runBatch(ctx(true));
    expect(first.cursor).to.deep.equal({ org: ORG });
    const second = await w.task.runBatch(ctx(true, { cursor: first.cursor! }));
    expect(second.cursor).to.deep.equal({});
    expect(second.more).to.equal(false);
  });
});

describe('groupPurge janitor task', () => {
  const group = (id: string): GroupDto => ({ _id: id }) as unknown as GroupDto;

  it('purges only listed groups, and nothing in dry run', async () => {
    const purged: string[] = [];
    const after: string[] = [];
    const task = createGroupPurgeTask({
      orgs: async () => [ORG],
      groups: () => ({
        listPurgeDue: async () => [group('g1'), group('g2')],
        purgeDeleted: async (_o, id) => {
          purged.push(id);
          return id === 'g1';
        },
      }),
      afterPurge: async (g) => {
        after.push(String(g._id));
      },
    });
    const dry = await task.runBatch(ctx(true));
    expect(dry.deleted).to.equal(2);
    expect(purged).to.deep.equal([]);
    const live = await task.runBatch(ctx(false));
    expect(purged).to.deep.equal(['g1', 'g2']);
    expect(live.deleted).to.equal(1);
    expect(after).to.deep.equal(['g1']);
  });
});
