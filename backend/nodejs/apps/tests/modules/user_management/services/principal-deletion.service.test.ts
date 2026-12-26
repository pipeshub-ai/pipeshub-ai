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
} from '../../../../src/modules/user_management/services/principal-deletion.service';
import { Users } from '../../../../src/modules/user_management/schema/users.schema';
import type { UserDto } from '../../../../src/libs/repositories/user';
import { MongoUserRepository } from '../../../../src/libs/repositories/user/mongo';
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema';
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
  afterEach(() => sinon.restore());

  describe('handOverUser', () => {
    const REMOVAL = { onlyMember: true, onlyLive: true, heirUserId: ADMIN };
    const GONE = { _id: USER, orgId: ORG, isDeleted: true } as UserDto;
    let remove: sinon.SinonStub;
    let hold: sinon.SinonStub;
    beforeEach(() => {
      hold = sinon.stub(MongoUserRepository.prototype, 'holdLiveAdmin').resolves(true);
      remove = sinon.stub(MongoUserRepository.prototype, 'markDeleted').resolves(GONE);
    });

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
      const onRemoved = sinon.stub().resolves();

      expect(await svc.handOverUser(ORG, USER, BY, REMOVAL, onRemoved)).to.equal(GONE);
      expect(onRemoved.calledOnceWithExactly(TX) && onRemoved.calledAfter(remove), 'in the transaction, after the removal').to.equal(true);
      expect(remove.firstCall.args).to.deep.equal([ORG, USER, REMOVAL, TX]);
      expect(remove.calledBefore(find), 'who is in the chats is read in the transaction').to.equal(true);
      expect(find.firstCall.args[2]).to.deep.equal({ session: TX });
      expect(findAdmin.firstCall.args[2]).to.deep.equal({ session: TX });
      expect(remove.calledBefore(updates), 'the account first').to.equal(true);
      expect(workspaces.retireRoots.firstCall.args, "the moved conversation's workspace is retired in the same transaction").to.deep.equal([
        ORG,
        [String(sharedOne._id)],
        ADMIN,
        NOW,
        TX,
      ]);
      // The moved conversation's turns that name no author keep the user as their author, for the memory parts registry.
      expect(stamped.callCount).to.equal(1);
      expect(remove.calledBefore(stamped), 'the account first').to.equal(true);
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
      expect(stamped.firstCall.calledBefore(moved!), 'stamped before the owner changes').to.equal(true);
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

    it('hands the shared ones to an admin it holds: one demoted meanwhile is passed over', async () => {
      const next = new Types.ObjectId().toHexString();
      const sharedOne = owned(true);
      sinon.stub(ChatSession, 'find').returns(query([sharedOne]));
      sinon.stub(Users, 'findOne')
        .onFirstCall().returns(query({ _id: new Types.ObjectId(ADMIN) }))
        .onSecondCall().returns(query({ _id: new Types.ObjectId(next) }));
      hold.onFirstCall().resolves(false);
      sinon.stub(ChatSession, 'updateMany').resolves({} as never);
      sinon.stub(ChatSessionMessage.collection, 'updateMany').resolves({} as never);
      const jobs = jobsStub();
      const { svc } = service(jobs);

      expect(await svc.handOverUser(ORG, USER, BY, REMOVAL)).to.equal(GONE);

      expect(hold.args).to.deep.equal([[ORG, ADMIN, TX], [ORG, next, TX]]);
      expect(jobs.requestUser.firstCall.args[0].transfers).to.deep.equal([{ sessionId: String(sharedOne._id), to: next }]);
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
      expect(await svc.handOverUser(ORG, USER, BY, REMOVAL)).to.equal(GONE);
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
      const jobs = jobsStub();
      const { svc, sessions, workspaces } = service(jobs);
      expect(await svc.handOverUser(ORG, USER, BY, REMOVAL)).to.equal(GONE);
      expect(sessions.enqueueMany.firstCall.args[0]).to.have.length(1);
      expect(jobs.requestUser.firstCall.args[0].transfers).to.deep.equal([]);
      expect(findAdmin.called).to.equal(false);
      expect(workspaces.retireRoots.called).to.equal(false);
    });

    it('an account that is not removed (made an admin, or removed already): null, and no chat is written', async () => {
      sinon.stub(ChatSession, 'find').returns(query([owned(false)]));
      const updates = sinon.stub(ChatSession, 'updateMany');
      remove.resolves(null);
      const jobs = jobsStub();
      const { svc, sessions, workspaces } = service(jobs);
      const onRemoved = sinon.stub().resolves();
      expect(await svc.handOverUser(ORG, USER, BY, REMOVAL, onRemoved)).to.equal(null);
      expect(onRemoved.called).to.equal(false);
      expect(updates.called || sessions.enqueueMany.called || jobs.requestUser.called || workspaces.retireRoots.called).to.equal(false);
    });

    it('shared conversations and no other active admin: refused with its reason code in the transaction, no chat written', async () => {
      sinon.stub(ChatSession, 'find').returns(query([owned(true)]));
      sinon.stub(Users, 'findOne').returns(query(null));
      const updates = sinon.stub(ChatSession, 'updateMany');
      const jobs = jobsStub();
      const { svc } = service(jobs);
      const refused = await svc.handOverUser(ORG, USER, BY, REMOVAL).catch((error: unknown) => error);
      expect(refused).to.be.instanceOf(NoAdminForHandoverError);
      expect((refused as NoAdminForHandoverError).statusCode).to.equal(400);
      expect(JSON.stringify(refused)).to.include(NO_ADMIN_FOR_HANDOVER);
      expect(updates.called).to.equal(false);
      expect(jobs.requestUser.called).to.equal(false);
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
