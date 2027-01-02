import { expect } from 'chai';
import sinon from 'sinon';
import { resolveDataRetention } from '../../../../src/libs/janitor/data-retention';
import { AttemptLedger } from '../../../../src/libs/services/janitor';
import type { JanitorContext } from '../../../../src/libs/services/janitor/types';
import { setUserRepository, type UserDto, type UserPurgeState } from '../../../../src/libs/repositories/user';
import {
  createUserPurgeTask,
  eraseUserDocs,
  installUserPurgeHooks,
  PASSED_ON_CHATS_MAX,
  purgeResultKey,
  userPurgeGraceMs,
} from '../../../../src/modules/user_management/janitor/user-purge.task';
import type { Event } from '../../../../src/modules/user_management/services/entity_events.service';
import * as lifecycle from '../../../../src/modules/user_management/services/user-lifecycle.service';
import type { Tx } from '../../../../src/libs/repositories/uow';
import { createGroupPurgeTask } from '../../../../src/modules/user_management/janitor/group-purge.task';
import type { GroupDto } from '../../../../src/libs/repositories/group';
import { setConversationRepository } from '../../../../src/libs/repositories/conversation';
import { setDashboardRepository } from '../../../../src/libs/repositories/dashboard';
import { setItemPinRepository } from '../../../../src/libs/repositories/item-pin';
import { noDashboards } from '../../../helpers/no-dashboards';
import { setSemanticSearchRepository } from '../../../../src/libs/repositories/semantic-search';
import { setOAuthTokenRepository } from '../../../../src/libs/repositories/oauth-token';
import { setActivityRepository } from '../../../../src/libs/repositories/activity';
import { setAgentCallEraser } from '../../../../src/libs/middlewares/agent-call-hooks';
import { setResetLinkRepository } from '../../../../src/libs/repositories/reset-link';
import { setSessionFamilyRepository } from '../../../../src/libs/repositories/session-family';
import { setProjectRepository } from '../../../../src/libs/repositories/project';
import { setPictureRepository } from '../../../../src/libs/repositories/picture';
import { setSlackUserLinkRepository } from '../../../../src/libs/repositories/slack-user-link';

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

const TX: Tx = { store: 'mongo' };

/** `requestedAt` of an erasure that started and whose first request is not stored. */
const STARTED = 0;

