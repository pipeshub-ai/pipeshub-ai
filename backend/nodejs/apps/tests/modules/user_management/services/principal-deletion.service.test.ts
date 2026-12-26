/**
 * CLEANUP-G2: what a user deletion does inside the request, in
 * one transaction (the durable job runs the rest; its Mongo proof is
 * principal-erasure.mongo.itest.ts). The Mongoose models are stubbed; the
 * transaction runs its work once with a marker session.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { Types } from 'mongoose';
import {
  earliestActiveAdmin,
  NO_ADMIN_FOR_HANDOVER,
  NoAdminForHandoverError,
  PrincipalDeletionService,
  passOnConversations,
} from '../../../../src/modules/user_management/services/principal-deletion.service';
import { Users } from '../../../../src/modules/user_management/schema/users.schema';
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema';
import { setConversationRepository } from '../../../../src/libs/repositories/conversation';
import { setProjectRepository } from '../../../../src/libs/repositories/project';
import { setUserRepository } from '../../../../src/libs/repositories/user';
import { ChatSessionMessage } from '../../../../src/modules/enterprise_search/schema/chat.session.message.schema';
import type { PrincipalErasureJob } from '../../../../src/modules/agent-harness/domain/principal-erasure';

const ORG = new Types.ObjectId().toHexString();
const USER = new Types.ObjectId().toHexString();
const ADMIN = new Types.ObjectId().toHexString();
const BY = new Types.ObjectId().toHexString();
const NOW = 1_800_000_000_000;
const TX = { marker: 'tx' } as never;

const query = (value: unknown) => {
  const chain = {
    sort: () => chain,
    batchSize: () => chain,
    select: () => chain,
    read: () => chain,
    session: () => chain,
    lean: () => Promise.resolve(value),
  };
  return chain as never;
};

const jobsStub = (found: Partial<PrincipalErasureJob> | null = null) => ({
  now: sinon.stub().resolves(NOW),
  requestOrg: sinon.stub().resolves(true),
  requestUser: sinon.stub().resolves(),
  findOrg: sinon.stub().resolves(found),
  cancelOrg: sinon.stub().resolves(true),
  due: sinon.stub().resolves([]),
  writeProgress: sinon.stub().resolves(true),
  remove: sinon.stub().resolves(),
});

const service = (
  jobs: ReturnType<typeof jobsStub>,
  sessions = { enqueue: sinon.stub().resolves(true), enqueueMany: sinon.stub().resolvesArg(0), find: sinon.stub().resolves(null) },
) => {
  const transaction = sinon.spy(<T>(work: (tx: never) => Promise<T>) => work(TX));
  const workspaces = { retireRoots: sinon.stub().resolves(1) };
  return {
    sessions,
    transaction,
    workspaces,
    svc: new PrincipalDeletionService(jobs as never, sessions as never, transaction as never, workspaces),
  };
};

describe('CLEANUP-G2 PrincipalDeletionService', () => {
  afterEach(() => {
    sinon.restore();
    setProjectRepository();
    setUserRepository();
    setConversationRepository();
  });

  describe('handOverUser', () => {
    const owned = (shared: boolean) => ({
      _id: new Types.ObjectId(),
      isShared: shared,
      sharedWith: shared ? [{ userId: new Types.ObjectId(ADMIN) }, { userId: new Types.ObjectId() }] : [],
    });

    it("erases the private conversations and moves the shared ones to the earliest active admin, with the user's job", async () => {
      const mine = owned(false);
      const sharedOne = owned(true);
      const sharedFlagOnly = { _id: new Types.ObjectId(), isShared: true, sharedWith: [] };
      const find = sinon.stub(ChatSession, 'find');
      find.onFirstCall().returns(query([mine, sharedOne, sharedFlagOnly]));
      find.onSecondCall().returns(query([{ _id: sharedOne._id }]));
      // `markDeletedForErasure` reads the ones not deleted yet, for their change rows.
      find.onThirdCall().returns(query([{ _id: mine._id }, { _id: sharedFlagOnly._id }]));
      const findAdmin = sinon.stub(Users, 'findOne').returns(query({ _id: new Types.ObjectId(ADMIN) }));
      const updates = sinon.stub(ChatSession, 'updateMany').resolves({} as never);
      const stamped = sinon.stub(ChatSessionMessage.collection, 'updateMany').resolves({} as never);
      const jobs = jobsStub();
      const { svc, sessions, workspaces } = service(jobs);

      expect(await svc.handOverUser(ORG, USER, BY)).to.deep.equal({ erased: 2, transferred: 1 });
      expect(workspaces.retireRoots.firstCall.args, "the moved conversation's workspace is retired in the same transaction").to.deep.equal([
        ORG,
        [String(sharedOne._id)],
        ADMIN,
        NOW,
        TX,
      ]);
      // The moved conversation's turns that name no author keep the user as their author, for the memory parts registry.
      expect(stamped.callCount).to.equal(1);
      const [which, stamp, stampOptions] = stamped.firstCall.args as unknown as [Record<string, unknown>, unknown, unknown];
      expect((which['sessionId'] as { $in: unknown[] }).$in.map(String)).to.deep.equal([String(sharedOne._id)]);
      expect(JSON.stringify(stamp)).to.contain(`"partAuthorId":"${USER}"`);
      expect(stampOptions).to.deep.equal({ session: TX });

      const [adminFilter] = findAdmin.firstCall.args as unknown as [Record<string, unknown>];
      expect(adminFilter).to.deep.include({ role: 'admin', isDeleted: false, isDisabled: { $ne: true }, kind: { $ne: 'service' } });
      expect(String((adminFilter['_id'] as { $ne: unknown }).$ne)).to.equal(USER);
      // Two writes: the shared ones move, the private ones are marked. Both in the one transaction, so neither stands
      // without the other.
      expect(updates.callCount).to.equal(2);
      for (const call of updates.getCalls()) expect(call.args[2]).to.deep.include({ session: TX });
      const idsOf = (call: sinon.SinonSpyCall) => (call.args[0] as unknown as { _id: { $in: unknown[] } })._id.$in.map(String);
      const moved = updates.getCalls().find((call) => idsOf(call).includes(String(sharedOne._id)));
      expect(idsOf(moved!)).to.deep.equal([String(sharedOne._id)]);
      const [{ $set: change }] = moved!.args[1] as unknown as [{ $set: Record<string, unknown> }];
      expect(String(change['userId'])).to.equal(ADMIN);
      expect(String(change['initiator'])).to.equal(ADMIN);
      expect(change).to.have.property('sharedWith');
      // The leaver's archive of a moved chat becomes the next owner's; anyone else's stays theirs.
      const [archivedByLeaver, next, otherwise] = (change['archivedBy'] as { $cond: [{ $eq: [string, unknown] }, unknown, string] }).$cond;
      expect(archivedByLeaver.$eq.map(String)).to.deep.equal(['$archivedBy', USER]);
      expect(String(next)).to.equal(ADMIN);
      expect(otherwise).to.equal('$archivedBy');
      // The same write notes whose the chat was, so it can't move without that.
      const note = (change['metadata'] as { $mergeObjects: [string, { handedOver: { $concatArrays: [unknown, unknown] } }] }).$mergeObjects[1];
      expect(note.handedOver.$concatArrays[1]).to.deep.equal([{ from: USER, seq: { $ifNull: ['$nextSeq', 0] } }]);
      const marked = updates.getCalls().find((call) => !idsOf(call).includes(String(sharedOne._id)))!;
      expect(idsOf(marked)).to.deep.equal([String(mine._id), String(sharedFlagOnly._id)]);
      // An erasure already asked for keeps its time, as on PostgreSQL (`markDeletedForErasure`).
      expect(marked.args[1]).to.deep.equal([{ $set: { isDeleted: true, erasureRequestedAt: { $ifNull: ['$erasureRequestedAt', NOW] } } }]);
      expect(sessions.enqueue.called).to.equal(false);
      expect(sessions.enqueueMany.callCount).to.equal(1);
      const [requests, tx] = sessions.enqueueMany.firstCall.args as [Array<{ sessionId: string }>, unknown];
      expect(requests.map((request) => request.sessionId)).to.deep.equal([String(mine._id), String(sharedFlagOnly._id)]);
      expect(requests[0]).to.deep.include({ orgId: ORG, reason: 'user_delete', by: `p_${BY}` });
      expect(tx).to.equal(TX);
      expect(jobs.requestUser.firstCall.args).to.deep.equal([
        { orgId: ORG, userId: USER, by: `p_${BY}`, requestedAt: NOW, transfers: [{ sessionId: String(sharedOne._id), to: ADMIN }] },
        TX,
      ]);
    });

    it('a shared conversation another deletion moved first is neither retired nor journaled again', async () => {
      const sharedOne = owned(true);
      const find = sinon.stub(ChatSession, 'find');
      find.onFirstCall().returns(query([sharedOne]));
      // In the transaction it is no longer the user's: the other deletion's transfer committed first.
      find.onSecondCall().returns(query([]));
      sinon.stub(Users, 'findOne').returns(query({ _id: new Types.ObjectId(ADMIN) }));
      const updates = sinon.stub(ChatSession, 'updateMany').resolves({} as never);
      const jobs = jobsStub();
      const { svc, workspaces } = service(jobs);
      expect(await svc.handOverUser(ORG, USER, BY)).to.deep.equal({ erased: 0, transferred: 0 });
      const [filter] = find.secondCall.args as unknown as [Record<string, unknown>];
      expect(String(filter['userId'])).to.equal(USER);
      expect(updates.called).to.equal(false);
      expect(workspaces.retireRoots.called).to.equal(false);
      expect(jobs.requestUser.firstCall.args[0]).to.deep.include({ transfers: [] });
    });

    it('a user with only private conversations needs no admin', async () => {
      sinon.stub(ChatSession, 'find').returns(query([owned(false)]));
      const findAdmin = sinon.stub(Users, 'findOne');
      sinon.stub(ChatSession, 'updateMany').resolves({} as never);
      const { svc, workspaces } = service(jobsStub());
      expect(await svc.handOverUser(ORG, USER, BY)).to.deep.equal({ erased: 1, transferred: 0 });
      expect(findAdmin.called).to.equal(false);
      expect(workspaces.retireRoots.called).to.equal(false);
    });

    it('shared conversations and no other active admin: refused with its reason code, nothing written', async () => {
      sinon.stub(ChatSession, 'find').returns(query([owned(true)]));
      sinon.stub(Users, 'findOne').returns(query(null));
      const updates = sinon.stub(ChatSession, 'updateMany');
      const jobs = jobsStub();
      const { svc, transaction } = service(jobs);
      const refused = await svc.handOverUser(ORG, USER, BY).catch((error: unknown) => error);
      expect(refused).to.be.instanceOf(NoAdminForHandoverError);
      expect((refused as NoAdminForHandoverError).statusCode).to.equal(400);
      expect(JSON.stringify(refused)).to.include(NO_ADMIN_FOR_HANDOVER);
      expect(transaction.called).to.equal(false);
      expect(updates.called).to.equal(false);
      expect(jobs.requestUser.called).to.equal(false);
    });

    describe('a conversation open to a project', () => {
      const [HEIR, OWNER, PROJECT, READER] = Array.from({ length: 4 }, () => new Types.ObjectId().toHexString()) as [string, string, string, string];
      const reader = { principalType: 'user', principalId: READER, role: 'viewer' };
      /** What becomes of the person's one conversation in the project: its receiver, 'erased', 'left', or the refusal. */
      const outcome = async (
        project: Record<string, unknown> | null,
        { shared = false, owner = { isDeleted: false } as object | null, admin = true, check = false } = {},
      ): Promise<unknown> => {
        const chat = { ...owned(shared), projectId: new Types.ObjectId(PROJECT), projectVisibility: 'project' };
        sinon.stub(ChatSession, 'find').returns(query([chat]));
        sinon.stub(Users, 'findOne').returns(query(admin ? { _id: new Types.ObjectId(ADMIN) } : null));
        const writes = sinon.stub(ChatSession, 'updateMany').resolves({} as never);
        sinon.stub(ChatSessionMessage.collection, 'updateMany').resolves({} as never);
        setProjectRepository({
          getLive: async (id: string) => (project && id === PROJECT ? { _id: PROJECT, orgId: ORG, visibility: 'private', members: [reader], ...project } : null),
        } as never);
        setUserRepository({ getAny: async (org: string) => (org === ORG ? owner : null) } as never);
        const jobs = jobsStub();
        const { svc } = service(jobs);
        try {
          if (check) {
            await svc.assertHandOverPossible(ORG, USER);
            return 'possible';
          }
          await svc.handOverUser(ORG, USER, BY);
          const [moved] = (jobs.requestUser.firstCall.args[0] as { transfers: Array<{ to: string }> }).transfers;
          return moved?.to ?? (writes.called ? 'erased' : 'left');
        } catch (error) {
          expect(writes.called, 'nothing written').to.equal(false);
          expect(jobs.requestUser.called).to.equal(false);
          return (error as Error).constructor;
        } finally {
          sinon.restore();
        }
      };

      it('goes to whoever holds the project, not to the oldest admin', async () => {
        expect(await outcome({ userId: HEIR }), 'their own project, handed over before').to.equal(HEIR);
        expect(await outcome({ userId: OWNER, members: [] }), "someone else's project").to.equal(OWNER);
        expect(await outcome({ userId: OWNER }, { shared: true }), 'shared with named people as well').to.equal(OWNER);
        expect(await outcome({ userId: OWNER }, { owner: { isDeleted: false, isDisabled: true } }), 'a deactivated owner').to.equal(OWNER);
      });

      it('is erased as a private one when nobody else can open the project', async () => {
        expect(await outcome({ userId: USER, members: [] })).to.equal('erased');
        expect(await outcome(null), 'a deleted project').to.equal('erased');
        expect(await outcome({ userId: OWNER, orgId: new Types.ObjectId().toHexString() }), "another org's project").to.equal('erased');
        expect(await outcome({ userId: USER, members: [] }, { shared: true }), 'but shared with named people').to.equal(ADMIN);
      });

      it('stays as it is while the project has no owner, and never stops the removal', async () => {
        for (const access of [{}, { members: [], visibility: 'org' }, { members: [{ principalType: 'team', principalId: 't', role: 'viewer' }] }])
          expect(await outcome({ userId: USER, ...access }), 'not handed over').to.equal('left');
        expect(await outcome({ userId: OWNER }, { owner: { isDeleted: true } }), 'a removed owner').to.equal('left');
        expect(await outcome({ userId: OWNER }, { owner: null }), 'an owner this org does not have').to.equal('left');
        expect(await outcome({ userId: OWNER }, { owner: null, shared: true, admin: false }), 'shared with named people as well').to.equal('left');
        expect(await outcome({ userId: USER }, { check: true, admin: false })).to.equal('possible');
        expect(await outcome({ userId: OWNER }, { check: true, owner: null })).to.equal('possible');
        expect(await outcome({ userId: USER, members: [] }, { check: true, shared: true, admin: false })).to.equal(NoAdminForHandoverError);
      });

      it('long after the removal, a project only its owner can open names nobody: the conversation is left', async () => {
        const moves = async (members: unknown[]) => {
          const moved: unknown[][] = [];
          sinon.stub(process, 'env').value({ ...process.env, REPLICA_SET_AVAILABLE: 'false', DOC_STORE: 'mongo' });
          setConversationRepository({
            listOwnedForHandover: async () => [{ sessionId: 's1', shared: false, projectId: PROJECT }],
            transferOwners: async (...args: unknown[]) => { moved.push(args); return args[1]; },
          } as never);
          setProjectRepository({ getLive: async () => ({ _id: PROJECT, orgId: ORG, userId: HEIR, visibility: 'private', members }) } as never);
          setUserRepository({ getAny: async () => ({ isDeleted: false }) } as never);
          return { left: await passOnConversations(ORG, USER), moved };
        };
        expect(await moves([])).to.deep.equal({ left: ['s1'], moved: [] });
        sinon.restore();
        expect(await moves([reader])).to.deep.equal({ left: [], moved: [[ORG, ['s1'], USER, HEIR]] });
      });

      it("long after the removal too, the moved conversation's workspace is retired in the transaction that moves it, with the job that opens it", async () => {
        sinon.stub(process, 'env').value({ ...process.env, REPLICA_SET_AVAILABLE: 'true', DOC_STORE: 'mongo' });
        let owned = ['s1', 's2'];
        const transferOwners = sinon.stub().callsFake(async (_org: string, ids: string[]) => {
          // Another purge moved s2 between the read and this transaction.
          const moved = ids.filter((id) => id !== 's2');
          owned = [];
          return moved;
        });
        setConversationRepository({
          listOwnedForHandover: async () => owned.map((sessionId) => ({ sessionId, shared: false, projectId: PROJECT })),
          transferOwners,
        } as never);
        setProjectRepository({ getLive: async () => ({ _id: PROJECT, orgId: ORG, userId: HEIR, visibility: 'private', members: [reader] }) } as never);
        setUserRepository({ getAny: async () => ({ isDeleted: false }) } as never);
        const jobs = jobsStub();
        const { svc, transaction, workspaces } = service(jobs);

        expect(await passOnConversations(ORG, USER, () => svc)).to.deep.equal([]);
        expect(await passOnConversations(ORG, USER, () => svc), 'again: nothing left').to.deep.equal([]);
        expect(transaction.callCount).to.equal(1);
        expect(transferOwners.firstCall.args.slice(0, 4)).to.deep.equal([ORG, ['s1', 's2'], USER, HEIR]);
        expect(workspaces.retireRoots.args).to.deep.equal([[ORG, ['s1'], HEIR, NOW, TX]]);
        expect(jobs.requestUser.args).to.deep.equal([
          [{ orgId: ORG, userId: USER, by: 'p_system_retention', requestedAt: NOW, transfers: [{ sessionId: 's1', to: HEIR }], chatsOnly: true }, TX],
        ]);
      });

      it('a read that gives no answer changes nothing', async () => {
        sinon.stub(ChatSession, 'find').returns(query([{ ...owned(false), projectId: new Types.ObjectId(PROJECT), projectVisibility: 'project' }]));
        setProjectRepository({ getLive: async () => { throw new Error('no answer'); } } as never);
        const jobs = jobsStub();
        const { svc, transaction } = service(jobs);
        const failed = await svc.handOverUser(ORG, USER, BY).catch((error: Error) => error.message);
        expect(failed).to.equal('no answer');
        expect(transaction.called).to.equal(false);
      });
    });
  });

  it('earliestActiveAdmin: the oldest account first, then the lowest id; null when there is none', async () => {
    const sort = sinon.stub();
    const chain = { sort, select: () => chain, read: () => chain, lean: () => Promise.resolve({ _id: new Types.ObjectId(ADMIN) }) };
    sort.returns(chain);
    sinon.stub(Users, 'findOne').returns(chain as never);
    expect(await earliestActiveAdmin(ORG, USER)).to.equal(ADMIN);
    expect(sort.firstCall.args).to.deep.equal([{ createdAt: 1, _id: 1 }]);
    sinon.restore();
    sinon.stub(Users, 'findOne').returns(query(null));
    expect(await earliestActiveAdmin(ORG, USER)).to.equal(null);
  });
});
