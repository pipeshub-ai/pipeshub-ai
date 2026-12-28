import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import mongoose from 'mongoose';
import { ProjectService } from '../../../../src/modules/projects/services/project.service';
import { Project } from '../../../../src/modules/projects/schema/project.schema';
import { getProjectRepository } from '../../../../src/libs/repositories/project';
import { MongoProjectRepository } from '../../../../src/libs/repositories/project/mongo';
import { ChatSession } from '../../../../src/modules/enterprise_search/schema/chat.session.schema';
import { MongoConversationRepository } from '../../../../src/libs/repositories/conversation/mongo';
import { matchesFilter } from '../../enterprise_search/controller/chat-test-harness';
import { setNotificationRepository } from '../../../../src/libs/repositories/notification';
import { setUserRepository } from '../../../../src/libs/repositories/user';
import { Users } from '../../../../src/modules/user_management/schema/users.schema';
import { useConversationExtensions } from '../../../../src/modules/enterprise_search/services/conversation/conversation-extensions';
import { testAcl } from '../../enterprise_search/helpers/test-extensions';
import { makeOrgContext, runWithOrgContext } from '../../../../src/libs/context/orgContext';
import {
  BadRequestError,
  ConflictError,
  ForbiddenError,
  NotFoundError,
} from '../../../../src/libs/errors/http.errors';
import { itAsOrg } from '../../../helpers/request-org-context';

/** Awaits `promise`, asserts it rejects with an instance of `ErrorType`
 * (optionally matching `messagePattern`), and fails the test otherwise. */
async function expectRejection(
  promise: Promise<unknown>,
  ErrorType: new (...args: any[]) => Error,
  messagePattern?: RegExp,
): Promise<void> {
  // Not `expect.fail` inside a try: its own error would then pass for the rejection.
  const [error] = await promise.then(() => [], (reason: any) => [reason]);
  expect(error, 'Expected promise to reject').to.be.instanceOf(ErrorType);
  if (messagePattern) expect(error.message).to.match(messagePattern);
}

const ORG_ID = new mongoose.Types.ObjectId().toString();
// The services act for the org the request runs as.
const it = itAsOrg(ORG_ID);
const OTHER_ORG_ID = new mongoose.Types.ObjectId().toString();
const OWNER_ID = new mongoose.Types.ObjectId().toString();
const MEMBER_ID = new mongoose.Types.ObjectId().toString();
const OUTSIDER_ID = new mongoose.Types.ObjectId().toString();
/** The project chat list's scope as a policy of its own gives it (its document-store condition). */
const VISIBLE = { editionFilter: { $and: [{ userId: new mongoose.Types.ObjectId(OWNER_ID) }] } };

function makeProjectDoc(overrides: Record<string, any> = {}): any {
  const doc: any = {
    _id: new mongoose.Types.ObjectId().toString(),
    orgId: ORG_ID,
    userId: OWNER_ID,
    name: 'Test Project',
    description: undefined,
    icon: undefined,
    color: undefined,
    instructions: undefined,
    knowledgeScope: undefined,
    appliedFilters: undefined,
    tools: [],
    linkedKnowledgeBaseId: null,
    members: [],
    visibility: 'private',
    chatSharing: 'private',
    isPinned: false,
    isArchived: false,
    isDeleted: false,
    lastActivityAt: Date.now(),
    ...overrides,
  };
  doc.save = sinon.stub().resolvesThis();
  doc.increment = sinon.stub().returnsThis();
  doc.$inc = sinon.stub();
  return doc;
}

/** The service moves access versions with separate updates after each change; they answer here. */
function stubAclBumps(): { project: sinon.SinonStub; chat: sinon.SinonStub } {
  // Awaited directly, a write answers how many of the ids it was given it changed (all of them); `exec` answers too.
  const written = (filter?: { _id?: { $in?: unknown[] } }) =>
    Object.assign(Promise.resolve({ modifiedCount: filter?._id?.$in?.length ?? 0 }), { exec: () => Promise.resolve({}) });
  return {
    project: sinon.stub(Project, 'updateMany').callsFake(written as never),
    chat: sinon.stub(ChatSession, 'updateMany').callsFake(written as never),
  };
}
/** One conditional write per row, as the repository loops: each call takes one of `rows`, then none is left. */
function stubTakeOneAtATime(model: { findOneAndUpdate: unknown }, rows: Array<{ _id: unknown }>): sinon.SinonStub {
  const left = [...rows];
  return sinon
    .stub(model as never, 'findOneAndUpdate' as never)
    .callsFake((() => ({ lean: () => Promise.resolve(left.shift() ?? null) })) as never);
}
/** The repository's batched unlink reads: each read takes the next batch of `batches`, then none is left. */
function stubUnlinkReads(batches: Array<Array<{ _id: unknown }>>): sinon.SinonStub {
  const left = [...batches];
  return sinon
    .stub(ChatSession, 'find')
    .callsFake((() => ({ limit: () => ({ lean: () => Promise.resolve(left.shift() ?? []) }) })) as never);
}
/** The arguments of the repository's access-version update for these ids. */
const BUMP = (...ids: Array<{ toString(): string }>) => [
  {
    orgId: new mongoose.Types.ObjectId(ORG_ID),
    _id: { $in: ids.map((id) => new mongoose.Types.ObjectId(id.toString())) },
  },
  { $inc: { aclVersion: 1 } },
  { strict: false },
];