/** `atomic: false` is a store whose units of work cannot roll back (a standalone MongoDB). */
function world(user: Partial<UserDto> = {}, { atomic = true }: { atomic?: boolean } = {}) {
  const kv = new Map<string, string>();
  const calls: string[] = [];
  const published: Event[] = [];
  /** Steps a test hooks into, run as the step starts; the transaction each write was given. */
  const on: Partial<Record<'heirOf' | 'unit' | 'request' | 'publish' | 'hardDelete' | 'erase' | 'settle' | 'reread', () => void>> = {};
  const txOf: Record<string, Tx | undefined> = {};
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
    async getAny(org: string, id: string) {
      on.reread?.();
      return row && row.orgId === org && row._id === id ? row : null;
    },
    async listPurgeDue(_org: string, cutoff: Date) {
      return row && row.deletedAt && row.deletedAt <= cutoff ? [{ ...row }] : [];
    },
    async holdRemoved(org: string, id: string, at: Date | null) {
      return row?.isDeleted && row.orgId === org && row._id === id && row.deletedAt?.getTime() === at?.getTime() ? (row.purge ?? {}) : null;
    },
    async setPurgeState(
      _o: string,
      _id: string,
      at: Date,
      purge: UserPurgeState | null,
      tx?: Tx,
      opts?: { whileRequestedAt?: number },
    ) {
      if (!row || row.deletedAt?.getTime() !== at.getTime()) return false;
      if (opts?.whileRequestedAt !== undefined && row.purge?.requestedAt !== opts.whileRequestedAt) return false;
      row = { ...row, purge: purge ?? undefined };
      const what = purge ? (purge.requestedAt === 0 ? 'start' : 'request') : 'clear';
      calls.push(what);
      txOf[what] = tx;
      // Not at the mark that an erasure starts, but at one that undoes a request.
      if (what !== 'start' || opts?.whileRequestedAt !== undefined) on.request?.();
      return true;
    },
    async hardDeleteIfStillDeleted() {
      on.hardDelete?.();
      calls.push('hardDelete');
      row = null;
      return true;
    },
  };
  const heirs: { heir: string | null; stored?: string | null } = { heir: HEIR };
  const taken = { chats: [] as string[] };
  /** An older release changed the account, and no pass has looked at it. */
  const open = { change: false };
  const task = createUserPurgeTask(
    {
      get: async <T>(key: string) => (kv.get(key) ?? null) as T | null,
      delete: async (key: string) => {
        kv.delete(key);
      },
    },
    {
      changing: async () => open.change,
      orgs: async () => [ORG],
      appendEvent: async (e, tx) => {
        on.publish?.();
        published.push(e);
        txOf.publish = tx;
      },
      // A unit of work that undoes the row and the events stored in it when it throws, as a transaction does.
      unitOfWork: () => ({
        run: async <T>(fn: (tx: Tx) => Promise<T>): Promise<T> => {
          on.unit?.();
          const before = { row, events: published.length };
          try {
            return await fn(TX);
          } catch (error) {
            if (atomic) {
              row = before.row;
              published.length = before.events;
            }
            throw error;
          }
        },
      }),
      atomicUnits: () => atomic,
      heirOf: async (_o, _u, stored) => {
        on.heirOf?.();
        heirs.stored = stored;
        return heirs.heir;
      },
      users: () => users,
      settleChats: async (org, user, limit) => {
        on.settle?.();
        return org === ORG && user === U1 ? taken.chats.slice(0, limit) : [];
      },
      eraseDocs: async () => {
        on.erase?.();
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
    open,
    task,
    kv,
    calls,
    published,
    heirs,
    taken,
    on,
    txOf,
    get row() {
      return row;
    },
  };
}

const key = purgeResultKey(ORG, U1);

describe('userPurge janitor task', () => {
  it('names the owner of a handed-over project for its files, unless that is still the person', async () => {
    const owned = (id: string, userId: string) => ({ _id: id, userId, linkedKnowledgeBaseId: `kb-${id}` });
    const asked: unknown[] = [];
    setProjectRepository({
      listWithLinkedKb: async (...args: unknown[]) => {
        asked.push(args);
        return [owned('p1', HEIR), owned('p2', 'earlier-heir'), owned('p3', U1)];
      },
    } as never);
    try {
      const handedOverProjects = ['p1', 'p2', 'p3'];
      const w = world({ purge: { heirUserId: HEIR, handedOverProjects } });
      await w.task.runBatch(ctx());
      expect(asked).to.deep.equal([[ORG, handedOverProjects]]);
      expect(w.published[0]!.payload).to.deep.include({ heirUserId: HEIR, projectCollections: [{ id: 'kb-p1', ownerUserId: HEIR }, { id: 'kb-p2', ownerUserId: 'earlier-heir' }] });
    } finally {
      setProjectRepository();
    }
  });

  afterEach(() => {
    delete process.env.USER_PURGE_GRACE_SECONDS;
    setProjectRepository();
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

  it('erases nothing while an account change has not been looked at', async () => {
    const w = world({ purge: { heirUserId: HEIR, requestedAt: NOW.getTime() } });
    w.kv.set(key, JSON.stringify({ state: 'done', counts: {} }));
    w.open.change = true;
    await w.task.runBatch(ctx());
    expect([w.calls.includes('hardDelete'), w.kv.has(key)]).to.deep.equal([false, true]);
    w.open.change = false;
    await w.task.runBatch(ctx());
    expect(w.calls).to.include('hardDelete');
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
    expect(w.calls).to.deep.equal(['stamp', 'start', 'request']);
    expect(w.published[0]!.payload).to.include({ dryRun: false, deletedAt: DELETED.getTime() });
    expect(w.row?.purge?.requestedAt).to.equal(NOW.getTime());
    w.kv.set(key, JSON.stringify({ state: 'done', counts: {} }));
    const r = await w.task.runBatch(ctx());
    expect(w.calls.slice(3)).to.deep.equal(['stamp', 'docs', 'credential', 'hardDelete', 'after']);
    expect(r.deleted).to.equal(1);
    expect(w.kv.has(key)).to.equal(false);
  });

  it('an answer the connectors service stored encoded twice is read like one stored once', async () => {
    const twice = (answer: object) => JSON.stringify(JSON.stringify(answer));
    const live = world();
    await live.task.runBatch(ctx());
    live.kv.set(key, twice({ state: 'done', counts: { records: 3 }, requestedAt: NOW.getTime() }));
    expect((await live.task.runBatch(ctx())).deleted).to.equal(1);
    expect(live.calls).to.include('hardDelete');
    expect(live.kv.has(key)).to.equal(false);

    const dry = world();
    dry.kv.set(key, twice({ state: 'dryRun', counts: { connectors: 2 } }));
    expect((await dry.task.runBatch(ctx(true))).deleted).to.equal(1);
    expect(dry.kv.has(key)).to.equal(false);
    expect(dry.published, 'the preview was read, not asked for again').to.have.length(0);
  });

  it('a preview left from dry-run mode does not hold back the first live purge', async () => {
    const w = world();
    w.kv.set(key, JSON.stringify(JSON.stringify({ state: 'dryRun', counts: { connectors: 2 } })));
    const r = await w.task.runBatch(ctx());
    expect(r.deleted, 'nothing was erased yet').to.equal(0);
    expect(w.calls).to.deep.equal(['stamp', 'start', 'request']);
    expect(w.published[0]!.payload).to.include({ dryRun: false });
    expect(w.kv.has(key)).to.equal(false);
  });

  it('an answer stored encoded twice that names no request does not complete the request that waits', async () => {
    const w = world();
    await w.task.runBatch(ctx());
    w.kv.set(key, JSON.stringify(JSON.stringify({ state: 'done', counts: {} })));
    expect((await w.task.runBatch(ctx())).deleted).to.equal(0);
    expect(w.calls).to.not.include('hardDelete');
    w.kv.set(key, JSON.stringify({ state: 'done', counts: {} }));
    expect((await w.task.runBatch(ctx())).deleted, 'the control: stored once, it counts').to.equal(1);
  });

  it('an answer that is not JSON counts as no answer', async () => {
    const w = world();
    await w.task.runBatch(ctx());
    for (const stored of ['not json', '"not json either"', '7']) {
      w.kv.set(key, stored);
      expect((await w.task.runBatch(ctx())).deleted, stored).to.equal(0);
    }
    expect(w.calls).to.not.include('hardDelete');
  });

  it("the admin's choice to delete the data rides on every request, and keeps through a retry", async () => {
    const w = world({ purge: { heirUserId: HEIR, deleteData: true } });
    await w.task.runBatch(ctx());
    expect(w.published[0]!.payload).to.include({ deleteData: true });
    expect(w.row?.purge?.deleteData).to.equal(true);
    const plain = world();
    await plain.task.runBatch(ctx());
    expect(plain.published[0]!.payload).to.not.have.property('deleteData');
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

  it('names the chats that are someone else\'s now, and leaves the list out when it is not known in full', async () => {
    const asked = async (chats: string[], dryRun = false) => {
      const w = world();
      w.taken.chats = chats;
      await w.task.runBatch(ctx(dryRun));
      expect(w.published).to.have.length(1);
      return w.published[0]!.payload as { passedOnChats?: string[] };
    };
    expect((await asked(['c-1', 'c-2'])).passedOnChats).to.deep.equal(['c-1', 'c-2']);
    expect((await asked([])).passedOnChats).to.deep.equal([]);
    expect(await asked(Array.from({ length: PASSED_ON_CHATS_MAX + 1 }, (_, i) => String(i)))).to.not.have.property('passedOnChats');
    expect(await asked(['c-1'], true), 'a dry run changes nothing').to.not.have.property('passedOnChats');
  });

  it('someone restored after the page was read keeps their chats, at the first request and at a retry', async () => {
    const again = { heirUserId: HEIR, requestedAt: NOW.getTime() - 3 * 3600_000, attempts: 1 };
    for (const purge of [{ heirUserId: HEIR }, again]) {
      for (const found of [{ isDeleted: false, deletedAt: undefined }, { deletedAt: new Date(DELETED.getTime() + 1) }]) {
        const w = world({ purge });
        let settled = 0;
        w.on.settle = () => void (settled += 1);
        w.on.reread = () => Object.assign(w.row!, found);
        const r = await w.task.runBatch(ctx());
        expect([settled, w.published.length, r.skipped, r.failed]).to.deep.equal([0, 0, 1, 0]);
        expect(w.calls).to.not.include('request');
      }
    }
  });

  it('from before the first chat changes hands a restore is refused, also when the request is not stored', async () => {
    const w = world({}, { atomic: false });
    // A restore takes only an account whose erasure has not started (`restoreByEmails`).
    const restorable: boolean[] = [];
    const look = () => void restorable.push(w.row?.purge?.requestedAt === undefined);
    w.on.settle = look;
    w.on.publish = () => {
      look();
      throw new Error('store down');
    };
    await w.task.runBatch(ctx());
    look();
    expect(restorable).to.deep.equal([false, false, false]);

    delete w.on.publish;
    await w.task.runBatch(ctx());
    expect(w.published).to.have.length(1);
  });

  it('starts from what is stored: projects a repeated delete added since the page was read stay, and with another heir the next run asks', async () => {
    const added = { handedOverProjects: ['p1', 'p2'], heirProjectRoles: [{ projectId: 'p2', role: 'editor' as const }] };
    const w = world({ purge: { heirUserId: HEIR, handedOverProjects: ['p1'] } });
    setProjectRepository({ listWithLinkedKb: async () => [] } as never);
    w.on.heirOf = () => void Object.assign(w.row!, { purge: { heirUserId: HEIR, ...added } });
    await w.task.runBatch(ctx());
    expect(w.row?.purge).to.deep.include({ ...added, heirUserId: HEIR, requestedAt: NOW.getTime(), attempts: 1 });
    expect(w.txOf.start, 'read and written in one unit of work').to.equal(TX);

    const other = world();
    const purge = { heirUserId: '65a0000000000000000000b2', ...added };
    other.on.heirOf = () => void Object.assign(other.row!, { purge });
    expect((await other.task.runBatch(ctx())).skipped).to.equal(1);
    expect(other.row?.purge).to.deep.equal(purge);
    expect(other.published).to.deep.equal([]);
    await other.task.runBatch(ctx());
    expect(other.heirs.stored).to.equal(purge.heirUserId);
    expect(other.published).to.have.length(1);
  });

  it('a retry whose request is not stored, as the person was restored just before it, counts as skipped', async () => {
    const w = world({ purge: { heirUserId: HEIR, requestedAt: NOW.getTime() - 3 * 3600_000, attempts: 1 } });
    w.on.settle = () => void Object.assign(w.row!, { isDeleted: false, deletedAt: undefined });
    const r = await w.task.runBatch(ctx());
    expect([r.skipped, r.failed, w.published.length]).to.deep.equal([1, 0, 0]);
  });

  it('someone restored before that keeps their chats: nothing is written', async () => {
    const w = world();
    w.on.heirOf = () => void Object.assign(w.row!, { isDeleted: false, deletedAt: undefined });
    w.on.settle = () => { throw new Error('their chats are theirs'); };
    const r = await w.task.runBatch(ctx());
    expect([r.skipped, r.failed, w.published.length]).to.deep.equal([1, 0, 0]);
    expect(w.calls).to.deep.equal(['stamp']);
  });

  it('chats that cannot be handed over stop the request: nothing is asked for or erased, and the next run tries again', async () => {
    const w = world();
    w.on.settle = () => { throw new Error('no answer'); };
    const failed = await w.task.runBatch(ctx());
    expect(failed.failed).to.equal(1);
    expect(w.published).to.deep.equal([]);
    expect(w.calls).to.deep.equal(['stamp', 'start']);
    delete w.on.settle;
    // An answer to an earlier erasure is no answer to one that was never asked for.
    w.kv.set(key, JSON.stringify({ state: 'done', counts: {} }));
    await w.task.runBatch(ctx());
    expect(w.published).to.have.length(1);
    expect(w.calls).to.not.include('docs');
    expect(w.row?.purge).to.include({ requestedAt: NOW.getTime(), attempts: 1 });
  });

  it('a busy answer hands its deleting connectors back, and a failed connector delete is recorded and asked again at once', async () => {
    const w = world({ purge: { heirUserId: HEIR, requestedAt: NOW.getTime() - 3 * 3600_000, attempts: 1 } });
    // Stamped with `at`, as the connectors service writes every answer.
    w.kv.set(key, JSON.stringify({ state: 'busy', counts: { personalConnectors: 1 }, deleting: ['c-1'], at: NOW.getTime() - 3_000 }));
    await w.task.runBatch(ctx());
    expect(w.published).to.have.length(1);
    expect(w.published[0]!.payload).to.deep.include({ connectorDeletes: ['c-1'] });
    expect(w.row?.purge?.attempts).to.equal(2);

    w.kv.set(key, JSON.stringify({ state: 'failed', error: 'personalConnectors', deleting: ['c-1'], at: NOW.getTime() + 30_000 }));
    await w.task.runBatch(ctx(false, { now: new Date(NOW.getTime() + 60_000) }));
    expect(w.row?.purge?.lastError).to.equal('personalConnectors');
    expect(w.row?.purge?.attempts).to.equal(3);
    expect(w.published).to.have.length(2);
    expect(w.published[1]!.payload).to.deep.include({ connectorDeletes: ['c-1'] });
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

  it('the heir stored at delete is checked again, and replaced when it is no longer a live admin', async () => {
    const NEW_HEIR = '65a0000000000000000000b2';
    const w = world();
    w.heirs.heir = NEW_HEIR;
    await w.task.runBatch(ctx());
    expect(w.heirs.stored).to.equal(HEIR);
    expect(w.row?.purge?.heirUserId).to.equal(NEW_HEIR);
    expect(w.published[0]!.payload).to.include({ heirUserId: NEW_HEIR });
  });

  it('a retry checks the heir again too', async () => {
    const NEW_HEIR = '65a0000000000000000000b2';
    const w = world({ purge: { heirUserId: HEIR, requestedAt: NOW.getTime() - 3 * 3600_000, attempts: 1 } });
    w.heirs.heir = NEW_HEIR;
    await w.task.runBatch(ctx());
    expect(w.row?.purge?.heirUserId).to.equal(NEW_HEIR);
    expect(w.published[0]!.payload).to.include({ heirUserId: NEW_HEIR });
  });

  it('installed edition hooks are read on every run when the task has none of its own', async () => {
    const published: Event[] = [];
    const task = createUserPurgeTask(
      { get: async () => null, delete: async () => undefined },
      {
        settleChats: async () => [],
        changing: async () => false,
        orgs: async () => [ORG],
        appendEvent: async (e) => {
          published.push(e);
        },
        heirOf: async () => HEIR,
        users: () => ({
          stampDeletedAt: async () => 0,
          listPurgeDue: async () => [
            { _id: U1, orgId: ORG, email: 'u1@test.local', isDeleted: true, deletedAt: DELETED } as UserDto,
          ],
          getAny: async () => ({ _id: U1, orgId: ORG, email: 'u1@test.local', isDeleted: true, deletedAt: DELETED }),
          holdRemoved: async () => ({}),
          setPurgeState: async () => true,
          hardDeleteIfStillDeleted: async () => true,
        }),
      },
    );
    installUserPurgeHooks({ eligible: () => false, deleteCredential: async () => undefined, afterPurge: async () => undefined });
    try {
      const r = await task.runBatch(ctx());
      expect(r.skipped).to.equal(1);
      expect(published).to.have.length(0);
    } finally {
      installUserPurgeHooks(null);
    }
    // A hook that reads the store answers later; its "no" keeps the account too.
    installUserPurgeHooks({ eligible: async () => false, deleteCredential: async () => undefined, afterPurge: async () => undefined });
    try {
      const r = await task.runBatch(ctx());
      expect(r.skipped).to.equal(1);
      expect(published).to.have.length(0);
    } finally {
      installUserPurgeHooks(null);
    }
    await task.runBatch(ctx());
    expect(published).to.have.length(1);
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
        after.push(g._id);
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

  it('pages an organisation with more due groups than one batch before it moves to the next', async () => {
    const ids = Array.from({ length: 201 }, (_, i) => `g${String(i).padStart(3, '0')}`);
    const asked: Array<[string, string | undefined]> = [];
    const task = createGroupPurgeTask({
      orgs: async () => [ORG, `${ORG}z`],
      groups: () => ({
        listPurgeDue: async (orgId, _cutoff, limit, after) => {
          asked.push([orgId, after]);
          return orgId === ORG ? ids.filter((id) => after === undefined || id > after).slice(0, limit).map(group) : [];
        },
        purgeDeleted: async () => true,
      }),
    });
    const first = await task.runBatch(ctx(true));
    expect(first).to.include({ deleted: 200, more: true });
    expect(first.cursor).to.deep.equal({ org: ORG, after: 'g199' });
    const second = await task.runBatch(ctx(true, { cursor: first.cursor! }));
    expect(second).to.include({ deleted: 1, more: true });
    expect(second.cursor).to.deep.equal({ org: ORG });
    await task.runBatch(ctx(true, { cursor: second.cursor! }));
    expect(asked).to.deep.equal([[ORG, undefined], [ORG, 'g199'], [`${ORG}z`, undefined]]);
  });

  it('logs a failed purge, and skips a group that keeps failing once its attempts are spent', async () => {
    const warned: unknown[] = [];
    const logger = { ...(silent as object), warn: (...a: unknown[]) => warned.push(a) } as never;
    const attempts = new AttemptLedger({}, NOW.getTime(), { maxAttempts: 2 });
    let tries = 0;
    const task = createGroupPurgeTask({
      orgs: async () => [ORG],
      groups: () => ({
        listPurgeDue: async () => [group('bad')],
        purgeDeleted: async () => {
          tries += 1;
          throw new Error('store down');
        },
      }),
    });
    for (let i = 0; i < 3; i++) await task.runBatch(ctx(false, { attempts, logger }));
    expect(tries).to.equal(2);
    expect(warned).to.have.length(2);
    expect((await task.runBatch(ctx(false, { attempts, logger })))).to.include({ skipped: 1, failed: 0 });
  });
});

describe('userPurge: a stuck page does not starve the rest of the organisation', () => {
  it('a full page of 50 moves on to the 51st on the next batch, then on to the next organisation', async () => {
    const people: UserDto[] = Array.from({ length: 51 }, (_, i) => ({
      _id: `65a0000000000000000${String(i).padStart(5, '0')}`,
      orgId: ORG,
      email: `p${i}@test.local`,
      isDeleted: true,
      deletedAt: new Date(DELETED.getTime() + i * 1000),
      // The first 50 were asked for already and their answer keeps not coming.
      purge: i < 50 ? { heirUserId: HEIR, requestedAt: NOW.getTime() - 60_000, attempts: 1 } : { heirUserId: HEIR },
    }));
    const published: Event[] = [];
    const pages: Array<string | undefined> = [];
    const task = createUserPurgeTask(
      { get: async () => null, delete: async () => undefined },
      {
        settleChats: async () => [],
        changing: async () => false,
        orgs: async () => [ORG],
        appendEvent: async (e) => void published.push(e),
        heirOf: async () => HEIR,
        users: () => ({
          stampDeletedAt: async () => 0,
          getAny: async (_o: string, id: string) => people.find((p) => p._id === id) ?? null,
          holdRemoved: async (_o: string, id: string) => people.find((p) => p._id === id)?.purge ?? {},
          async listPurgeDue(_o: string, _c: Date, limit: number, after?: { deletedAt: Date; id: string }) {
            pages.push(after?.id);
            return people
              .filter((p) => !after || p.deletedAt! > after.deletedAt || (p.deletedAt!.getTime() === after.deletedAt.getTime() && p._id > after.id))
              .slice(0, limit);
          },
          setPurgeState: async () => true,
          hardDeleteIfStillDeleted: async () => true,
        }),
        eraseDocs: async () => undefined,
        hooks: { eligible: () => true, deleteCredential: async () => undefined, afterPurge: async () => undefined },
      },
    );

    const first = await task.runBatch(ctx());
    expect(first.processed).to.equal(50);
    expect(published).to.have.length(0);
    expect(first.cursor).to.deep.equal({ org: ORG, after: { deletedAt: people[49]!.deletedAt!.getTime(), id: people[49]!._id } });

    const second = await task.runBatch(ctx(false, { cursor: first.cursor! }));
    expect(second.processed).to.equal(1);
    expect(published.map((e) => (e.payload as { userId: string }).userId)).to.deep.equal([people[50]!._id]);
    expect(second.cursor).to.deep.equal({ org: ORG });
    expect(pages).to.deep.equal([undefined, people[49]!._id]);

    expect(await task.runBatch(ctx(false, { cursor: second.cursor! }))).to.deep.include({ processed: 0, cursor: {} });
  });
});

describe('userPurge: an eligibility hook that fails', () => {
  const U2 = '65a0000000000000000000a2';
  const person = (id: string, i: number): UserDto => ({
    _id: id,
    orgId: ORG,
    email: `${id}@test.local`,
    isDeleted: true,
    deletedAt: new Date(DELETED.getTime() + i * 1000),
    purge: { heirUserId: HEIR },
  });

  function twoPeople(eligible: (user: UserDto) => boolean | Promise<boolean>) {
    const published: string[] = [];
    const writes: string[] = [];
    const asked: string[] = [];
    const task = createUserPurgeTask(
      { get: async () => null, delete: async () => undefined },
      {
        settleChats: async () => [],
        changing: async () => false,
        orgs: async () => [ORG],
        appendEvent: async (e) => void published.push((e.payload as { userId: string }).userId),
        heirOf: async () => HEIR,
        users: () => ({
          stampDeletedAt: async () => 0,
          listPurgeDue: async () => [person(U1, 0), person(U2, 1)],
          getAny: async (_o: string, id: string) => person(id, id === U1 ? 0 : 1),
          holdRemoved: async () => ({ heirUserId: HEIR }),
          setPurgeState: async (_o: string, id: string) => {
            writes.push(id);
            return true;
          },
          hardDeleteIfStillDeleted: async () => true,
        }),
        eraseDocs: async () => undefined,
        hooks: {
          eligible: (user) => {
            asked.push(user._id);
            return eligible(user);
          },
          deleteCredential: async () => undefined,
          afterPurge: async () => undefined,
        },
      },
    );
    return { task, published, writes, asked };
  }

  it('counts a rejected check as that person failing, keeps them, and goes on to the next person', async () => {
    const w = twoPeople(async (user) => {
      if (user._id === U1) throw new Error('store down');
      return true;
    });
    const attempts = new AttemptLedger({}, NOW.getTime());
    const r = await w.task.runBatch(ctx(false, { attempts }));
    expect(r).to.deep.include({ processed: 2, failed: 1, skipped: 0 });
    expect(w.published).to.deep.equal([U2]);
    // The mark that it starts, then its request.
    expect(w.writes).to.deep.equal([U2, U2]);
    expect(r.cursor).to.deep.equal({ org: ORG });
    expect(attempts.attempts(`user:${U1}`)).to.equal(1);
    expect(attempts.attempts(`user:${U2}`)).to.equal(0);
  });

  it('a synchronous throw is contained the same way', async () => {
    const w = twoPeople((user) => {
      if (user._id === U1) throw new Error('bad row');
      return true;
    });
    const r = await w.task.runBatch(ctx());
    expect(r).to.deep.include({ processed: 2, failed: 1 });
    expect(w.published).to.deep.equal([U2]);
  });

  it('a person whose attempts are spent is skipped without asking the hook', async () => {
    const w = twoPeople(() => true);
    const attempts = new AttemptLedger({}, NOW.getTime(), { maxAttempts: 1 });
    attempts.fail(`user:${U1}`);
    const r = await w.task.runBatch(ctx(false, { attempts }));
    expect(w.asked).to.deep.equal([U2]);
    expect(r).to.deep.include({ skipped: 1, failed: 0 });
    expect(w.published).to.deep.equal([U2]);
  });

  it('a check that answers after the runner gave up on the batch writes and publishes nothing', async () => {
    const controller = new AbortController();
    const w = twoPeople(async () => {
      controller.abort(new Error('batch took too long'));
      return true;
    });
    await w.task.runBatch(ctx(false, { signal: controller.signal }));
    expect(w.published).to.deep.equal([]);
    expect(w.writes).to.deep.equal([]);
    expect(w.asked).to.deep.equal([U1]);
  });

  it('a done purge stops before the account goes when the runner gave up during the erase', async () => {
    const controller = new AbortController();
    const steps: string[] = [];
    const task = createUserPurgeTask(
      { get: async <T>() => JSON.stringify({ state: 'done', counts: {} }) as T, delete: async () => undefined },
      {
        settleChats: async () => [],
        changing: async () => false,
        orgs: async () => [ORG],
        appendEvent: async () => undefined,
        heirOf: async () => HEIR,
        users: () => ({
          stampDeletedAt: async () => 0,
          listPurgeDue: async () => [{ ...person(U1, 0), purge: { heirUserId: HEIR, requestedAt: NOW.getTime() - 60_000 } }],
          getAny: async () => person(U1, 0),
          holdRemoved: async () => ({ heirUserId: HEIR }),
          setPurgeState: async () => true,
          hardDeleteIfStillDeleted: async () => {
            steps.push('hardDelete');
            return true;
          },
        }),
        eraseDocs: async () => {
          steps.push('docs');
          controller.abort(new Error('batch took too long'));
        },
        hooks: {
          eligible: () => true,
          deleteCredential: async () => void steps.push('credential'),
          afterPurge: async () => void steps.push('after'),
        },
      },
    );
    const r = await task.runBatch(ctx(false, { signal: controller.signal }));
    expect(steps).to.deep.equal(['docs']);
    expect(r.failed).to.equal(0);
  });
});

describe('userPurge: a batch the runner gives up on', () => {
  const stopped = () => new Error('batch took too long');
  const retrying = { heirUserId: HEIR, requestedAt: NOW.getTime() - 3 * 3600_000, attempts: 1 };

  it('stores a request and its event in one unit of work', async () => {
    const w = world({ purge: undefined });
    await w.task.runBatch(ctx());
    expect(w.txOf.request).to.equal(TX);
    expect(w.txOf.publish).to.equal(TX);
    const retry = world({ purge: retrying });
    await retry.task.runBatch(ctx());
    expect(retry.txOf.request).to.equal(TX);
    expect(retry.txOf.publish).to.equal(TX);
  });

  for (const [name, purge] of [['a first request', undefined], ['a retry', retrying]] as const) {
    it(`${name} stored while the runner gives up is sent with its event, never left waiting for an answer`, async () => {
      const controller = new AbortController();
      const w = world({ purge });
      w.on.request = () => controller.abort(stopped());
      await w.task.runBatch(ctx(false, { signal: controller.signal })).catch(() => undefined);
      expect(w.row?.purge?.requestedAt).to.equal(NOW.getTime());
      expect(w.published).to.have.length(1);
    });

    it(`${name} whose event is not stored leaves no request behind`, async () => {
      const w = world({ purge });
      w.on.publish = () => {
        throw new Error('outbox down');
      };
      const r = await w.task.runBatch(ctx());
      expect(r.failed).to.equal(1);
      expect(w.row?.purge?.requestedAt).to.equal(purge?.requestedAt ?? STARTED);
      expect(w.row?.purge?.attempts).to.equal(purge?.attempts);
    });
  }

  it("a retry keeps the last answer, with its connectors, until the request that carries them commits", async () => {
    const controller = new AbortController();
    const w = world({ purge: retrying });
    w.kv.set(
      key,
      JSON.stringify({ state: 'failed', error: 'personalConnectors', deleting: ['c-1'], requestedAt: retrying.requestedAt }),
    );
    w.on.heirOf = () => controller.abort(stopped());
    await w.task.runBatch(ctx(false, { signal: controller.signal })).catch(() => undefined);
    expect(w.kv.has(key)).to.equal(true);
    expect(w.published).to.have.length(0);

    w.on.heirOf = undefined;
    await w.task.runBatch(ctx());
    expect(w.published[0]!.payload).to.deep.include({ connectorDeletes: ['c-1'], requestedAt: NOW.getTime() });
  });

  it('a unit of work that starts only after the runner gave up writes and publishes nothing', async () => {
    // A first request has a unit of its own before it, the one that marks the start.
    for (const [purge, last, left] of [[undefined, 1, undefined], [undefined, 2, STARTED], [retrying, 1, retrying.requestedAt]] as const) {
      const controller = new AbortController();
      const w = world({ purge });
      let units = 0;
      // The store waited for a session, or replays the unit, past the deadline.
      w.on.unit = () => { if (++units === last) controller.abort(stopped()); };
      await w.task.runBatch(ctx(false, { signal: controller.signal })).catch(() => undefined);
      expect(w.calls).to.not.include('request');
      expect(w.published).to.have.length(0);
      expect(w.row?.purge?.requestedAt).to.equal(left);
    }
  });

  it('a done purge that the runner gave up on keeps its answer for the next owner', async () => {
    const controller = new AbortController();
    const w = world({ purge: { ...retrying, requestedAt: NOW.getTime() - 60_000 } });
    w.kv.set(key, JSON.stringify({ state: 'done', counts: {} }));
    w.on.hardDelete = () => controller.abort(stopped());
    await w.task.runBatch(ctx(false, { signal: controller.signal })).catch(() => undefined);
    expect(w.kv.has(key)).to.equal(true);
  });

  it('a refused purge that the runner gave up on while it cleared the request keeps its answer for the next owner', async () => {
    const controller = new AbortController();
    const w = world({ purge: { ...retrying, requestedAt: NOW.getTime() - 60_000 } });
    w.kv.set(key, JSON.stringify({ state: 'refused' }));
    w.on.request = () => controller.abort(stopped());
    await w.task.runBatch(ctx(false, { signal: controller.signal })).catch(() => undefined);
    expect(w.calls).to.include('clear');
    expect(w.kv.has(key)).to.equal(true);
  });

  it('stamps no removal time once the runner gave up', async () => {
    const controller = new AbortController();
    const w = world({ deletedAt: NOW, purge: undefined });
    const task = createUserPurgeTask(
      { get: async () => null, delete: async () => undefined },
      {
        settleChats: async () => [],
        changing: async () => false,
        orgs: async () => {
          controller.abort(stopped());
          return [ORG];
        },
        users: () => ({
          stampDeletedAt: async () => {
            w.calls.push('stamp');
            return 0;
          },
          listPurgeDue: async () => [],
          getAny: async () => null,
          holdRemoved: async () => null,
          setPurgeState: async () => true,
          hardDeleteIfStillDeleted: async () => true,
        }),
      },
    );
    await task.runBatch(ctx(false, { signal: controller.signal })).catch(() => undefined);
    expect(w.calls).to.deep.equal([]);
  });
});

describe('userPurge: an eligibility check that outruns the batch', () => {
  function hanging() {
    const asked: Array<AbortSignal | undefined> = [];
    const task = createUserPurgeTask(
      { get: async () => null, delete: async () => undefined },
      {
        settleChats: async () => [],
        changing: async () => false,
        orgs: async () => [ORG],
        appendEvent: async () => undefined,
        heirOf: async () => HEIR,
        users: () => ({
          stampDeletedAt: async () => 0,
          listPurgeDue: async () => [
            { _id: U1, orgId: ORG, email: 'u1@test.local', isDeleted: true, deletedAt: DELETED } as UserDto,
          ],
          getAny: async () => ({ _id: U1, orgId: ORG, email: 'u1@test.local', isDeleted: true, deletedAt: DELETED }),
          holdRemoved: async () => ({}),
          setPurgeState: async () => true,
          hardDeleteIfStillDeleted: async () => true,
        }),
        eraseDocs: async () => undefined,
        hooks: {
          eligible: (_user, signal) => {
            asked.push(signal);
            return new Promise<boolean>(() => undefined);
          },
          deleteCredential: async () => undefined,
          afterPurge: async () => undefined,
        },
      },
    );
    return { task, asked };
  }

  it("is told when the runner gives up, and is charged to the person before the runner saves the batch's attempts", async () => {
    const controller = new AbortController();
    const attempts = new AttemptLedger({}, NOW.getTime());
    const w = hanging();
    const batch = w.task.runBatch(ctx(false, { signal: controller.signal, attempts }));
    await new Promise((resolve) => setImmediate(resolve));
    expect(w.asked).to.deep.equal([controller.signal]);
    controller.abort(new Error('batch took too long'));
    // Charged inside the abort itself: the runner saves its state only after its own wait settles.
    expect(attempts.attempts(`user:${U1}`)).to.equal(1);
    await batch.catch(() => undefined);
    expect(attempts.attempts(`user:${U1}`)).to.equal(1);
  });

  it('a person whose check keeps outrunning the batch is passed over once their attempts are spent', async () => {
    const attempts = new AttemptLedger({}, NOW.getTime(), { maxAttempts: 2 });
    const w = hanging();
    for (let tick = 0; tick < 2; tick += 1) {
      const controller = new AbortController();
      const batch = w.task.runBatch(ctx(false, { signal: controller.signal, attempts }));
      await new Promise((resolve) => setImmediate(resolve));
      controller.abort(new Error('batch took too long'));
      await batch.catch(() => undefined);
    }
    const r = await w.task.runBatch(ctx(false, { attempts }));
    expect(w.asked).to.have.length(2);
    expect(r).to.deep.include({ processed: 1, skipped: 1 });
  });
});

describe('userPurge: a store whose units of work cannot roll back', () => {
  const retrying = { heirUserId: HEIR, requestedAt: NOW.getTime() - 3 * 3600_000, attempts: 1 };

  for (const [name, purge] of [['a first request', undefined], ['a retry', retrying]] as const) {
    it(`${name} whose event is not stored is undone, so the next batch asks again at once and is not charged for it`, async () => {
      const w = world({ purge }, { atomic: false });
      w.on.publish = () => {
        throw new Error('outbox down');
      };
      const r = await w.task.runBatch(ctx());
      expect(r.failed).to.equal(1);
      expect(w.row?.purge?.requestedAt).to.equal(purge?.requestedAt ?? STARTED);
      expect(w.row?.purge?.attempts).to.equal(purge?.attempts);

      w.on.publish = undefined;
      await w.task.runBatch(ctx(false, { now: new Date(NOW.getTime() + 60_000) }));
      expect(w.published).to.have.length(1);
      expect(w.row?.purge?.attempts).to.equal((purge?.attempts ?? 0) + 1);
    });
  }

  it('a request whose undo fails is asked again once the wait for its answer is over', async () => {
    const w = world({ purge: undefined }, { atomic: false });
    w.on.publish = () => {
      // The undo fails too: the request stays stored with no event.
      const stored = w.row!.purge;
      w.on.request = () => {
        w.row!.purge = stored;
        throw new Error('store down');
      };
      throw new Error('outbox down');
    };
    await w.task.runBatch(ctx());
    expect(w.row?.purge?.requestedAt).to.equal(NOW.getTime());
    expect(w.published).to.have.length(0);
    w.on.publish = undefined;
    w.on.request = undefined;
    await w.task.runBatch(ctx(false, { now: new Date(NOW.getTime() + 60_000) }));
    expect(w.published, 'within the wait').to.have.length(0);
    const later = NOW.getTime() + 2 * 3600_000;
    await w.task.runBatch(ctx(false, { now: new Date(later) }));
    expect(w.published).to.have.length(1);
    expect(w.row?.purge).to.include({ requestedAt: later, attempts: 2 });
  });

  it('a request stored by a process that stopped before its event is asked again once the wait is over', async () => {
    // What the account holds after a stop between the two writes: a request, and no event for it.
    const w = world({ purge: { heirUserId: HEIR, requestedAt: NOW.getTime() - 2 * 3600_000, attempts: 1 } }, { atomic: false });
    await w.task.runBatch(ctx());
    expect(w.published).to.have.length(1);
    expect(w.published[0]!.payload).to.include({ requestedAt: NOW.getTime() });
    expect(w.row?.purge?.attempts).to.equal(2);
  });

  it('leaves a request that another batch stored meanwhile', async () => {
    const theirs = NOW.getTime() + 1;
    const w = world({ purge: retrying }, { atomic: false });
    w.on.publish = () => {
      w.row!.purge = { ...w.row!.purge, requestedAt: theirs };
      throw new Error('outbox down');
    };
    await w.task.runBatch(ctx());
    expect(w.row?.purge?.requestedAt).to.equal(theirs);
  });
});

describe('userPurge: answers to an earlier request', () => {
  it('each request names itself, and its answer is read only as the answer to that request', async () => {
    const w = world({ purge: { heirUserId: HEIR, requestedAt: NOW.getTime() - 60_000, attempts: 2 } });
    // A failure answered to the request before this one: this one still gets its normal wait.
    w.kv.set(key, JSON.stringify({ state: 'failed', error: 'graph', requestedAt: NOW.getTime() - 3 * 3600_000 }));
    await w.task.runBatch(ctx());
    expect(w.published).to.have.length(0);
    expect(w.row?.purge?.attempts).to.equal(2);
    // Nor does an earlier request's "done" erase the account.
    w.kv.set(key, JSON.stringify({ state: 'done', counts: {}, requestedAt: NOW.getTime() - 3 * 3600_000 }));
    await w.task.runBatch(ctx());
    expect(w.calls).to.not.include('hardDelete');
    w.kv.set(key, JSON.stringify({ state: 'done', counts: {}, requestedAt: NOW.getTime() - 60_000 }));
    await w.task.runBatch(ctx());
    expect(w.calls).to.include('hardDelete');
  });

  it("a retry keeps an answer to its own request that arrives while it is stored", async () => {
    const w = world({ purge: { heirUserId: HEIR, requestedAt: NOW.getTime() - 3 * 3600_000, attempts: 1 } });
    w.kv.set(key, JSON.stringify({ state: 'busy', requestedAt: NOW.getTime() - 3 * 3600_000 }));
    // The outbox delivers the request and the connectors service answers before this batch is done with it.
    w.on.publish = () => {
      w.kv.set(key, JSON.stringify({ state: 'done', counts: {}, requestedAt: NOW.getTime() }));
    };
    await w.task.runBatch(ctx());
    expect(w.kv.has(key)).to.equal(true);
    w.on.publish = undefined;
    await w.task.runBatch(ctx(false, { now: new Date(NOW.getTime() + 60_000) }));
    expect(w.calls).to.include('hardDelete');
    expect(w.published[0]!.payload).to.include({ requestedAt: NOW.getTime() });
  });
});

describe('userPurge: an answer that names no request (from a service that does not echo it)', () => {
  const sent = NOW.getTime() - 60_000;

  it('is read as the answer to the request it found, and not again for the retry sent after it', async () => {
    const w = world({ purge: { heirUserId: HEIR, requestedAt: sent, attempts: 1 } });
    w.kv.set(key, JSON.stringify({ state: 'failed', error: 'graph', at: sent + 1_000 }));
    await w.task.runBatch(ctx());
    expect(w.published, 'a failure is asked again at once').to.have.length(1);
    expect(w.row?.purge).to.include({ requestedAt: NOW.getTime(), attempts: 2 });

    // Later visits, before the retry is answered: the same failure is no failure of the retry.
    for (const after of [15, 30, 45]) {
      await w.task.runBatch(ctx(false, { now: new Date(NOW.getTime() + after * 60_000) }));
    }
    expect(w.published).to.have.length(1);
    expect(w.row?.purge?.attempts).to.equal(2);

    // The retry's own answer, which names no request either, is read.
    w.kv.set(key, JSON.stringify({ state: 'done', counts: {}, at: NOW.getTime() + 50 * 60_000 }));
    await w.task.runBatch(ctx(false, { now: new Date(NOW.getTime() + 60 * 60_000) }));
    expect(w.calls).to.include('hardDelete');
  });

  it('is not read twice either when it does not say when it was written', async () => {
    const w = world({ purge: { heirUserId: HEIR, requestedAt: sent, attempts: 1 } });
    w.kv.set(key, JSON.stringify({ state: 'failed', error: 'graph' }));
    for (const after of [0, 15, 30, 45]) {
      await w.task.runBatch(ctx(false, { now: new Date(NOW.getTime() + after * 60_000) }));
    }
    expect(w.published).to.have.length(1);
    expect(w.row?.purge?.attempts).to.equal(2);
  });

  it("still counts for a request sent after a missing answer's wait", async () => {
    const w = world({ purge: { heirUserId: HEIR, requestedAt: NOW.getTime() - 3 * 3600_000, attempts: 1 } });
    await w.task.runBatch(ctx());
    expect(w.published).to.have.length(1);
    w.kv.set(key, JSON.stringify({ state: 'done', counts: {}, at: NOW.getTime() + 1_000 }));
    await w.task.runBatch(ctx(false, { now: new Date(NOW.getTime() + 60_000) }));
    expect(w.calls).to.include('hardDelete');
  });
});

describe('userPurge: the connectors an answer to an earlier request sent to deletion', () => {
  it('are handed back with the next request, so a delete that failed is told apart from one still running', async () => {
    const w = world({ purge: { heirUserId: HEIR, requestedAt: NOW.getTime() - 3 * 3600_000, attempts: 2 } });
    // A busy answer to the request before this one, still the latest answer when this one's wait is over.
    w.kv.set(key, JSON.stringify({ state: 'busy', deleting: ['c1', 'c2'], requestedAt: NOW.getTime() - 6 * 3600_000 }));
    await w.task.runBatch(ctx());
    expect(w.published).to.have.length(1);
    expect(w.published[0]!.payload).to.deep.include({ connectorDeletes: ['c1', 'c2'] });
  });
});

describe('userPurge: an erase that outruns the batch', () => {
  const answered = { heirUserId: HEIR, requestedAt: NOW.getTime() - 60_000, attempts: 1 };

  it("is charged to the person before the runner saves the batch's attempts", async () => {
    const controller = new AbortController();
    const attempts = new AttemptLedger({}, NOW.getTime());
    const w = world({ purge: answered });
    w.kv.set(key, JSON.stringify({ state: 'done', counts: {} }));
    w.on.erase = () => {
      controller.abort(new Error('batch took too long'));
      // Charged inside the abort itself: the runner saves its state only after its own wait settles.
      expect(attempts.attempts(`user:${U1}`)).to.equal(1);
    };
    await w.task.runBatch(ctx(false, { signal: controller.signal, attempts })).catch(() => undefined);
    expect(attempts.attempts(`user:${U1}`)).to.equal(1);
    expect(w.calls).to.not.include('hardDelete');
  });

  it('a person whose erase keeps outrunning the batch is passed over once their attempts are spent', async () => {
    const attempts = new AttemptLedger({}, NOW.getTime(), { maxAttempts: 2 });
    const w = world({ purge: answered });
    w.kv.set(key, JSON.stringify({ state: 'done', counts: {} }));
    for (let tick = 0; tick < 2; tick += 1) {
      const controller = new AbortController();
      w.on.erase = () => controller.abort(new Error('batch took too long'));
      await w.task.runBatch(ctx(false, { signal: controller.signal, attempts })).catch(() => undefined);
    }
    w.on.erase = undefined;
    const r = await w.task.runBatch(ctx(false, { attempts }));
    expect(r).to.deep.include({ processed: 1, skipped: 1 });
    expect(w.calls.filter((c) => c === 'docs')).to.have.length(2);
  });

  it('a step that fails while the batch is stopped is charged once', async () => {
    const controller = new AbortController();
    const attempts = new AttemptLedger({}, NOW.getTime());
    const w = world({ purge: answered });
    w.kv.set(key, JSON.stringify({ state: 'done', counts: {} }));
    w.on.erase = () => {
      controller.abort(new Error('batch took too long'));
      throw new Error('store down');
    };
    await w.task.runBatch(ctx(false, { signal: controller.signal, attempts })).catch(() => undefined);
    expect(attempts.attempts(`user:${U1}`)).to.equal(1);
  });
});

describe('userPurge: erasing the documents of a batch the runner gave up on', () => {
  beforeEach(() => {
    setUserRepository({ getAny: async () => null } as never);
    setDashboardRepository(noDashboards());
    setItemPinRepository({ erasePerson: async () => 0 } as never);
  });
  afterEach(() => {
    setUserRepository();
    setDashboardRepository();
    setItemPinRepository();
    setConversationRepository();
    setSemanticSearchRepository();
    setActivityRepository();
  });

  it('starts no further delete once the signal aborts', async () => {
    const controller = new AbortController();
    const calls: string[] = [];
    setConversationRepository({
      listOwnedForHandover: async () => [],
      softDeleteByOwner: async () => {
        calls.push('chats');
        controller.abort(new Error('batch took too long'));
        return 0;
      },
    } as never);
    setSemanticSearchRepository({ deleteVisible: async () => void calls.push('searches') } as never);
    setActivityRepository({ deleteForUser: async () => void calls.push('activities') } as never);
    let failed = false;
    await eraseUserDocs(
      { _id: U1, orgId: ORG, email: 'u1@test.local' } as UserDto,
      DELETED,
      controller.signal,
    ).catch(() => {
      failed = true;
    });
    expect(failed).to.equal(true);
    expect(calls).to.deep.equal(['chats']);
  });

  it('takes no further step and starts no erase of dashboards once the signal aborts in their hand-over', async () => {
    const controller = new AbortController();
    const calls: string[] = [];
    setUserRepository({ holdLiveAdmin: async () => true, withAdminLease: async (_o: string, fn: (lease: object) => unknown) => fn({ confirm: async () => true }), getAny: async () => null, listAdminIds: async () => [HEIR], listLiveByIds: async () => [{ _id: HEIR }] } as never);
    setDashboardRepository(
      noDashboards({
        list: async () => ({ rows: [], total: 1 }),
        handOver: async () => (calls.push('hand-over'), controller.abort(new Error('batch took too long')), 1),
        erasePerson: async () => (calls.push('erase'), 0),
      }),
    );
    const user = { _id: U1, orgId: ORG, email: 'u1@test.local', purge: { heirUserId: HEIR } } as UserDto;
    const failed = await eraseUserDocs(user, DELETED, controller.signal).catch((e: Error) => e.message);
    expect(failed).to.equal('batch took too long');
    expect(calls).to.deep.equal(['hand-over']);
    let told: AbortSignal | undefined;
    setDashboardRepository(noDashboards({ erasePerson: async (_o, _u, signal) => { told = signal; throw new Error('store down'); } }));
    const other = new AbortController();
    await eraseUserDocs(user, DELETED, other.signal).catch(() => undefined);
    expect(told, 'the erase stops between its steps by the same signal').to.equal(other.signal);
  });

  it('erases no chat when it cannot tell which ones others can open', async () => {
    const calls: string[] = [];
    setConversationRepository({
      listOwnedForHandover: async () => { throw new Error('no answer'); },
      softDeleteByOwner: async () => void calls.push('chats'),
    } as never);
    const failed = await eraseUserDocs({ _id: U1, orgId: ORG, email: 'u1@test.local' } as UserDto, DELETED).catch((e: Error) => e.message);
    expect(failed).to.equal('no answer');
    expect(calls).to.deep.equal([]);
  });

  it('hands its signal to the settlement of the projects', async () => {
    const controller = new AbortController();
    const settle = sinon.stub(lifecycle, 'settleProjectsForDataDelete').callsFake(async () => {
      controller.abort(new Error('batch took too long'));
      return { transferred: 0, deleted: 0 };
    });
    const calls: string[] = [];
    setConversationRepository({ listOwnedForHandover: async () => [], softDeleteByOwner: async () => void calls.push('chats') } as never);
    try {
      let failed = false;
      await eraseUserDocs(
        { _id: U1, orgId: ORG, email: 'u1@test.local', purge: { deleteData: true, heirUserId: HEIR } } as UserDto,
        DELETED,
        controller.signal,
      ).catch(() => {
        failed = true;
      });
      expect(settle.firstCall.args).to.deep.equal([ORG, U1, HEIR, controller.signal]);
      expect(failed).to.equal(true);
      expect(calls).to.deep.equal([]);
    } finally {
      settle.restore();
    }
  });

  it('the task hands its signal to the erase', async () => {
    const controller = new AbortController();
    let seen: AbortSignal | undefined;
    const w = world({ purge: { heirUserId: HEIR, requestedAt: NOW.getTime() - 60_000, attempts: 1 } });
    w.kv.set(key, JSON.stringify({ state: 'done', counts: {} }));
    const task = createUserPurgeTask(
      { get: async <T>() => w.kv.get(key) as T, delete: async () => undefined },
      {
        settleChats: async () => [],
        changing: async () => false,
        orgs: async () => [ORG],
        heirOf: async () => HEIR,
        users: () => ({
          stampDeletedAt: async () => 0,
          listPurgeDue: async () => [w.row!],
          getAny: async () => w.row,
          holdRemoved: async () => w.row?.purge ?? null,
          setPurgeState: async () => true,
          hardDeleteIfStillDeleted: async () => true,
        }),
        eraseDocs: async (_u, _d, signal) => {
          seen = signal;
        },
        hooks: { eligible: () => true, deleteCredential: async () => undefined, afterPurge: async () => undefined },
      },
    );
    await task.runBatch(ctx(false, { signal: controller.signal }));
    expect(seen).to.equal(controller.signal);
  });
});

describe("userPurge: the person's own documents", () => {
  beforeEach(() => {
    setUserRepository({ getAny: async () => null } as never);
    setDashboardRepository(noDashboards());
    setItemPinRepository({ erasePerson: async () => 0 } as never);
  });
  afterEach(() => {
    setUserRepository();
    setDashboardRepository();
    setItemPinRepository();
    setConversationRepository();
    setSemanticSearchRepository();
    setActivityRepository();
    setAgentCallEraser();
    setResetLinkRepository();
    setOAuthTokenRepository();
    setSessionFamilyRepository();
    setPictureRepository();
    setSlackUserLinkRepository();
  });

  it('hands the dashboards left to an admin of that moment, only those a living person reads when the data is to be deleted, before the erase', async () => {
    const [stillThere, gone, other] = ['65a0000000000000000000c1', '65a0000000000000000000c2', '65a0000000000000000000b2'];
    const run = async (purge: UserPurgeState, admins: string[]): Promise<{ failed: unknown; calls: unknown[][] }> => {
      const calls: unknown[][] = [];
      setUserRepository({
        holdLiveAdmin: async () => true,
        withAdminLease: async (_o: string, fn: (lease: object) => unknown) => fn({ confirm: async () => true }),
        getAny: async () => null,
        listAdminIds: async () => admins,
        listLiveByIds: async (_o: string, ids: string[]) => ids.filter((id) => id !== gone).map((_id) => ({ _id })),
      } as never);
      setDashboardRepository(
        noDashboards({
          list: async () => ({ rows: [], total: 2 }),
          readersOf: async () => [stillThere, gone],
          // two steps, then none is left
          handOver: async (...args) => (calls.push(['handOver', ...args.slice(0, 4)]) < 3 ? 1 : 0),
          forgetPerson: async (...args) => (calls.push(['forgetPerson', ...args.slice(0, 2)]), 0),
          erasePerson: async (...args) => {
            calls.push(['erasePerson', ...args.slice(0, 2)]);
            throw new Error('store down');
          },
        }),
      );
      const settle = sinon.stub(lifecycle, 'settleProjectsForDataDelete').resolves({ transferred: 0, deleted: 0 });
      setConversationRepository({ listOwnedForHandover: async () => [] } as never);
      const failed = await eraseUserDocs({ _id: U1, orgId: ORG, email: 'u1@test.local', purge } as UserDto, DELETED).catch((e: Error) => e.message);
      settle.restore();
      return { failed, calls };
    };
    const erase = ['erasePerson', ORG, U1];
    // until none is left; then the person is taken out of all of them, and it looks once more for what came back meanwhile
    const steps = (heir: string, which: unknown): unknown[][] => {
      const step = ['handOver', ORG, U1, heir, which];
      return [step, step, step, ['forgetPerson', ORG, U1], step];
    };
    // the erase fails with it, so the account stays for the next run
    expect(await run({ heirUserId: HEIR }, [HEIR, other])).to.deep.equal({ failed: 'store down', calls: [...steps(HEIR, 'all'), erase] });
    expect((await run({ heirUserId: HEIR }, [other])).calls, 'the one it named is no admin any more').to.deep.equal([...steps(other, 'all'), erase]);
    expect((await run({ heirUserId: HEIR, deleteData: true }, [HEIR])).calls).to.deep.equal([...steps(HEIR, { readBy: [stillThere] }), erase]);
    expect(await run({ heirUserId: HEIR }, [])).to.deep.equal({ failed: 'No admin is there to take the dashboards over', calls: [] });
  });

  it('erases dashboards, pins, chats, searches, activities, token calls, used reset links, revoked access tokens, sign-ins, picture and Slack links of the person, in their org', async () => {
    const calls: string[] = [];
    const note = (name: string) => async (...args: unknown[]) => {
      calls.push(`${name}:${String(args[0])}:${String(args[1])}`);
      return 0;
    };
    setDashboardRepository(noDashboards({ erasePerson: note('dashboards') }));
    setItemPinRepository({ erasePerson: note('pins') } as never);
    setConversationRepository({ listOwnedForHandover: async () => [], softDeleteByOwner: note('chats') } as never);
    setSemanticSearchRepository({ deleteVisible: note('searches') } as never);
    setActivityRepository({ deleteForUser: note('activities') } as never);
    setAgentCallEraser(note('agentCalls'));
    setResetLinkRepository({ deleteForUser: note('resetLinks') } as never);
    setOAuthTokenRepository({ deleteRevokedAccessForUser: note('accessTokens') } as never);
    setSessionFamilyRepository({ deleteForUser: note('sessions') } as never);
    setPictureRepository({ remove: note('picture') } as never);
    setSlackUserLinkRepository({ removeForUser: note('slack') } as never);

    await eraseUserDocs({ _id: U1, orgId: ORG, email: 'u1@test.local' } as UserDto, DELETED);

    expect(calls).to.deep.equal(
      ['dashboards', 'pins', 'chats', 'searches', 'activities', 'agentCalls', 'resetLinks', 'accessTokens', 'sessions', 'picture', 'slack'].map((n) => `${n}:${ORG}:${U1}`),
    );
  });
});
