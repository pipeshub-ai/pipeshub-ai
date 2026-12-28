import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import { ProjectService } from '../../../../src/modules/projects/services/project.service';
import { ProjectServiceAccessAdapter } from '../../../../src/modules/projects/services/project-access.adapter';
import { Project } from '../../../../src/modules/projects/schema/project.schema';
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema';
import { useConversationExtensions } from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions';
import { setProjectRepository, type ProjectRepository } from '../../../../src/libs/repositories/project';
import {
  setConversationRepository,
  type ConversationRepository,
} from '../../../../src/libs/repositories/conversation';
import { testAcl } from '../../enterprise_search/helpers/test-extensions';

const id = (): string => new mongoose.Types.ObjectId().toString();
const ORG = id();
const OWNER = id();

const MODEL_CALLS = ['find', 'findOne', 'exists', 'updateMany', 'updateOne', 'aggregate', 'countDocuments'] as const;

/** Under DOC_STORE=postgres the project paths reach the store through the repositories only. */
describe('ProjectService and the project access adapter under DOC_STORE=postgres', () => {
  let prev: string | undefined;
  let projects: sinon.SinonStubbedInstance<ProjectRepository>;
  let chats: sinon.SinonStubbedInstance<ConversationRepository>;
  const live = () => ({
    _id: id(),
    orgId: ORG,
    userId: OWNER,
    name: 'P',
    visibility: 'private',
    members: [],
    isArchived: false,
    isDeleted: false,
  });

  beforeEach(() => {
    prev = process.env.DOC_STORE;
    process.env.DOC_STORE = 'postgres';
    useConversationExtensions({ acl: testAcl });
    for (const model of [Project, ChatSession] as unknown as Array<Record<string, unknown>>) {
      for (const m of MODEL_CALLS) sinon.stub(model, m).throws(new Error(`Mongoose ${m} called`));
    }
    projects = {
      getLive: sinon.stub(),
      getDeleted: sinon.stub().resolves(null),
      list: sinon.stub(),
      update: sinon.stub(),
      upsertMembers: sinon.stub(),
      removeMember: sinon.stub(),
      markDeleted: sinon.stub().resolves(null),
      removeUserFromAll: sinon.stub(),
      bumpAclVersion: sinon.stub().resolves(),
      orgHasTeamMembers: sinon.stub(),
      listAccessibleIds: sinon.stub(),
    } as unknown as sinon.SinonStubbedInstance<ProjectRepository>;
    chats = {
      countByProject: sinon.stub(),
      unlinkProject: sinon.stub(),
      softDeleteProjectSessions: sinon.stub(),
      bumpAclVersion: sinon.stub().resolves(),
    } as unknown as sinon.SinonStubbedInstance<ConversationRepository>;
    setProjectRepository(projects);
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

  it('list counts conversations through countByProject with the guard filter', async () => {
    const p = live();
    projects.list.resolves({ rows: [p], total: 1 } as never);
    chats.countByProject.resolves(new Map([[p._id, 4]]));
    const visible = { orgId: ORG, isDeleted: false };
    const { projects: rows } = await ProjectService.list(ORG, OWNER, {
      page: 1,
      limit: 20,
      scope: 'all',
      includeArchived: false,
      visibleConversations: visible,
    });
    expect(rows[0]!.conversationCount).to.equal(4);
    expect(chats.countByProject.firstCall.args).to.deep.equal([ORG, OWNER, [p._id], visible]);
  });

  it('a visibility change moves the access version in the same write, so a save that fails has done neither', async () => {
    const p = live();
    projects.getLive.resolves(p as never);
    projects.update.resolves({ ...p, visibility: 'org' } as never);
    projects.bumpAclVersion.rejects(new Error('a second write'));
    await ProjectService.update(ORG, OWNER, p._id, { visibility: 'org' });
    expect(projects.update.firstCall.args).to.deep.equal([p._id, { visibility: 'org' }, undefined, true]);
    expect(projects.bumpAclVersion.called).to.equal(false);

    projects.update.resetHistory();
    await ProjectService.update(ORG, OWNER, p._id, { name: 'Renamed' });
    expect(projects.update.firstCall.args, 'a change of nothing else leaves it').to.deep.equal([p._id, { name: 'Renamed' }]);
  });

  it('a delete soft-deletes the project\'s chats, then bumps those the write took, then the project', async () => {
    const p = live();
    projects.getLive.resolves(p as never);
    projects.markDeleted.resolves({ ...p, isDeleted: true } as never);
    const chat = id();
    chats.softDeleteProjectSessions.resolves([chat]);
    await ProjectService.softDelete(ORG, OWNER, p._id);
    expect(chats.softDeleteProjectSessions.calledBefore(projects.markDeleted)).to.equal(true);
    expect(chats.softDeleteProjectSessions.firstCall.args.slice(0, 3)).to.deep.equal([ORG, p._id, OWNER]);
    expect(chats.bumpAclVersion.firstCall.args).to.deep.equal([ORG, [chat]]);
    expect(projects.bumpAclVersion.firstCall.args).to.deep.equal([ORG, [p._id]]);
  });

  it('member changes bump the project through the repository', async () => {
    const p = live();
    projects.getLive.resolves({ ...p, members: [{ principalType: 'user', principalId: id(), role: 'viewer' }] } as never);
    projects.upsertMembers.resolves(p as never);
    await ProjectService.upsertMembers(ORG, OWNER, p._id, [{ principalId: id(), role: 'viewer' }]);
    const member = (await projects.getLive(p._id))!.members[0]!.principalId;
    projects.removeMember.resolves(p as never);
    await ProjectService.removeMember(ORG, OWNER, p._id, member);
    expect(projects.bumpAclVersion.callCount).to.equal(2);
  });

  it('removing a user from every project bumps the projects the repository says listed them', async () => {
    const memberOf = [id(), id()];
    projects.removeUserFromAll.resolves(memberOf);
    await ProjectService.removeUserFromAllProjects(ORG, id());
    expect(projects.bumpAclVersion.firstCall.args).to.deep.equal([ORG, memberOf]);
  });

  it('a store that keeps no access versions refuses each change that must move one before making it', async () => {
    (projects as unknown as { refusesAclVersions: true }).refusesAclVersions = true;
    const p = live();
    const member = id();
    projects.getLive.resolves({ ...p, members: [{ principalType: 'user', principalId: member, role: 'viewer' }] } as never);
    const refused = async (work: Promise<unknown>) => {
      let failed: unknown;
      await work.catch((e: unknown) => (failed = e));
      // An intentional refusal a client reads, not a server failure
      expect((failed as { statusCode?: number } | undefined)?.statusCode).to.equal(501);
    };
    await refused(ProjectService.update(ORG, OWNER, p._id, { visibility: 'org' }));
    await refused(ProjectService.upsertMembers(ORG, OWNER, p._id, [{ principalId: id(), role: 'viewer' }]));
    await refused(ProjectService.removeMember(ORG, OWNER, p._id, member));
    await refused(ProjectService.removeUserFromAllProjects(ORG, id()));
    await refused(ProjectService.softDelete(ORG, OWNER, p._id));
    for (const write of [projects.update, projects.upsertMembers, projects.removeMember, projects.removeUserFromAll, projects.markDeleted, chats.softDeleteProjectSessions]) {
      expect(write.called).to.equal(false);
    }
  });

  it('the access adapter reads through the repository', async () => {
    const adapter = new ProjectServiceAccessAdapter();
    const p = live();
    projects.getLive.resolves(p as never);
    projects.orgHasTeamMembers.resolves(true);
    projects.listAccessibleIds.resolves([p._id]);
    const subject = { orgId: ORG, userId: OWNER, teamIds: 'unresolved' as const };
    expect((await adapter.roleOf(subject, p._id))?.role).to.equal('owner');
    expect(await adapter.orgHasTeamMembers(ORG)).to.equal(true);
    expect(await adapter.accessibleProjectIds(subject)).to.deep.equal([p._id]);
    expect(projects.listAccessibleIds.firstCall.args).to.deep.equal([ORG, OWNER, []]);
  });
});
