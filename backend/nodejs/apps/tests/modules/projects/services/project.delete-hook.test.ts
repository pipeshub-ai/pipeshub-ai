import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import { ProjectService } from '../../../../src/modules/projects/services/project.service';
import { Project } from '../../../../src/modules/projects/schema/project.schema';
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema';
import {
  conversationExtensions,
  useConversationExtensions,
  type ProjectChatsDeletedEvent,
} from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions';
import { setProjectRepository, type ProjectRepository } from '../../../../src/libs/repositories/project';
import {
  setConversationRepository,
  type ConversationRepository,
} from '../../../../src/libs/repositories/conversation';
import { settleProjectsForDataDelete } from '../../../../src/modules/user_management/services/user-lifecycle.service';
import { Logger } from '../../../../src/libs/services/logger.service';
import { testAcl } from '../../enterprise_search/helpers/test-extensions';

const id = (): string => new mongoose.Types.ObjectId().toString();
const ORG = id();
const OWNER = id();

const MODEL_CALLS = ['find', 'findOne', 'exists', 'updateMany', 'updateOne', 'aggregate', 'countDocuments'] as const;

/** A project delete lets the extension react to the chats it took: once, after it commits, and never when it fails. */
describe('ProjectService delete: the chats deleted with a project reach the extension', () => {
  let prev: string | undefined;
  let projects: sinon.SinonStubbedInstance<ProjectRepository> & { list: sinon.SinonStub; transferOwner: sinon.SinonStub };
  let chats: sinon.SinonStubbedInstance<ConversationRepository>;
  let told: sinon.SinonStub<[ProjectChatsDeletedEvent], Promise<void>>;
  const MEMBER = id();
  const TEAM = 'team-1';
  const live = (name = 'Q4 Launch', extra: object = {}) => ({
    _id: id(),
    orgId: ORG,
    userId: OWNER,
    name,
    visibility: 'private',
    members: [
      { principalType: 'user', principalId: MEMBER, role: 'viewer' },
      { principalType: 'team', principalId: TEAM, role: 'editor' },
    ],
    isArchived: false,
    isDeleted: false,
    ...extra,
  });

  /** Installs the given areas with an events area whose project hook is `told`. */
  const install = (areas: Parameters<typeof useConversationExtensions>[0] = {}) => {
    useConversationExtensions(undefined);
    told = sinon.stub<[ProjectChatsDeletedEvent], Promise<void>>().resolves();
    useConversationExtensions({
      ...areas,
      events: { ...conversationExtensions().events, chatsDeletedWithProject: told },
    });
  };

  beforeEach(() => {
    prev = process.env.DOC_STORE;
    process.env.DOC_STORE = 'postgres';
    install({ acl: testAcl });
    // Only the repositories are reached.
    for (const model of [Project, ChatSession] as unknown as Array<Record<string, unknown>>) {
      for (const m of MODEL_CALLS) sinon.stub(model, m).throws(new Error(`Mongoose ${m} called`));
    }
    projects = {
      getLive: sinon.stub(),
      getDeleted: sinon.stub().resolves(null),
      markDeleted: sinon.stub().resolves(null),
      bumpAclVersion: sinon.stub().resolves(),
      list: sinon.stub(),
      transferOwner: sinon.stub().resolves([]),
      listWithLinkedKb: sinon.stub().resolves([]),
    } as never;
    chats = {
      softDeleteProjectSessions: sinon.stub().resolves([]),
      unlinkTakenFrom: sinon.stub().resolves([]),
      bumpAclVersion: sinon.stub().resolves(),
    } as unknown as sinon.SinonStubbedInstance<ConversationRepository>;
    setProjectRepository(projects as never);
    setConversationRepository(chats);
  });

  afterEach(() => {
    sinon.restore();
    setProjectRepository(undefined);
    setConversationRepository(undefined);
    useConversationExtensions(undefined);
    if (prev === undefined) delete process.env.DOC_STORE;
    else process.env.DOC_STORE = prev;
  });

  /** A live project of OWNER whose delete commits and takes `chatIds`. */
  const project = (chatIds: string[], name?: string) => {
    const p = live(name);
    projects.getLive.resolves(p as never);
    projects.markDeleted.resolves({ ...p, isDeleted: true } as never);
    chats.softDeleteProjectSessions.resolves(chatIds);
    return p;
  };

  it('hands the chats deleted with the project, and who could open it, to the extension once, after the delete', async () => {
    const chatIds = [id(), id()];
    const p = project(chatIds);

    await ProjectService.softDelete(ORG, OWNER, p._id);

    // The delete happened: its chats and then the project were written.
    expect(chats.softDeleteProjectSessions.firstCall.args.slice(0, 3)).to.deep.equal([ORG, p._id, OWNER]);
    expect(projects.markDeleted.calledOnce).to.equal(true);
    expect(told.callCount).to.equal(1);
    expect(told.firstCall.args[0]).to.deep.equal({
      orgId: ORG,
      projectId: p._id,
      projectName: 'Q4 Launch',
      deletedBy: OWNER,
      chatIds,
      access: { userId: OWNER, members: p.members, visibility: 'private' },
    });
    // After the unit of work, and after the access versions moved.
    expect(told.calledAfter(projects.markDeleted)).to.equal(true);
    expect(told.calledAfter(projects.bumpAclVersion)).to.equal(true);
  });

  it('hands the extension only the chats the write took, never a chat moved out of the project before it', async () => {
    const p = live();
    projects.getLive.resolves(p as never);
    projects.markDeleted.resolves({ ...p, isDeleted: true } as never);
    // The project had two live chats; one was moved out before the write, so the write took one.
    const goes = id();
    chats.softDeleteProjectSessions.resolves([goes]);

    await ProjectService.markDeletedFor(ORG, p._id, OWNER);

    expect(chats.softDeleteProjectSessions.calledOnce).to.equal(true);
    expect(told.calledOnce).to.equal(true);
    expect(told.firstCall.args[0].chatIds).to.deep.equal([goes]);
    expect(chats.bumpAclVersion.firstCall.args).to.deep.equal([ORG, [goes]]);
  });

  it('the default implementation, which keeps no access versions, still hands the extension the chats the write took', async () => {
    useConversationExtensions(undefined);
    install();
    const chatIds = [id()];
    const p = project(chatIds);

    expect(await ProjectService.markDeletedFor(ORG, p._id, OWNER)).to.equal(true);

    expect(chats.bumpAclVersion.called).to.equal(false);
    expect(projects.bumpAclVersion.called).to.equal(false);
    expect(told.calledOnce).to.equal(true);
    expect(told.firstCall.args[0].chatIds).to.deep.equal(chatIds);
  });

  it('tells the extension nothing when deleting the chats fails', async () => {
    const p = project([id()]);
    const failure = new Error('chat write failed');
    chats.softDeleteProjectSessions.rejects(failure);

    let caught: unknown;
    await ProjectService.softDelete(ORG, OWNER, p._id).catch((e: unknown) => (caught = e));

    expect(caught).to.equal(failure);
    expect(chats.softDeleteProjectSessions.calledOnce).to.equal(true);
    expect(told.called).to.equal(false);
  });

  it('tells the extension nothing when marking the project deleted fails', async () => {
    const p = project([id()]);
    const failure = new Error('project write failed');
    projects.markDeleted.rejects(failure);

    let caught: unknown;
    await ProjectService.softDelete(ORG, OWNER, p._id).catch((e: unknown) => (caught = e));

    expect(caught).to.equal(failure);
    expect(projects.markDeleted.calledOnce).to.equal(true);
    expect(told.called).to.equal(false);
  });

  it('tells the extension nothing when the project was already deleted by another delete', async () => {
    const p = project([id()]);
    projects.markDeleted.resolves(null);

    expect(await ProjectService.markDeletedFor(ORG, p._id, OWNER)).to.equal(false);

    expect(projects.markDeleted.calledOnce).to.equal(true);
    expect(told.called).to.equal(false);
  });

  it('two concurrent deletes of one project: one commits, the other finds it gone; the extension runs once', async () => {
    const p = live();
    projects.markDeleted.onFirstCall().resolves({ ...p, isDeleted: true } as never);
    projects.markDeleted.onSecondCall().resolves(null);
    chats.softDeleteProjectSessions.resolves([id()]);

    const results = await Promise.all([
      ProjectService.markDeletedFor(ORG, p._id, OWNER),
      ProjectService.markDeletedFor(ORG, p._id, OWNER),
    ]);

    expect(results.sort()).to.deep.equal([false, true]);
    expect(projects.markDeleted.callCount).to.equal(2);
    expect(told.callCount).to.equal(1);
  });

  it('a concurrent delete that marked the project after this one took its chats: the extension still hears of them', async () => {
    const p = live();
    const took = [id(), id()];
    // This call took the chats; the other call, finding none left, marked the project first (no transaction).
    projects.markDeleted.resolves(null);
    projects.getDeleted.resolves({ ...p, isDeleted: true } as never);
    chats.softDeleteProjectSessions.resolves(took);

    expect(await ProjectService.markDeletedFor(ORG, p._id, OWNER)).to.equal(false);

    expect(projects.getDeleted.calledOnceWithExactly(p._id)).to.equal(true);
    expect(told.callCount).to.equal(1);
    expect(told.firstCall.args[0]).to.deep.equal({
      orgId: ORG,
      projectId: p._id,
      projectName: 'Q4 Launch',
      deletedBy: OWNER,
      chatIds: took,
      access: { userId: OWNER, members: p.members, visibility: 'private' },
    });
  });

  it('tells the extension nothing when no chat went with the project', async () => {
    const p = project([]);

    expect(await ProjectService.markDeletedFor(ORG, p._id, OWNER)).to.equal(true);

    expect(chats.softDeleteProjectSessions.calledOnce).to.equal(true);
    expect(told.called).to.equal(false);
  });

  it('a failing extension does not fail a committed delete, and the failure is logged', async () => {
    const p = project([id()]);
    told.rejects(new Error('notice failed'));
    const logged = sinon.stub(Logger.prototype, 'error');

    expect(await ProjectService.markDeletedFor(ORG, p._id, OWNER)).to.equal(true);

    expect(told.calledOnce).to.equal(true);
    expect(logged.firstCall.args).to.deep.equal([
      'Reacting to the chats deleted with a project failed',
      { project_id: p._id, chats: 1, error_type: 'Error' },
    ]);
  });

  it('an extension that throws synchronously does not fail the committed delete', async () => {
    const p = project([id()]);
    told.callsFake(() => {
      throw new Error('sync throw');
    });
    const logged = sinon.stub(Logger.prototype, 'error');

    expect(await ProjectService.markDeletedFor(ORG, p._id, OWNER)).to.equal(true);
    expect(told.calledOnce).to.equal(true);
    expect(logged.calledWithMatch('Reacting to the chats deleted with a project failed')).to.equal(true);
  });

  it('an access-version bump that fails after the commit is logged, and the extension still hears of the delete', async () => {
    const p = project([id()]);
    chats.bumpAclVersion.rejects(new Error('bump failed'));
    const logged = sinon.stub(Logger.prototype, 'error');

    expect(await ProjectService.markDeletedFor(ORG, p._id, OWNER)).to.equal(true);

    expect(chats.bumpAclVersion.calledOnce).to.equal(true);
    expect(logged.firstCall.args).to.deep.equal([
      'Moving access versions after a project delete failed',
      { project_id: p._id, error_type: 'Error' },
    ]);
    expect(told.calledOnce).to.equal(true);
  });

  it('names the project as it was when deleted (a rename just before the delete)', async () => {
    const p = live('Old name');
    projects.markDeleted.resolves({ ...p, name: 'Renamed', isDeleted: true } as never);
    chats.softDeleteProjectSessions.resolves([id()]);

    await ProjectService.markDeletedFor(ORG, p._id, OWNER);

    expect(told.firstCall.args[0].projectName).to.equal('Renamed');
  });

  it("the purge of a removed owner's projects tells the extension for each private project it deletes, as by that user", async () => {
    const purged = OWNER;
    const priv = live('Mine', { members: [] });
    const shared = live('Shared', { visibility: 'org' });
    projects.list.resolves({ rows: [priv, shared], total: 2 });
    projects.transferOwner.resolves([shared._id]);
    projects.markDeleted.callsFake(async (pid: string) => (pid === priv._id ? { ...priv, isDeleted: true } : null) as never);
    const chatIds = [id(), id()];
    chats.softDeleteProjectSessions.callsFake(async (_o: string, pid: string) => (pid === priv._id ? chatIds : []));

    expect(await settleProjectsForDataDelete(ORG, purged, id())).to.deep.equal({ transferred: 1, deleted: 1 });

    expect(projects.markDeleted.calledOnce).to.equal(true);
    expect(told.callCount).to.equal(1);
    expect(told.firstCall.args[0]).to.deep.include({ projectId: priv._id, projectName: 'Mine', deletedBy: purged, chatIds });
  });

  it('the default implementation deletes as before, moves no access version, and its extension does nothing', async () => {
    useConversationExtensions(undefined);
    const chatIds = [id()];
    const p = project(chatIds);

    expect(await ProjectService.softDelete(ORG, OWNER, p._id)).to.equal(undefined);

    expect(chats.softDeleteProjectSessions.calledOnce).to.equal(true);
    expect(projects.markDeleted.calledOnce).to.equal(true);
    expect(chats.bumpAclVersion.called).to.equal(false);
    expect(projects.bumpAclVersion.called).to.equal(false);
    const event = {
      orgId: ORG,
      projectId: p._id,
      projectName: 'Q4 Launch',
      deletedBy: OWNER,
      chatIds,
      access: { userId: OWNER, members: [], visibility: 'private' as const },
    };
    expect(await conversationExtensions().events.chatsDeletedWithProject(event)).to.equal(undefined);
  });
});
