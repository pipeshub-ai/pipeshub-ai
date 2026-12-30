import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import { Project } from '../../../../src/modules/projects/schema/project.schema';
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema';
import { ForbiddenError } from '../../../../src/libs/errors/http.errors';
import { VersionConflictError } from '../../../../src/libs/repositories/errors';
import { MongoProjectRepository } from '../../../../src/libs/repositories/project/mongo';
import { itAsOrg } from '../../../helpers/request-org-context';

const SERVICE = '../../../../src/modules/projects/services/project.service';

const ORG_ID = new mongoose.Types.ObjectId().toString();
// The services act for the org the request runs as.
const it = itAsOrg(ORG_ID);
const OWNER_ID = new mongoose.Types.ObjectId().toString();
const MEMBER_ID = new mongoose.Types.ObjectId().toString();

function makeProjectDoc(overrides: Record<string, any> = {}): any {
  const doc: any = {
    _id: new mongoose.Types.ObjectId(),
    orgId: new mongoose.Types.ObjectId(ORG_ID),
    userId: new mongoose.Types.ObjectId(OWNER_ID),
    members: [],
    visibility: 'private',
    isDeleted: false,
    ...overrides,
  };
  doc.increment = sinon.stub().returnsThis();
  doc.save = sinon.stub().resolvesThis();
  return doc;
}

function makeSession() {
  const session: any = {
    startTransaction: sinon.stub(),
    commitTransaction: sinon.stub().resolves(),
    abortTransaction: sinon.stub().resolves(),
    endSession: sinon.stub().resolves(),
  };
  // The unit of work runs the callback through the driver's withTransaction:
  // commit when it returns, abort and rethrow when it throws.
  session.withTransaction = async (fn: () => Promise<unknown>) => {
    session.startTransaction();
    try {
      const result = await fn();
      await session.commitTransaction();
      return result;
    } catch (error) {
      await session.abortTransaction();
      throw error;
    }
  };
  return session;
}

describe('ProjectService.softDelete on a replica set', () => {
  // The service reads REPLICA_SET_AVAILABLE when it loads, so load a copy with it set.
  let ProjectService: typeof import('../../../../src/modules/projects/services/project.service').ProjectService;
  const previousEnv = process.env.REPLICA_SET_AVAILABLE;
  const resolved = require.resolve(SERVICE);
  const previousModule = require.cache[resolved];

  before(() => {
    process.env.REPLICA_SET_AVAILABLE = 'true';
    delete require.cache[resolved];
    ProjectService = require(SERVICE).ProjectService;
  });

  after(() => {
    if (previousEnv === undefined) {
      delete process.env.REPLICA_SET_AVAILABLE;
    } else {
      process.env.REPLICA_SET_AVAILABLE = previousEnv;
    }
    // Put the original copy back rather than just evicting ours: modules that
    // already imported it keep that reference, and a later test file stubbing
    // a freshly loaded third copy would not reach them.
    if (previousModule) {
      require.cache[resolved] = previousModule;
    } else {
      delete require.cache[resolved];
    }
  });

  // The chats a deletion marks, read in the transaction for their change rows, and the chats its write took, read
  // back after it in the same transaction: none here.
  beforeEach(() => sinon.stub(ChatSession, 'find').returns({ lean: () => Promise.resolve([]) } as never));
  afterEach(() => sinon.restore());

  it('soft-deletes the chats of the project and marks the project deleted inside one committed transaction', async () => {
    const project = makeProjectDoc();
    const session = makeSession();
    sinon.stub(Project, 'findOne').resolves(project);
    sinon.stub(mongoose, 'startSession').resolves(session as any);
    const updateManyStub = sinon.stub(ChatSession, 'updateMany').resolves({} as any);

    await ProjectService.softDelete(ORG_ID, OWNER_ID, project._id.toString());

    expect(updateManyStub.firstCall.args[2]).to.deep.equal({ session });
    expect(project.save.firstCall.args[0]).to.deep.equal({ session });
    expect(project.isDeleted).to.equal(true);
    expect(project.deletedBy.toString()).to.equal(OWNER_ID);
    sinon.assert.callOrder(
      session.startTransaction,
      updateManyStub,
      project.save,
      session.commitTransaction,
      session.endSession,
    );
    expect(session.abortTransaction.called).to.equal(false);
  });

  it('aborts, rethrows the original error, and still ends the session when the save fails', async () => {
    const project = makeProjectDoc();
    const saveError = new Error('write conflict');
    project.save = sinon.stub().rejects(saveError);
    const session = makeSession();
    sinon.stub(Project, 'findOne').resolves(project);
    sinon.stub(mongoose, 'startSession').resolves(session as any);
    sinon.stub(ChatSession, 'updateMany').resolves({} as any);

    let caught: unknown;
    try {
      await ProjectService.softDelete(ORG_ID, OWNER_ID, project._id.toString());
    } catch (error) {
      caught = error;
    }

    expect(caught).to.equal(saveError);
    expect(session.abortTransaction.calledOnce).to.equal(true);
    expect(session.commitTransaction.called).to.equal(false);
    expect(session.endSession.calledOnce).to.equal(true);
  });

  it('aborts without touching the project when deleting its chats fails', async () => {
    const project = makeProjectDoc();
    const unlinkError = new Error('updateMany timed out');
    const session = makeSession();
    sinon.stub(Project, 'findOne').resolves(project);
    sinon.stub(mongoose, 'startSession').resolves(session as any);
    sinon.stub(ChatSession, 'updateMany').rejects(unlinkError);

    let caught: unknown;
    try {
      await ProjectService.softDelete(ORG_ID, OWNER_ID, project._id.toString());
    } catch (error) {
      caught = error;
    }

    expect(caught).to.equal(unlinkError);
    expect(project.save.called).to.equal(false);
    expect(project.isDeleted).to.equal(false);
    expect(session.abortTransaction.calledOnce).to.equal(true);
    expect(session.endSession.calledOnce).to.equal(true);
  });

  it('opens no session for a repeated delete of an already-deleted project', async () => {
    const project = makeProjectDoc({ isDeleted: true });
    sinon.stub(Project, 'findOne').resolves(project);
    const startSessionStub = sinon.stub(mongoose, 'startSession');

    await ProjectService.softDelete(ORG_ID, OWNER_ID, project._id.toString());

    expect(startSessionStub.called).to.equal(false);
  });

  it('opens no session when the caller is not the owner', async () => {
    const project = makeProjectDoc({
      members: [
        { principalType: 'user', principalId: new mongoose.Types.ObjectId(MEMBER_ID), role: 'editor' },
      ],
    });
    sinon.stub(Project, 'findOne').resolves(project);
    const startSessionStub = sinon.stub(mongoose, 'startSession');

    let caught: unknown;
    try {
      await ProjectService.softDelete(ORG_ID, MEMBER_ID, project._id.toString());
    } catch (error) {
      caught = error;
    }

    // The fresh module copy is still wired to the shared error classes.
    expect(caught).to.be.instanceOf(ForbiddenError);
    expect(startSessionStub.called).to.equal(false);
  });
});