describe('ProjectService', () => {
  beforeEach(() => useConversationExtensions({ acl: testAcl }));
  afterEach(() => useConversationExtensions(undefined));

  afterEach(() => {
    sinon.restore();
  });

  describe('computeRole', () => {
    it('returns "none" when the project belongs to a different org', () => {
      const project = makeProjectDoc({ orgId: OTHER_ORG_ID });
      expect(ProjectService.computeRole(project, OWNER_ID, ORG_ID)).to.equal('none');
    });

    it('returns "owner" for the project creator', () => {
      const project = makeProjectDoc();
      expect(ProjectService.computeRole(project, OWNER_ID, ORG_ID)).to.equal('owner');
    });

    it('returns the member role for an explicit member', () => {
      const project = makeProjectDoc({
        members: [
          {
            principalType: 'user',
            principalId: MEMBER_ID,
            role: 'editor',
          },
        ],
      });
      expect(ProjectService.computeRole(project, MEMBER_ID, ORG_ID)).to.equal('editor');
    });

    it('returns "viewer" for any org user when visibility is "org"', () => {
      const project = makeProjectDoc({ visibility: 'org' });
      expect(ProjectService.computeRole(project, OUTSIDER_ID, ORG_ID)).to.equal('viewer');
    });

    it('returns "none" for a non-member outsider on a private project', () => {
      const project = makeProjectDoc();
      expect(ProjectService.computeRole(project, OUTSIDER_ID, ORG_ID)).to.equal('none');
    });

    it('grants the role of a matching team member when callerTeamIds includes it', () => {
      const teamId = new mongoose.Types.ObjectId().toString();
      const project = makeProjectDoc({
        members: [
          { principalType: 'team', principalId: teamId, role: 'editor' },
        ],
      });
      expect(ProjectService.computeRole(project, OUTSIDER_ID, ORG_ID, [teamId])).to.equal('editor');
    });

    it('does not grant team access when callerTeamIds is omitted or empty', () => {
      const teamId = new mongoose.Types.ObjectId().toString();
      const project = makeProjectDoc({
        members: [
          { principalType: 'team', principalId: teamId, role: 'editor' },
        ],
      });
      expect(ProjectService.computeRole(project, OUTSIDER_ID, ORG_ID)).to.equal('none');
    });

    it('picks the highest-ranked role across a matching user row and a matching team row', () => {
      const teamId = new mongoose.Types.ObjectId().toString();
      const project = makeProjectDoc({
        members: [
          { principalType: 'user', principalId: MEMBER_ID, role: 'viewer' },
          { principalType: 'team', principalId: teamId, role: 'editor' },
        ],
      });
      expect(ProjectService.computeRole(project, MEMBER_ID, ORG_ID, [teamId])).to.equal('editor');
    });
  });

  describe('a save compared with what was read, when another save lands in between', () => {
    /** What the store holds at each read; every save but the last of these meets a newer version. */
    const stored = (...states: Array<Record<string, unknown>>) => {
      const docs = states.map((state, i) => {
        const doc = new Project({ orgId: ORG_ID, userId: OWNER_ID, name: 'P', ...state });
        const save = sinon.stub(doc, 'save');
        if (i < states.length - 1) save.rejects(new mongoose.Error.VersionError(doc, 0, ['tools']));
        else save.resolves(doc);
        return doc;
      });
      const find = sinon.stub(Project, 'findOne');
      docs.forEach((doc, i) => find.onCall(i).resolves(doc as never));
      return { docs, find };
    };
    const save = () => new MongoProjectRepository().update(OWNER_ID, { tools: ['b'] }, { tools: ['a'] });

    it('is tried again when the other one changed something else', async () => {
      const { find } = stored({ tools: ['a'] }, { tools: ['a'], knowledgeScope: { kb: ['kb-1'] } });

      const saved = await save();

      expect(find.callCount).to.equal(2);
      expect(saved?.tools).to.deep.equal(['b']);
      expect(saved?.knowledgeScope?.kb).to.deep.equal(['kb-1']);
    });

    it('is refused when the other one changed the same list', async () => {
      const { docs } = stored({ tools: ['a'] }, { tools: ['theirs'] });

      await expectRejection(save(), ConflictError, /changed while you were saving/);

      expect((docs[1]!.save as sinon.SinonStub).called).to.equal(false);
    });
  });

  describe('assertAccess', () => {
    it('throws BadRequestError for a malformed project id', async () => {
      await expectRejection(
        ProjectService.assertAccess(ORG_ID, OWNER_ID, 'not-an-object-id'),
        BadRequestError,
      );
    });

    it('throws NotFoundError when the project does not exist', async () => {
      sinon.stub(Project, 'findOne').resolves(null);
      await expectRejection(
        ProjectService.assertAccess(ORG_ID, OWNER_ID, new mongoose.Types.ObjectId().toString()),
        NotFoundError,
      );
    });

    it('throws NotFoundError for a caller who cannot see the project', async () => {
      const project = makeProjectDoc();
      sinon.stub(Project, 'findOne').resolves(project);
      await expectRejection(
        ProjectService.assertAccess(ORG_ID, OUTSIDER_ID, project._id.toString(), 'viewer'),
        NotFoundError,
      );
    });

    it('throws ForbiddenError when the caller can see the project but their role is too low', async () => {
      const project = makeProjectDoc({
        members: [
          {
            principalType: 'user',
            principalId: MEMBER_ID,
            role: 'viewer',
          },
        ],
      });
      sinon.stub(Project, 'findOne').resolves(project);
      await expectRejection(
        ProjectService.assertAccess(ORG_ID, MEMBER_ID, project._id.toString(), 'editor'),
        ForbiddenError,
      );
    });

    it('resolves with role and project for an authorized caller', async () => {
      const project = makeProjectDoc();
      sinon.stub(Project, 'findOne').resolves(project);
      const result = await ProjectService.assertAccess(
        ORG_ID,
        OWNER_ID,
        project._id.toString(),
        'viewer',
      );
      expect(result.role).to.equal('owner');
      expect(result.project._id).to.equal(project._id.toString());
      expect(result.project.name).to.equal(project.name);
    });

    it('never returns a project soft-deleted under it (filters isDeleted: false)', async () => {
      const findOneStub = sinon.stub(Project, 'findOne').resolves(null);
      await expectRejection(
        ProjectService.assertAccess(ORG_ID, OWNER_ID, new mongoose.Types.ObjectId().toString()),
        NotFoundError,
      );
      expect(findOneStub.firstCall.args[0]).to.deep.include({ isDeleted: false });
    });
  });

  describe('create', () => {
    it('throws BadRequestError for an empty/whitespace name', async () => {
      await expectRejection(
        ProjectService.create(ORG_ID, OWNER_ID, { name: '   ' }),
        BadRequestError,
      );
    });

    it('trims the name and persists the new project', async () => {
      sinon.stub(Project.prototype, 'save').resolvesThis();
      const project = await ProjectService.create(ORG_ID, OWNER_ID, {
        name: '  My Project  ',
        description: 'desc',
      });
      expect(project.name).to.equal('My Project');
      expect(project.description).to.equal('desc');
      expect(project.orgId).to.equal(ORG_ID);
      expect(project.userId).to.equal(OWNER_ID);
      expect(project.tools).to.deep.equal([]);
      expect(project.linkedKnowledgeBaseId).to.equal(null);
      expect(project.members).to.deep.equal([]);
    });

    it('persists an explicit tools list', async () => {
      sinon.stub(Project.prototype, 'save').resolvesThis();
      const project = await ProjectService.create(ORG_ID, OWNER_ID, {
        name: 'Scoped Project',
        tools: ['gmail.send_email', 'kb.search'],
      });
      expect(project.tools).to.deep.equal(['gmail.send_email', 'kb.search']);
    });
  });

  describe('list', () => {
    function stubFindChain(resolved: any[]): sinon.SinonStub {
      return sinon.stub(Project, 'aggregate').resolves(resolved as any);
    }

    /** The `$match` stage of the first aggregate call: the list filter. */
    function filterOf(stub: sinon.SinonStub): any {
      return stub.firstCall.args[0][0].$match;
    }

    it('counts only the chats the caller can open: their own and project-shared ones, not archived ones', async () => {
      const projectId = new mongoose.Types.ObjectId();
      stubFindChain([
        { _id: projectId, orgId: new mongoose.Types.ObjectId(ORG_ID), userId: new mongoose.Types.ObjectId(OWNER_ID), members: [], visibility: 'private' },
      ]);
      sinon.stub(Project, 'countDocuments').resolves(1);
      const org = new mongoose.Types.ObjectId(ORG_ID);
      // Every chat carries `isArchived` (the schema writes false); an archived one is in Archived chats, not counted.
      const chats = [
        { orgId: org, userId: new mongoose.Types.ObjectId(MEMBER_ID), projectId, isDeleted: false, isArchived: false, title: 'mine' },
        { orgId: org, userId: new mongoose.Types.ObjectId(OWNER_ID), projectId, isDeleted: false, isArchived: false, projectVisibility: 'project', title: 'shared to the project' },
        { orgId: org, userId: new mongoose.Types.ObjectId(OWNER_ID), projectId, isDeleted: false, isArchived: false, projectVisibility: 'private', title: 'someone else\'s own' },
        { orgId: org, userId: new mongoose.Types.ObjectId(MEMBER_ID), projectId, isDeleted: true, isArchived: false, title: 'deleted' },
        { orgId: org, userId: new mongoose.Types.ObjectId(MEMBER_ID), projectId, isDeleted: false, isArchived: true, title: 'archived' },
      ];
      // The count as the store runs it: the `$match` over the chats, grouped by project.
      sinon.stub(ChatSession, 'aggregate').callsFake((async (pipeline: Array<{ $match: Record<string, unknown> }>) => {
        const matched = chats.filter((chat) => matchesFilter(chat as never, pipeline[0]!.$match as never))
        return matched.length > 0 ? [{ _id: projectId, count: matched.length }] : []
      }) as never);
      // The project list's own list scope: owned chats, those shared by name and those of projects the caller sees.
      const visibleConversations = {
        access: { kind: 'any' as const, owned: true, shareRows: true, projectIds: [String(projectId)] },
      };

      const { projects } = await ProjectService.list(ORG_ID, MEMBER_ID, {
        page: 1,
        limit: 20,
        scope: 'all',
        includeArchived: false,
        visibleConversations,
      });

      expect(projects[0]?.conversationCount).to.equal(2);
    });

    it('includes only the owner branch in scope "mine"', async () => {
      const findStub = stubFindChain([]);
      sinon.stub(Project, 'countDocuments').resolves(0);
      sinon.stub(ChatSession, 'aggregate').resolves([]);

      await ProjectService.list(ORG_ID, OWNER_ID, {
        page: 1,
        limit: 20,
        scope: 'mine',
        includeArchived: false,
        visibleConversations: VISIBLE,
      });

      const filter = filterOf(findStub);
      expect(filter.$or).to.have.lengthOf(1);
      expect(filter.$or[0]).to.have.property('userId');
      expect(filter.isArchived).to.equal(false);
    });

    it('includes owner + shared(user) + org branches in scope "all" with no callerTeamIds', async () => {
      const findStub = stubFindChain([]);
      sinon.stub(Project, 'countDocuments').resolves(0);
      sinon.stub(ChatSession, 'aggregate').resolves([]);

      await ProjectService.list(ORG_ID, OWNER_ID, {
        page: 1,
        limit: 20,
        scope: 'all',
        includeArchived: true,
        visibleConversations: VISIBLE,
      });

      const filter = filterOf(findStub);
      expect(filter.$or).to.have.lengthOf(3);
      expect(filter).to.not.have.property('isArchived');
    });

    it('filters to archived projects when isArchived is true', async () => {
      const findStub = stubFindChain([]);
      sinon.stub(Project, 'countDocuments').resolves(0);

      await ProjectService.list(ORG_ID, OWNER_ID, {
        page: 1,
        limit: 20,
        scope: 'all',
        includeArchived: false,
        visibleConversations: VISIBLE,
        isArchived: true,
      });

      expect(filterOf(findStub).isArchived).to.equal(true);
    });

    it('filters to active projects when isArchived is false', async () => {
      const findStub = stubFindChain([]);
      sinon.stub(Project, 'countDocuments').resolves(0);

      await ProjectService.list(ORG_ID, OWNER_ID, {
        page: 1,
        limit: 20,
        scope: 'all',
        includeArchived: true,
        isArchived: false,
        visibleConversations: VISIBLE,
      });

      expect(filterOf(findStub).isArchived).to.equal(false);
    });

    it('adds a fourth team-membership branch in scope "all" when callerTeamIds is non-empty', async () => {
      const findStub = stubFindChain([]);
      sinon.stub(Project, 'countDocuments').resolves(0);
      sinon.stub(ChatSession, 'aggregate').resolves([]);
      const teamId = 'a3e8fa11-0000-team';

      await ProjectService.list(
        ORG_ID,
        OWNER_ID,
        { page: 1, limit: 20, scope: 'all', includeArchived: true, visibleConversations: VISIBLE },
        [teamId],
      );

      const filter = filterOf(findStub);
      expect(filter.$or).to.have.lengthOf(4);
      const teamBranch = filter.$or.find(
        (clause: any) => clause.members?.$elemMatch?.principalType === 'team',
      );
      expect(teamBranch.members.$elemMatch.principalId.$in).to.deep.equal([teamId]);
    });

    it('applies a case-insensitive name regex when search is provided', async () => {
      const findStub = stubFindChain([]);
      sinon.stub(Project, 'countDocuments').resolves(0);
      sinon.stub(ChatSession, 'aggregate').resolves([]);

      await ProjectService.list(ORG_ID, OWNER_ID, {
        page: 1,
        limit: 20,
        scope: 'mine',
        includeArchived: false,
        visibleConversations: VISIBLE,
        search: 'road',
      });

      const filter = filterOf(findStub);
      expect(filter.name).to.deep.equal({ $regex: 'road', $options: 'i' });
    });

    it('enriches each project with role and conversationCount from the $group aggregate', async () => {
      const projectId = new mongoose.Types.ObjectId();
      stubFindChain([
        { _id: projectId, orgId: ORG_ID, userId: OWNER_ID, members: [], visibility: 'private' },
      ]);
      sinon.stub(Project, 'countDocuments').resolves(1);
      sinon.stub(ChatSession, 'aggregate').resolves([{ _id: projectId, count: 3 }]);

      const { projects, totalCount } = await ProjectService.list(ORG_ID, OWNER_ID, {
        page: 1,
        limit: 20,
        scope: 'mine',
        includeArchived: false,
        visibleConversations: VISIBLE,
      });

      expect(totalCount).to.equal(1);
      expect(projects[0]?.role).to.equal('owner');
      expect(projects[0]?.conversationCount).to.equal(3);
    });

    it('escapes regex metacharacters so a search term is matched literally', async () => {
      const findStub = stubFindChain([]);
      sinon.stub(Project, 'countDocuments').resolves(0);

      await ProjectService.list(ORG_ID, OWNER_ID, {
        page: 1,
        limit: 20,
        scope: 'mine',
        includeArchived: false,
        visibleConversations: VISIBLE,
        search: 'Q3 (draft).*',
      });

      const pattern = filterOf(findStub).name.$regex;
      expect(pattern).to.equal('Q3 \\(draft\\)\\.\\*');
      expect(new RegExp(pattern, 'i').test('Q3 (draft).*')).to.equal(true);
      expect(new RegExp(pattern, 'i').test('Q3 draft and anything after')).to.equal(false);
    });

    it('reports zero conversations for a project the aggregate returned no row for', async () => {
      const busyId = new mongoose.Types.ObjectId();
      const emptyId = new mongoose.Types.ObjectId();
      const row = (id: mongoose.Types.ObjectId) => ({
        _id: id,
        orgId: ORG_ID,
        userId: OWNER_ID,
        members: [],
        visibility: 'private',
      });
      stubFindChain([row(busyId), row(emptyId)]);
      sinon.stub(Project, 'countDocuments').resolves(2);
      sinon.stub(ChatSession, 'aggregate').resolves([{ _id: busyId, count: 5 }]);

      const { projects } = await ProjectService.list(ORG_ID, OWNER_ID, {
        page: 1,
        limit: 20,
        scope: 'mine',
        includeArchived: false,
        visibleConversations: VISIBLE,
      });

      expect(projects.map((p) => p.conversationCount)).to.deep.equal([5, 0]);
    });

    it('counts only the conversations the list filter admits, cast so string ids still match', async () => {
      const projectId = new mongoose.Types.ObjectId();
      stubFindChain([
        { _id: projectId, orgId: new mongoose.Types.ObjectId(ORG_ID), userId: new mongoose.Types.ObjectId(OWNER_ID), members: [], visibility: 'private' },
      ]);
      sinon.stub(Project, 'countDocuments').resolves(1);
      const aggregateStub = sinon.stub(ChatSession, 'aggregate').resolves([]);

      await ProjectService.list(ORG_ID, OWNER_ID, {
        page: 1,
        limit: 20,
        scope: 'mine',
        includeArchived: false,
        visibleConversations: { editionFilter: { $and: [{ orgId: ORG_ID, isDeleted: false, $or: [{ userId: OWNER_ID }] }] } },
      });

      const match = (aggregateStub.firstCall.args[0][0] as any).$match;
      const [visible, , scoped] = match.$and;
      // The edition's filter first, cast, then the rule that a temporary chat is never counted.
      const edition = visible.$and[0].$and[0];
      expect(edition.orgId).to.be.instanceOf(mongoose.Types.ObjectId);
      expect(edition.$or[0].userId).to.be.instanceOf(mongoose.Types.ObjectId);
      expect(edition.$or[0].userId.toString()).to.equal(OWNER_ID);
      expect(scoped.projectId.$in.map(String)).to.deep.equal([projectId.toString()]);
    });

    it('skips the aggregate entirely when there are no projects on the page', async () => {
      stubFindChain([]);
      sinon.stub(Project, 'countDocuments').resolves(0);
      const aggregateStub = sinon.stub(ChatSession, 'aggregate').resolves([]);

      await ProjectService.list(ORG_ID, OWNER_ID, {
        page: 1,
        limit: 20,
        scope: 'mine',
        includeArchived: false,
        visibleConversations: VISIBLE,
      });

      expect(aggregateStub.called).to.equal(false);
    });

    it('sorts by the caller\'s own pin and never exposes who else pinned', async () => {
      const otherUser = new mongoose.Types.ObjectId();
      const aggregateStub = stubFindChain([
        {
          _id: new mongoose.Types.ObjectId(),
          orgId: new mongoose.Types.ObjectId(ORG_ID),
          userId: new mongoose.Types.ObjectId(OWNER_ID),
          members: [{ principalType: 'user', principalId: new mongoose.Types.ObjectId(MEMBER_ID), role: 'editor' }],
          visibility: 'private',
          isPinned: false,
          pinnedBy: [otherUser],
        },
      ]);
      sinon.stub(Project, 'countDocuments').resolves(1);
      sinon.stub(ChatSession, 'aggregate').resolves([]);

      const { projects } = await ProjectService.list(ORG_ID, MEMBER_ID, {
        page: 1,
        limit: 20,
        scope: 'all',
        includeArchived: false,
        visibleConversations: VISIBLE,
      });

      const sortStage = aggregateStub.firstCall.args[0].find((stage: any) => stage.$sort);
      expect(Object.keys(sortStage.$sort)[0]).to.equal('callerPinned');
      expect(projects[0]?.isPinned).to.equal(false);
      expect(projects[0]).to.not.have.property('pinnedBy');
    });

  });

  describe('update', () => {
    let bumps: ReturnType<typeof stubAclBumps>;
    beforeEach(() => {
      bumps = stubAclBumps();
    });

    it('refuses edits while the project is archived', async () => {
      const project = makeProjectDoc({ isArchived: true });
      sinon.stub(Project, 'findOne').resolves(project);

      await expectRejection(
        ProjectService.update(ORG_ID, OWNER_ID, project._id.toString(), { name: 'New' }),
        ConflictError,
        /archived/,
      );
      expect(project.save.called).to.equal(false);
    });

    it('bumps aclVersion only when visibility actually changes', async () => {
      const project = makeProjectDoc({ aclVersion: 2 });
      sinon.stub(Project, 'findOne').resolves(project);
      await ProjectService.update(ORG_ID, OWNER_ID, project._id.toString(), { visibility: 'private' });
      expect(project.$inc.called).to.equal(false);
      await ProjectService.update(ORG_ID, OWNER_ID, project._id.toString(), { visibility: 'org' });
      expect(project.$inc.args).to.deep.equal([['aclVersion']]);
      expect(project.$inc.firstCall.calledBefore(project.save.secondCall), 'in the same save').to.equal(true);
      await ProjectService.update(ORG_ID, OWNER_ID, project._id.toString(), { name: 'x' });
      expect(project.$inc.callCount).to.equal(1);
      expect(bumps.project.called, 'no second write').to.equal(false);
    });

    it('throws BadRequestError when clearing the name to blank', async () => {
      const project = makeProjectDoc();
      sinon.stub(Project, 'findOne').resolves(project);
      await expectRejection(
        ProjectService.update(ORG_ID, OWNER_ID, project._id.toString(), { name: '   ' }),
        BadRequestError,
      );
    });

    it('applies simple field patches and saves', async () => {
      const project = makeProjectDoc();
      sinon.stub(Project, 'findOne').resolves(project);
      const updated = await ProjectService.update(ORG_ID, OWNER_ID, project._id.toString(), {
        name: '  Renamed  ',
        instructions: 'Be concise.',
      });
      expect(updated.name).to.equal('Renamed');
      expect(updated.instructions).to.equal('Be concise.');
      expect(project.save.called).to.equal(true);
    });

    // An editor who can't open a source is sent it without a name, and sends it back so.
    it('keeps the saved name of a source sent back without one, and saves the new source with its own', async () => {
      const project = makeProjectDoc({
        appliedFilters: {
          kb: [{ id: 'kb-board', name: 'Board Only', nodeType: 'app', connector: 'KB' }],
        },
      });
      sinon.stub(Project, 'findOne').resolves(project);
      const updated = await ProjectService.update(ORG_ID, OWNER_ID, project._id.toString(), {
        appliedFilters: {
          kb: [
            { id: 'kb-board', name: '', nodeType: 'app', connector: 'KB', unavailable: true } as any,
            { id: 'kb-notes', name: 'Launch Notes', nodeType: 'app', connector: 'KB' },
          ],
        },
      });
      expect(updated.appliedFilters?.kb).to.deep.equal([
        { id: 'kb-board', name: 'Board Only', nodeType: 'app', connector: 'KB' },
        { id: 'kb-notes', name: 'Launch Notes', nodeType: 'app', connector: 'KB' },
      ]);
    });

    it('refuses a new source sent without a name, saving nothing', async () => {
      const project = makeProjectDoc();
      sinon.stub(Project, 'findOne').resolves(project);
      await expectRejection(
        ProjectService.update(ORG_ID, OWNER_ID, project._id.toString(), {
          appliedFilters: { kb: [{ id: 'kb-new', name: '', nodeType: 'app', connector: 'KB' }] },
        }),
        BadRequestError,
        /needs a name/,
      );
      expect(project.save.called).to.equal(false);
    });

    it('throws ForbiddenError when a non-owner editor tries to change visibility', async () => {
      const project = makeProjectDoc({
        members: [
          {
            principalType: 'user',
            principalId: MEMBER_ID,
            role: 'editor',
          },
        ],
      });
      sinon.stub(Project, 'findOne').resolves(project);
      await expectRejection(
        ProjectService.update(ORG_ID, MEMBER_ID, project._id.toString(), {
          visibility: 'org',
        }),
        ForbiddenError,
      );
    });

    it('allows the owner to change visibility and chatSharing', async () => {
      const project = makeProjectDoc();
      sinon.stub(Project, 'findOne').resolves(project);
      const updated = await ProjectService.update(ORG_ID, OWNER_ID, project._id.toString(), {
        visibility: 'org',
        chatSharing: 'members',
      });
      expect(updated.visibility).to.equal('org');
      expect(updated.chatSharing).to.equal('members');
    });

    it('applies every optional field present in the patch', async () => {
      const project = makeProjectDoc();
      sinon.stub(Project, 'findOne').resolves(project);
      const patch = {
        description: 'Planning for Q3',
        icon: 'rocket',
        color: '#ff8800',
        instructions: 'Cite sources.',
        knowledgeScope: { apps: ['app-1'], kb: ['kb-1'] },
        appliedFilters: { apps: [{ id: 'app-1', name: 'Drive', nodeType: 'app', connector: 'DRIVE' }] },
        tools: ['web-search'],
      };

      const updated = await ProjectService.update(ORG_ID, OWNER_ID, project._id.toString(), patch as any);

      expect(updated).to.deep.include(patch);
      expect(project.save.calledOnce).to.equal(true);
    });

    it('leaves fields absent from the patch untouched', async () => {
      const project = makeProjectDoc({
        description: 'Original description',
        instructions: 'Original instructions',
        tools: ['web-search'],
        visibility: 'org',
      });
      sinon.stub(Project, 'findOne').resolves(project);

      const updated = await ProjectService.update(ORG_ID, OWNER_ID, project._id.toString(), {
        icon: 'rocket',
      });

      expect(updated.name).to.equal('Test Project');
      expect(updated.description).to.equal('Original description');
      expect(updated.instructions).to.equal('Original instructions');
      expect(updated.tools).to.deep.equal(['web-search']);
      expect(updated.visibility).to.equal('org');
    });

    it('lets an explicit empty value clear a field, unlike an absent one', async () => {
      const project = makeProjectDoc({ instructions: 'Original instructions', tools: ['web-search'] });
      sinon.stub(Project, 'findOne').resolves(project);

      const updated = await ProjectService.update(ORG_ID, OWNER_ID, project._id.toString(), {
        instructions: '',
        tools: [],
      });

      expect(updated.instructions).to.equal('');
      expect(updated.tools).to.deep.equal([]);
    });

    it('throws ForbiddenError when a non-owner editor changes chatSharing alone, saving nothing', async () => {
      const project = makeProjectDoc({
        members: [
          {
            principalType: 'user',
            principalId: MEMBER_ID,
            role: 'editor',
          },
        ],
      });
      sinon.stub(Project, 'findOne').resolves(project);

      await expectRejection(
        ProjectService.update(ORG_ID, MEMBER_ID, project._id.toString(), {
          name: 'Sneaky rename',
          chatSharing: 'members',
        }),
        ForbiddenError,
        /Only the project owner can change sharing settings/,
      );

      expect(project.name).to.equal('Test Project');
      expect(project.save.called).to.equal(false);
    });

    it('throws ForbiddenError for a viewer, saving nothing', async () => {
      const project = makeProjectDoc({
        members: [
          {
            principalType: 'user',
            principalId: MEMBER_ID,
            role: 'viewer',
          },
        ],
      });
      sinon.stub(Project, 'findOne').resolves(project);

      await expectRejection(
        ProjectService.update(ORG_ID, MEMBER_ID, project._id.toString(), { name: 'Renamed' }),
        ForbiddenError,
        /needs the editor role/,
      );

      expect(project.save.called).to.equal(false);
    });

    it('throws NotFoundError for an outsider, hiding that the project exists', async () => {
      const project = makeProjectDoc();
      sinon.stub(Project, 'findOne').resolves(project);

      await expectRejection(
        ProjectService.update(ORG_ID, OUTSIDER_ID, project._id.toString(), { name: 'Renamed' }),
        NotFoundError,
      );

      expect(project.save.called).to.equal(false);
    });
  });

  describe('setPinned / setArchived', () => {
    const viewerRow = {
      principalType: 'user',
      principalId: new mongoose.Types.ObjectId(MEMBER_ID),
      role: 'viewer',
    };

    it('lets a viewer pin, adding only their own id atomically', async () => {
      const project = makeProjectDoc({ members: [viewerRow] });
      sinon.stub(Project, 'findOne').resolves(project);
      const updateStub = sinon.stub(Project, 'findOneAndUpdate').resolves(project);

      await ProjectService.setPinned(ORG_ID, MEMBER_ID, project._id.toString(), true);

      const [, update] = updateStub.firstCall.args as any[];
      expect(update.$addToSet.pinnedBy.toString()).to.equal(MEMBER_ID);
      expect(update).to.not.have.property('$set');
    });

    it('clears the legacy project-wide pin when the owner unpins', async () => {
      const project = makeProjectDoc({ isPinned: true });
      sinon.stub(Project, 'findOne').resolves(project);
      const updateStub = sinon.stub(Project, 'findOneAndUpdate').resolves(project);

      await ProjectService.setPinned(ORG_ID, OWNER_ID, project._id.toString(), false);

      const [, update] = updateStub.firstCall.args as any[];
      expect(update.$pull.pinnedBy.toString()).to.equal(OWNER_ID);
      expect(update.$set).to.deep.equal({ isPinned: false });
    });

    it('reads a legacy project-wide pin as the owner\'s pin only', () => {
      const project = makeProjectDoc({ isPinned: true });
      expect(ProjectService.isPinnedFor(project, OWNER_ID)).to.equal(true);
      expect(ProjectService.isPinnedFor(project, MEMBER_ID)).to.equal(false);
    });

    it('refuses archive from an editor', async () => {
      const project = makeProjectDoc({ members: [{ ...viewerRow, role: 'editor' }] });
      sinon.stub(Project, 'findOne').resolves(project);

      await expectRejection(
        ProjectService.setArchived(ORG_ID, MEMBER_ID, project._id.toString(), true),
        ForbiddenError,
      );
      expect(project.save.called).to.equal(false);
    });

    it('sets archivedBy on archive and clears it on unarchive', async () => {
      const project = makeProjectDoc();
      sinon.stub(Project, 'findOne').resolves(project);
      const archived = await ProjectService.setArchived(ORG_ID, OWNER_ID, project._id.toString(), true);
      expect(archived.isArchived).to.equal(true);
      expect(archived.archivedBy?.toString()).to.equal(OWNER_ID);

      const unarchived = await ProjectService.setArchived(ORG_ID, OWNER_ID, project._id.toString(), false);
      expect(unarchived.isArchived).to.equal(false);
      expect(unarchived.archivedBy).to.equal(undefined);
    });
  });

  describe('softDelete', () => {
    const originalRs = process.env.REPLICA_SET_AVAILABLE;

    afterEach(() => {
      if (originalRs === undefined) delete process.env.REPLICA_SET_AVAILABLE;
      else process.env.REPLICA_SET_AVAILABLE = originalRs;
    });

    it('throws ForbiddenError for a non-owner (editor) caller', async () => {
      const project = makeProjectDoc({
        members: [
          {
            principalType: 'user',
            principalId: MEMBER_ID,
            role: 'editor',
          },
        ],
      });
      sinon.stub(Project, 'findOne').resolves(project);
      await expectRejection(
        ProjectService.softDelete(ORG_ID, MEMBER_ID, project._id.toString()),
        ForbiddenError,
      );
    });

    it('is idempotent — a no-op when already deleted', async () => {
      const project = makeProjectDoc({ isDeleted: true });
      const findOneStub = sinon.stub(Project, 'findOne').resolves(project);
      const updateManyStub = sinon.stub(ChatSession, 'updateMany').resolves({} as any);

      await ProjectService.softDelete(ORG_ID, OWNER_ID, project._id.toString());

      // Found through the deleted-project lookup, not assertAccess (which skips deleted ones).
      expect(findOneStub.firstCall.args[0]).to.deep.include({ isDeleted: true });
      expect(updateManyStub.called).to.equal(false);
      expect(project.save.called).to.equal(false);
    });
  });

  describe('purgeDeleted', () => {
    const stubFind = (ids: string[]) => {
      const exec = sinon.stub().resolves(ids.map((id) => ({ _id: id })));
      const chain: any = {
        sort: sinon.stub().returnsThis(),
        limit: sinon.stub().returnsThis(),
        lean: sinon.stub().returnsThis(),
        exec,
      };
      return sinon.stub(Project, 'find').returns(chain);
    };
    const window = (over: Record<string, unknown> = {}) => ({
      deletedBefore: new Date(1_000_000),
      deletedSince: new Date(500_000),
      limit: 2,
      dryRun: false,
      ...over,
    });

    it('marks the chats deleted, then removes each project that is still deleted', async () => {
      const ids = [
        new mongoose.Types.ObjectId().toString(),
        new mongoose.Types.ObjectId().toString(),
      ];
      stubFind(ids);
      // the chats a project's deletion marks deleted, read for their change rows
      sinon.stub(ChatSession, 'find').returns({ lean: () => Promise.resolve([{ _id: new mongoose.Types.ObjectId() }]) } as never);
      const chats = sinon
        .stub(ChatSession, 'updateMany')
        .resolves({ modifiedCount: 1 } as any);
      const del = sinon
        .stub(Project, 'deleteOne')
        .onFirstCall()
        .resolves({ deletedCount: 1 } as any)
        .onSecondCall()
        .resolves({ deletedCount: 0 } as any);

      const result = await ProjectService.purgeDeleted(ORG_ID, window());

      expect(result).to.deep.equal({ found: 2, purged: 1, more: true });
      expect(chats.callCount).to.equal(2);
      expect(chats.firstCall.calledBefore(del.firstCall)).to.equal(true);
      expect(del.firstCall.args[0]).to.deep.include({ isDeleted: true });
    });

    it('selects deleted projects by their recorded delete time, never by their last write', async () => {
      const find = stubFind([]);
      const dated = sinon
        .stub(Project, 'updateMany')
        .resolves({ modifiedCount: 0 } as any);

      await ProjectService.purgeDeleted(ORG_ID, window());
      const bounded = find.firstCall.args[0] as any;
      expect(bounded.isDeleted).to.equal(true);
      expect(bounded.updatedAt).to.equal(undefined);
      expect(bounded.deletedAt).to.deep.equal({ $lte: 1_000_000, $gte: 500_000 });
      expect(dated.called).to.equal(false);
    });

    it('dates undated deletes only on a live run that takes the earlier ones, so they wait a grace window', async () => {
      const find = stubFind([]);
      const dated = sinon
        .stub(Project, 'updateMany')
        .resolves({ modifiedCount: 3 } as any);

      await ProjectService.purgeDeleted(ORG_ID, window({ deletedSince: null, dryRun: true }));
      expect(dated.called).to.equal(false);

      await ProjectService.purgeDeleted(ORG_ID, window({ deletedSince: null }));
      const [filter, update, options] = dated.firstCall.args as any[];
      expect(filter).to.deep.include({ isDeleted: true, deletedAt: { $exists: false } });
      expect(update.$set.deletedAt).to.be.a('number');
      expect(options).to.deep.equal({ timestamps: false });
      expect(dated.calledBefore(find.secondCall as never)).to.equal(true);
      expect((find.secondCall.args[0] as any).deletedAt).to.deep.equal({ $lte: 1_000_000 });
    });

    it('stamps the delete time when a project is deleted', async () => {
      const project = makeProjectDoc();
      sinon.stub(Project, 'findOne').resolves(project);
      await getProjectRepository().markDeleted(project._id.toString(), OWNER_ID);
      expect(project.deletedAt).to.be.a('number');
      expect(project.save.called).to.equal(true);
    });

    it('only counts on a dry run', async () => {
      stubFind([new mongoose.Types.ObjectId().toString()]);
      const chats = sinon.stub(ChatSession, 'updateMany');
      const del = sinon.stub(Project, 'deleteOne');

      const result = await ProjectService.purgeDeleted(
        ORG_ID,
        window({ dryRun: true }),
      );

      expect(result).to.deep.equal({ found: 1, purged: 0, more: false });
      expect(chats.called).to.equal(false);
      expect(del.called).to.equal(false);
    });
  });

  describe('isDeletedByOwner', () => {
    it('is true only for the owner of a deleted project', async () => {
      const project = makeProjectDoc({ isDeleted: true });
      sinon.stub(Project, 'findOne').resolves(project);

      expect(await ProjectService.isDeletedByOwner(ORG_ID, OWNER_ID, project._id.toString())).to.equal(true);
      expect(await ProjectService.isDeletedByOwner(ORG_ID, OUTSIDER_ID, project._id.toString())).to.equal(false);
    });

    it('is false when no deleted project matches, or the id is malformed', async () => {
      sinon.stub(Project, 'findOne').resolves(null);

      expect(
        await ProjectService.isDeletedByOwner(ORG_ID, OWNER_ID, new mongoose.Types.ObjectId().toString()),
      ).to.equal(false);
      expect(await ProjectService.isDeletedByOwner(ORG_ID, OWNER_ID, 'not-an-id')).to.equal(false);
    });

    it('is false for a live project', async () => {
      const project = makeProjectDoc();
      sinon.stub(Project, 'findOne').resolves(project);

      expect(await ProjectService.isDeletedByOwner(ORG_ID, OWNER_ID, project._id.toString())).to.equal(false);
    });

    it('is a no-op when another delete lands between the two lookups', async () => {
      const deleted = makeProjectDoc({ isDeleted: true });
      const findOneStub = sinon.stub(Project, 'findOne');
      findOneStub.onCall(0).resolves(null); // isDeletedByOwner: not deleted yet
      findOneStub.onCall(1).resolves(null); // assertAccess: deleted meanwhile
      findOneStub.onCall(2).resolves(deleted); // recheck: deleted by the owner
      const updateManyStub = sinon.stub(ChatSession, 'updateMany').resolves();

      await ProjectService.softDelete(ORG_ID, OWNER_ID, deleted._id.toString());

      expect(findOneStub.callCount).to.equal(3);
      expect(updateManyStub.called).to.equal(false);
    });

    it('soft-deletes the project\'s chats instead of unlinking them, before marking the project deleted (non-replica-set path)', async () => {
      const project = makeProjectDoc();
      sinon.stub(Project, 'findOne').resolves(project);
      const chatId = new mongoose.Types.ObjectId();
      // The chats the write took, read back by its own stamp for the access-version bump.
      const reads = sinon.stub(ChatSession, 'find').returns({ lean: () => Promise.resolve([{ _id: chatId }]) } as never);
      const bumps = stubAclBumps();
      // The project-wide write changed that one chat.
      bumps.chat.onFirstCall().returns(Promise.resolve({ modifiedCount: 1 }));

      await ProjectService.softDelete(ORG_ID, OWNER_ID, project._id.toString());

      const [softDelete, chatBump] = bumps.chat.getCalls();
      expect(softDelete?.calledBefore(project.save.firstCall)).to.equal(true);
      expect(softDelete?.args[0]).to.deep.equal({
        orgId: new mongoose.Types.ObjectId(ORG_ID),
        projectId: new mongoose.Types.ObjectId(project._id),
        isDeleted: { $ne: true },
        // only the chats it read
        _id: { $in: [new mongoose.Types.ObjectId(String(chatId))] },
      });
      const update = softDelete?.args[1] as { $set: Record<string, unknown> };
      expect(update.$set).to.include({ isDeleted: true });
      expect(String(update.$set.deletedBy)).to.equal(OWNER_ID);
      expect(update.$set.lastActivityAt).to.be.a('number');
      // Read back by the write's own stamp: what this delete took, not what another writer changed.
      const stamp = update.$set.deletedAt;
      expect(stamp).to.be.a('number');
      // The write first reads the live chats it takes (each gets its change row); the read-back is the last read.
      expect(reads.lastCall.calledAfter(softDelete!)).to.equal(true);
      expect(reads.lastCall.args[0]).to.deep.equal({
        orgId: new mongoose.Types.ObjectId(ORG_ID),
        projectId: new mongoose.Types.ObjectId(project._id),
        isDeleted: true,
        deletedBy: new mongoose.Types.ObjectId(OWNER_ID),
        deletedAt: stamp,
      });
      // The access versions move after the change: the chats the write took, then the project.
      expect(chatBump?.args).to.deep.equal(BUMP(chatId));
      expect(project.save.calledBefore(bumps.project)).to.equal(true);
      expect(bumps.project.firstCall.args).to.deep.equal(BUMP(project._id));
      expect(project.isDeleted).to.equal(true);
      expect(project.deletedBy?.toString()).to.equal(OWNER_ID);
    });
  });

  describe('unlinkProject without a transaction', () => {
    it('returns exactly the chats it unlinked, not those another writer moved meanwhile', async () => {
      const [unlinked, moved] = [new mongoose.Types.ObjectId(), new mongoose.Types.ObjectId()];
      stubUnlinkReads([[{ _id: unlinked }, { _id: moved }]]);
      // `moved` went to another project between the read and its write; afterwards nothing tells the two apart.
      sinon.stub(ChatSession, 'updateOne').callsFake(((filter: { _id: unknown }) =>
        Promise.resolve({ modifiedCount: String(filter._id) === String(unlinked) ? 1 : 0 })) as never);
      sinon.stub(ChatSession, 'updateMany').resolves({ modifiedCount: 1 } as never);
      const ids = await runWithOrgContext(
        makeOrgContext({ orgId: ORG_ID, userId: OWNER_ID, kind: 'user', source: 'jwt' }),
        () => new MongoConversationRepository().unlinkProject(new mongoose.Types.ObjectId().toString()),
      );
      expect(ids).to.deep.equal([String(unlinked)]);
    });
  });

  describe('buildContext', () => {
    it('omits instructions when blank and passes through knowledgeScope, tools, and linkedKnowledgeBaseId', () => {
      const project = makeProjectDoc({
        instructions: '',
        knowledgeScope: { apps: ['app-1'] },
        tools: ['gmail.send_email'],
        linkedKnowledgeBaseId: 'hidden-kb-1',
      });
      const context = ProjectService.buildContext(project);
      expect(context.instructions).to.equal(undefined);
      expect(context.knowledgeScope).to.deep.equal({ apps: ['app-1'] });
      expect(context.tools).to.deep.equal(['gmail.send_email']);
      expect(context.linkedKnowledgeBaseId).to.equal('hidden-kb-1');
    });

    it('defaults tools to [] and linkedKnowledgeBaseId to null when unset', () => {
      const context = ProjectService.buildContext(makeProjectDoc({ tools: undefined, linkedKnowledgeBaseId: undefined }));
      expect(context.tools).to.deep.equal([]);
      expect(context.linkedKnowledgeBaseId).to.equal(null);
    });

    it('includes instructions when non-blank', () => {
      const project = makeProjectDoc({ instructions: 'Always cite sources.' });
      const context = ProjectService.buildContext(project);
      expect(context.instructions).to.equal('Always cite sources.');
    });

    it('trims instructions and treats whitespace-only as absent', () => {
      const trimmed = ProjectService.buildContext(
        makeProjectDoc({ instructions: '  Always cite sources.  ' }),
      );
      expect(trimmed.instructions).to.equal('Always cite sources.');

      const blank = ProjectService.buildContext(
        makeProjectDoc({ instructions: '   ' }),
      );
      expect(blank.instructions).to.equal(undefined);
    });
  });

  describe('listMembers', () => {
    const members = [
      {
        principalType: 'user',
        principalId: MEMBER_ID,
        role: 'viewer',
      },
    ];

    beforeEach(() => {
      sinon.stub(Users, 'find').returns({
        lean: () => ({
          exec: sinon.stub().resolves([
            { _id: new mongoose.Types.ObjectId(MEMBER_ID), fullName: 'Ada Member', email: 'ada@example.com' },
          ]),
        }),
      } as any);
    });

    it('returns the member list to the owner with each user\'s name and email', async () => {
      const project = makeProjectDoc({ members });
      sinon.stub(Project, 'findOne').resolves(project);

      const listed = await ProjectService.listMembers(ORG_ID, OWNER_ID, project._id.toString());

      expect(listed).to.deep.equal([
        { ...members[0], name: 'Ada Member', email: 'ada@example.com' },
      ]);
    });

    it('returns the member list to a plain viewer', async () => {
      const project = makeProjectDoc({ members });
      sinon.stub(Project, 'findOne').resolves(project);

      const listed = await ProjectService.listMembers(ORG_ID, MEMBER_ID, project._id.toString());

      expect(listed).to.have.length(1);
    });

    it('returns the member list to a caller whose only access is through a team', async () => {
      const teamId = new mongoose.Types.ObjectId().toString();
      const project = makeProjectDoc({
        members: [
          { principalType: 'team', principalId: teamId, role: 'viewer' },
        ],
      });
      sinon.stub(Project, 'findOne').resolves(project);

      const listed = await ProjectService.listMembers(ORG_ID, OUTSIDER_ID, project._id.toString(), [teamId]);

      expect(listed).to.have.length(1);
    });

    it('throws NotFoundError for an outsider, without leaking who the members are', async () => {
      const project = makeProjectDoc({ members });
      sinon.stub(Project, 'findOne').resolves(project);

      await expectRejection(
        ProjectService.listMembers(ORG_ID, OUTSIDER_ID, project._id.toString()),
        NotFoundError,
      );
    });

    it('throws NotFoundError for the owner\'s id presented under another org', async () => {
      const project = makeProjectDoc({ members });
      sinon.stub(Project, 'findOne').resolves(project);

      await expectRejection(
        ProjectService.listMembers(OTHER_ORG_ID, OWNER_ID, project._id.toString()),
        NotFoundError,
      );
    });

    it('throws BadRequestError for a malformed project id, without querying', async () => {
      const findOneStub = sinon.stub(Project, 'findOne');

      await expectRejection(ProjectService.listMembers(ORG_ID, OWNER_ID, 'not-an-id'), BadRequestError);

      expect(findOneStub.called).to.equal(false);
    });
  });

  describe('upsertMembers', () => {
    let bumps: ReturnType<typeof stubAclBumps>;
    /** Who was told they were added. */
    let noticesFor: unknown[];
    beforeEach(() => {
      bumps = stubAclBumps();
      noticesFor = [];
      setUserRepository({ getAny: async () => ({ fullName: 'Asha' }) } as never);
      setNotificationRepository({
        insertNew: async (rows: Array<{ assignedTo: unknown }>) => {
          noticesFor.push(...rows.map((row) => row.assignedTo));
          return { inserted: [], duplicates: 0, refused: [] };
        },
      } as never);
    });
    afterEach(() => {
      setUserRepository();
      setNotificationRepository();
    });

    it('stores a team id as the graph id string, not an ObjectId', async () => {
      const project = makeProjectDoc();
      sinon.stub(Project, 'findOne').resolves(project);

      const updated = await ProjectService.upsertMembers(ORG_ID, OWNER_ID, project._id.toString(), [
        { principalId: 'a3e8fa11-0000-team', principalType: 'team', role: 'viewer' },
      ]);

      expect(updated.members[0]?.principalId).to.equal('a3e8fa11-0000-team');
    });

    it('waits for the caller to note the change, and stores nothing when that fails or the caller may not write', async () => {
      const project = makeProjectDoc();
      sinon.stub(Project, 'findOne').resolves(project);
      const save = (caller: string, note: () => Promise<void>) =>
        ProjectService.upsertMembers(
          ORG_ID, caller, project._id.toString(), [{ principalId: 'team-1', principalType: 'team', role: 'viewer' }], note,
        );

      const down = sinon.stub().rejects(new Error('store down'));
      await expectRejection(save(OWNER_ID, down), Error, /store down/);
      expect(project.members).to.deep.equal([]);
      const noted = sinon.stub().callsFake(async () => {
        await new Promise((resolve) => setImmediate(resolve));
        expect(project.members).to.deep.equal([]);
      });
      await expectRejection(save(new mongoose.Types.ObjectId().toString(), noted), NotFoundError);
      expect(noted.called).to.equal(false);
      await save(OWNER_ID, noted);
      expect(noted.calledOnce).to.equal(true);
      expect(project.members).to.have.length(1);
    });

    it('refuses member changes while the project is archived', async () => {
      const project = makeProjectDoc({ isArchived: true });
      sinon.stub(Project, 'findOne').resolves(project);

      await expectRejection(
        ProjectService.upsertMembers(ORG_ID, OWNER_ID, project._id.toString(), [
          { principalId: MEMBER_ID, role: 'viewer' },
        ]),
        ConflictError,
      );
    });

    it('throws ForbiddenError when the caller is not the owner', async () => {
      const project = makeProjectDoc({
        members: [
          {
            principalType: 'user',
            principalId: MEMBER_ID,
            role: 'editor',
          },
        ],
      });
      sinon.stub(Project, 'findOne').resolves(project);
      await expectRejection(
        ProjectService.upsertMembers(ORG_ID, MEMBER_ID, project._id.toString(), [
          { principalId: OUTSIDER_ID, role: 'viewer' },
        ]),
        ForbiddenError,
      );
    });

    it('bumps aclVersion after the member change', async () => {
      const project = makeProjectDoc();
      sinon.stub(Project, 'findOne').resolves(project);
      await ProjectService.upsertMembers(ORG_ID, OWNER_ID, project._id.toString(), [
        { principalId: MEMBER_ID, role: 'viewer' },
      ]);
      expect(bumps.project.calledOnce).to.equal(true);
      expect(bumps.project.firstCall.args).to.deep.equal(BUMP(project._id));
      expect(project.save.calledBefore(bumps.project)).to.equal(true);
    });

    it('never adds the owner as a member row', async () => {
      const project = makeProjectDoc();
      sinon.stub(Project, 'findOne').resolves(project);
      const updated = await ProjectService.upsertMembers(ORG_ID, OWNER_ID, project._id.toString(), [
        { principalId: OWNER_ID, role: 'editor' },
      ]);
      expect(updated.members).to.have.lengthOf(0);
    });

    it('adds a new member and updates the role of an existing one', async () => {
      const project = makeProjectDoc({
        members: [
          {
            principalType: 'user',
            principalId: MEMBER_ID,
            role: 'viewer',
          },
        ],
      });
      sinon.stub(Project, 'findOne').resolves(project);
      const updated = await ProjectService.upsertMembers(ORG_ID, OWNER_ID, project._id.toString(), [
        { principalId: MEMBER_ID, role: 'editor' },
        { principalId: OUTSIDER_ID, role: 'viewer' },
      ]);
      expect(updated.members).to.have.lengthOf(2);
      const existing: any = updated.members.find(
        (m: any) => m.principalId.toString() === MEMBER_ID,
      );
      expect(existing?.role).to.equal('editor');
      const added: any = updated.members.find(
        (m: any) => m.principalId.toString() === OUTSIDER_ID,
      );
      expect(added?.role).to.equal('viewer');
      expect(added?.addedBy.toString()).to.equal(OWNER_ID);
      expect(noticesFor).to.deep.equal([OUTSIDER_ID]);
    });

    it('adds a team member distinctly from a user member sharing the same principalId', async () => {
      const sharedId = new mongoose.Types.ObjectId().toString();
      const project = makeProjectDoc({
        members: [
          { principalType: 'user', principalId: sharedId, role: 'viewer' },
        ],
      });
      sinon.stub(Project, 'findOne').resolves(project);
      const updated = await ProjectService.upsertMembers(ORG_ID, OWNER_ID, project._id.toString(), [
        { principalId: sharedId, principalType: 'team', role: 'editor' },
      ]);
      expect(updated.members).to.have.lengthOf(2);
      const userRow: any = updated.members.find((m: any) => m.principalType === 'user');
      const teamRow: any = updated.members.find((m: any) => m.principalType === 'team');
      expect(userRow?.role).to.equal('viewer');
      expect(teamRow?.role).to.equal('editor');
    });
  });

  describe('removeMember', () => {
    let bumps: ReturnType<typeof stubAclBumps>;
    beforeEach(() => {
      bumps = stubAclBumps();
    });

    it('throws ForbiddenError when a non-owner removes someone else', async () => {
      const project = makeProjectDoc({
        members: [
          {
            principalType: 'user',
            principalId: MEMBER_ID,
            role: 'editor',
          },
          {
            principalType: 'user',
            principalId: new mongoose.Types.ObjectId(OUTSIDER_ID),
            role: 'viewer',
          },
        ],
      });
      sinon.stub(Project, 'findOne').resolves(project);
      await expectRejection(
        ProjectService.removeMember(ORG_ID, MEMBER_ID, project._id.toString(), OUTSIDER_ID),
        ForbiddenError,
      );
    });

    it('lets a member remove themselves to leave', async () => {
      const project = makeProjectDoc({
        members: [
          { principalType: 'user', principalId: new mongoose.Types.ObjectId(MEMBER_ID), role: 'viewer' },
        ],
      });
      sinon.stub(Project, 'findOne').resolves(project);

      const { project: updated, removed } = await ProjectService.removeMember(
        ORG_ID,
        MEMBER_ID,
        project._id.toString(),
        MEMBER_ID,
      );

      expect(removed).to.equal(true);
      expect(updated.members).to.have.lengthOf(0);
    });

    it('runs beforeSave before saving, and saves nothing when it fails', async () => {
      const project = makeProjectDoc({
        members: [
          { principalType: 'user', principalId: new mongoose.Types.ObjectId(MEMBER_ID), role: 'viewer' },
        ],
      });
      sinon.stub(Project, 'findOne').resolves(project);
      const beforeSave = sinon.stub().rejects(new Error('KB service unavailable'));

      try {
        await ProjectService.removeMember(
          ORG_ID,
          OWNER_ID,
          project._id.toString(),
          MEMBER_ID,
          'user',
          [],
          beforeSave,
        );
        expect.fail('Expected rejection');
      } catch (error: any) {
        expect(error.message).to.equal('KB service unavailable');
      }
      expect(beforeSave.calledOnce).to.equal(true);
      expect(project.save.called).to.equal(false);
    });

    describe('when another save of the project comes in between', () => {
      const row = (principalId: string) => ({
        principalType: 'user', principalId: new mongoose.Types.ObjectId(principalId), role: 'viewer',
      });
      const conflict = () => Object.assign(new Error('No matching document found'), { name: 'VersionError' });
      /** Each read of the project in turn: once for the caller's access, once for the write. */
      const reads = (...docs: any[]) => {
        const find = sinon.stub(Project, 'findOne');
        docs.forEach((doc, i) => find.onCall(i).resolves(doc));
        return find;
      };
      const remove = (beforeSave?: () => Promise<void>) =>
        ProjectService.removeMember(ORG_ID, OWNER_ID, PROJECT_ID, MEMBER_ID, 'user', [], beforeSave);
      const PROJECT_ID = new mongoose.Types.ObjectId().toString();
      let stale: any;

      beforeEach(() => {
        stale = makeProjectDoc({ members: [row(MEMBER_ID), row(OUTSIDER_ID)] });
        stale.save.rejects(conflict());
      });

      it('removes the person from the project as it is then, and does not bring the other one back', async () => {
        const now = makeProjectDoc({ members: [row(MEMBER_ID)] });
        reads(stale, stale, now, now);
        const beforeSave = sinon.stub().resolves();

        const { project, removed } = await remove(beforeSave);

        expect(removed).to.equal(true);
        expect(project.members).to.have.lengthOf(0);
        expect(stale.save.calledOnce).to.equal(true);
        expect(beforeSave.callCount).to.equal(2);
        expect(bumps.project.calledOnce).to.equal(true);
      });

      it('removes nobody when the person is gone by then', async () => {
        const now = makeProjectDoc({ members: [row(OUTSIDER_ID)] });
        reads(stale, stale, now, now);

        expect((await remove()).removed).to.equal(false);
        expect(now.save.called).to.equal(false);
      });

      it('refuses when the caller is not the owner any more', async () => {
        const now = makeProjectDoc({
          userId: new mongoose.Types.ObjectId(), members: [row(MEMBER_ID), row(OWNER_ID)],
        });
        reads(stale, stale, now, now);

        await expectRejection(remove(), ForbiddenError);
        expect(now.save.called).to.equal(false);
      });

      it('answers a conflict after the second try, also when members are added', async () => {
        sinon.stub(Project, 'findOne').callsFake((async () => ({
          ...stale, members: [row(MEMBER_ID), row(OUTSIDER_ID)],
        })) as any);

        await expectRejection(remove(), ConflictError);
        expect(stale.save.callCount).to.equal(2);
        await expectRejection(
          ProjectService.upsertMembers(ORG_ID, OWNER_ID, PROJECT_ID, [{ principalId: MEMBER_ID, role: 'editor' }]),
          ConflictError,
        );
        expect(stale.save.callCount).to.equal(4);
        expect(bumps.project.called).to.equal(false);
      });

      it('does not repeat any other failure', async () => {
        stale.save.rejects(new Error('store down'));
        sinon.stub(Project, 'findOne').resolves(stale);

        await expectRejection(remove(), Error, /^store down$/);
        expect(stale.save.calledOnce).to.equal(true);
      });
    });

    it('skips beforeSave when nobody matched', async () => {
      const project = makeProjectDoc();
      sinon.stub(Project, 'findOne').resolves(project);
      const beforeSave = sinon.stub().resolves();

      await ProjectService.removeMember(ORG_ID, OWNER_ID, project._id.toString(), MEMBER_ID, 'user', [], beforeSave);

      expect(beforeSave.called).to.equal(false);
    });

    it('reports removed=false without saving when nobody matched', async () => {
      const project = makeProjectDoc();
      sinon.stub(Project, 'findOne').resolves(project);

      const { removed } = await ProjectService.removeMember(
        ORG_ID,
        OWNER_ID,
        project._id.toString(),
        MEMBER_ID,
      );

      expect(removed).to.equal(false);
      expect(project.save.called).to.equal(false);
    });

    it('removes the matching member for the owner', async () => {
      const project = makeProjectDoc({
        members: [
          {
            principalType: 'user',
            principalId: MEMBER_ID,
            role: 'editor',
          },
        ],
      });
      sinon.stub(Project, 'findOne').resolves(project);
      const { project: updated } = await ProjectService.removeMember(
        ORG_ID,
        OWNER_ID,
        project._id.toString(),
        MEMBER_ID,
      );
      expect(updated.members).to.have.lengthOf(0);
      expect(bumps.project.firstCall.args).to.deep.equal(BUMP(project._id));
    });

    it('only removes the team row when principalType="team" is given, leaving a same-id user row intact', async () => {
      const sharedId = MEMBER_ID;
      const project = makeProjectDoc({
        members: [
          { principalType: 'user', principalId: sharedId, role: 'editor' },
          { principalType: 'team', principalId: sharedId, role: 'viewer' },
        ],
      });
      sinon.stub(Project, 'findOne').resolves(project);
      const { project: updated } = await ProjectService.removeMember(
        ORG_ID,
        OWNER_ID,
        project._id.toString(),
        MEMBER_ID,
        'team',
      );
      expect(updated.members).to.have.lengthOf(1);
      expect((updated.members[0] as any)?.principalType).to.equal('user');
    });

    it('defaults to removing a "user" principalType when none is given', async () => {
      const project = makeProjectDoc({
        members: [
          { principalType: 'user', principalId: MEMBER_ID, role: 'editor' },
        ],
      });
      sinon.stub(Project, 'findOne').resolves(project);
      const { project: updated } = await ProjectService.removeMember(
        ORG_ID,
        OWNER_ID,
        project._id.toString(),
        MEMBER_ID,
      );
      expect(updated.members).to.have.lengthOf(0);
    });
  });

  describe('findProjectsWithLinkedKbForUser', () => {
    it('returns projects where the user is a member and a linked KB exists', async () => {
      const linkedProject = makeProjectDoc({ linkedKnowledgeBaseId: 'kb-1' });
      const findStub = sinon.stub(Project, 'find').resolves([linkedProject] as any);
      const result = await ProjectService.findProjectsWithLinkedKbForUser(ORG_ID, MEMBER_ID);
      expect(result.map((p) => p._id)).to.deep.equal([linkedProject._id.toString()]);
      const findFilter = findStub.firstCall.args[0] as any;
      expect(findFilter.orgId.toString()).to.equal(ORG_ID);
      expect(findFilter.linkedKnowledgeBaseId).to.deep.equal({ $ne: null });
    });
  });

  describe('removeUserFromAllProjects', () => {
    it('pulls the user from every project member list in the org', async () => {
      const memberOf = new mongoose.Types.ObjectId();
      // One conditional write per project the user is in, so each project pulled is one returned.
      const pulls = stubTakeOneAtATime(Project, [{ _id: memberOf }]);
      const bumps = stubAclBumps();
      await ProjectService.removeUserFromAllProjects(ORG_ID, MEMBER_ID);
      const [filter, update] = pulls.firstCall.args as any[];
      expect(filter.orgId.toString()).to.equal(ORG_ID);
      expect(filter.members.$elemMatch.principalId.toString()).to.equal(MEMBER_ID);
      expect(update.$pull.members.principalId.toString()).to.equal(MEMBER_ID);
      // Only the projects the user was pulled from move their access version, after the pull.
      expect(bumps.project.getCalls().map((c) => c.args)).to.deep.equal([BUMP(memberOf)]);
    });

    it('moves the version of a project already pulled when a later pull fails', async () => {
      const pulled = new mongoose.Types.ObjectId();
      let calls = 0;
      sinon.stub(Project, 'findOneAndUpdate').callsFake((() => ({
        lean: () => (calls++ === 0 ? Promise.resolve({ _id: pulled }) : Promise.reject(new Error('db down'))),
      })) as never);
      const bumps = stubAclBumps();
      try {
        await ProjectService.removeUserFromAllProjects(ORG_ID, MEMBER_ID);
        expect.fail('Expected rejection');
      } catch (error: any) {
        expect(error.message).to.equal('db down');
      }
      // A retry no longer finds that membership, so only this call can move the version.
      expect(bumps.project.getCalls().map((c) => c.args)).to.deep.equal([BUMP(pulled)]);
    });

    it('propagates DB failures so the caller can abort and retry', async () => {
      sinon.stub(Project, 'findOneAndUpdate').returns({ lean: () => Promise.reject(new Error('db down')) } as never);
      try {
        await ProjectService.removeUserFromAllProjects(ORG_ID, MEMBER_ID);
        expect.fail('Expected rejection');
      } catch (error: any) {
        expect(error.message).to.equal('db down');
      }
    });
  });

  describe('getAccessibleProjectIds', () => {
    it('returns ids for owner, member, and org-visible projects', async () => {
      const ids = [new mongoose.Types.ObjectId(), new mongoose.Types.ObjectId()];
      const chain: any = {
        lean: sinon.stub().resolves(ids.map((id) => ({ _id: id }))),
      };
      const findStub = sinon.stub(Project, 'find').returns(chain);
      const result = await ProjectService.getAccessibleProjectIds(ORG_ID, OWNER_ID);
      expect(result).to.deep.equal(ids.map(String));
      const filter = findStub.firstCall.args[0] as any;
      expect(filter.$or).to.have.lengthOf(3);
    });

    it('includes projects shared with one of the caller\'s teams', async () => {
      const findStub = sinon
        .stub(Project, 'find')
        .returns({ lean: sinon.stub().resolves([]) } as any);

      await ProjectService.getAccessibleProjectIds(ORG_ID, OWNER_ID, ['team-1']);

      const filter = findStub.firstCall.args[0] as any;
      const teamClause = filter.$or.find(
        (clause: any) => clause.members?.$elemMatch?.principalType === 'team',
      );
      expect(teamClause.members.$elemMatch.principalId).to.deep.equal({ $in: ['team-1'] });
    });
  });

  describe('touchActivity', () => {
    it('bumps lastActivityAt', async () => {
      const updateOneStub = sinon.stub(Project, 'updateOne').resolves({} as any);
      const projectId = new mongoose.Types.ObjectId().toString();
      await ProjectService.touchActivity(projectId);
      expect(updateOneStub.calledOnce).to.equal(true);
    });

    it('never throws when the update fails (best-effort)', async () => {
      sinon.stub(Project, 'updateOne').rejects(new Error('db down'));
      await ProjectService.touchActivity(new mongoose.Types.ObjectId().toString());
    });

    it('never throws when the driver rejects with something other than an Error', async () => {
      sinon.stub(Project, 'updateOne').callsFake((() => Promise.reject('db down')) as any);
      await ProjectService.touchActivity(new mongoose.Types.ObjectId().toString());
    });

    it('filters by a real ObjectId instance, not the raw caller-supplied string (NoSQL operator-injection guard)', async () => {
      const updateOneStub = sinon.stub(Project, 'updateOne').resolves({} as any);
      const projectId = new mongoose.Types.ObjectId().toString();
      await ProjectService.touchActivity(projectId);
      const filter = updateOneStub.firstCall.args[0] as unknown as { _id: unknown };
      expect(filter._id).to.be.instanceOf(mongoose.Types.ObjectId);
      expect((filter._id as mongoose.Types.ObjectId).toString()).to.equal(projectId);
    });

    it('skips the query and never throws for a non-ObjectId projectId', async () => {
      const updateOneStub = sinon.stub(Project, 'updateOne').resolves({} as any);
      await ProjectService.touchActivity('not-a-valid-object-id');
      expect(updateOneStub.called).to.equal(false);
    });

    it('skips the query for a query-object payload masquerading as projectId (operator injection attempt)', async () => {
      const updateOneStub = sinon.stub(Project, 'updateOne').resolves({} as any);
      // TS types this as `string`, but nothing stops a caller passing an
      // object at runtime — this is exactly the shape CodeQL's
      // "database query built from user-controlled sources" flags.
      await ProjectService.touchActivity({ $ne: null } as unknown as string);
      expect(updateOneStub.called).to.equal(false);
    });
  });
});