describe('MongoProjectRepository.upsertMembers with ownerUserId', () => {
  afterEach(() => sinon.restore());

  const add = (projectId: string) =>
    new MongoProjectRepository().upsertMembers(
      projectId, [{ principalId: MEMBER_ID, principalType: 'user', role: 'viewer' }], OWNER_ID, { onlyNew: true, ownerUserId: OWNER_ID },
    );

  /** A stored project whose save, mongoose's own, matches nothing. */
  const missedSave = (stillTheirs: boolean) => {
    const project = Project.hydrate({
      _id: new mongoose.Types.ObjectId(), orgId: new mongoose.Types.ObjectId(ORG_ID), userId: new mongoose.Types.ObjectId(OWNER_ID), name: 'p', members: [], isDeleted: false, __v: 0,
    });
    return {
      project,
      read: sinon.stub(Project, 'findOne').resolves(project),
      update: sinon.stub(Project.collection, 'updateOne').resolves({ acknowledged: true, matchedCount: 0, modifiedCount: 0, upsertedCount: 0, upsertedId: null }),
      exists: sinon.stub(Project, 'exists').returns({ session: async () => (stillTheirs ? { _id: project._id } : null) } as never),
    };
  };

  it('asks for the owner in the read and in the save, and answers null when the project passed on in between', async () => {
    const { project, read, update, exists } = missedSave(false);
    expect(await add(project._id.toString())).to.equal(null);
    for (const [filter] of [read.firstCall.args, update.firstCall.args, exists.firstCall.args] as unknown as [{ userId: unknown }][])
      expect(String(filter.userId)).to.equal(OWNER_ID);
    expect(exists.firstCall.args[0]).to.include.keys('orgId').and.to.include({ isDeleted: false });
  });

  it('passes the failure on when someone else changed the members of a project that is still theirs', async () => {
    const { project } = missedSave(true);
    expect(await add(project._id.toString()).then(() => null, (e: Error) => e)).to.be.instanceOf(VersionConflictError);
  });

  it('passes any other failure of the save on', async () => {
    const project = makeProjectDoc();
    project.save = sinon.stub().rejects(new Error('store down'));
    sinon.stub(Project, 'findOne').resolves(project);
    expect(await add(project._id.toString()).then(() => null, (e: Error) => e.message)).to.equal('store down');
  });
});
