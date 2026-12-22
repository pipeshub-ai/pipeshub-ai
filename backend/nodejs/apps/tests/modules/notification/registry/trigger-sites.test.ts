import 'reflect-metadata';
// As the app does: config loads before any controller, or the controllers' import cycle breaks.
import '../../../../src/config';
import { expect } from 'chai';
import sinon from 'sinon';
import { getCredentialRepository } from '../../../../src/libs/repositories/credential';
import { getGroupRepository } from '../../../../src/libs/repositories/group';
import {
  resetNotifier,
  setNotifier,
} from '../../../../src/modules/notification/registry/notifier';
import { PatController } from '../../../../src/modules/oauth_provider/controller/pat.controller';
import { deleteProject } from '../../../../src/modules/projects/controller/project.controller';
import { ProjectKnowledgeBaseService } from '../../../../src/modules/projects/services/project-kb.service';
import { ProjectService } from '../../../../src/modules/projects/services/project.service';
import { UserGroupController } from '../../../../src/modules/user_management/controller/userGroups.controller';
import { UserController } from '../../../../src/modules/user_management/controller/users.controller';

const ORG = '64b000000000000000000001';
const ACTOR = '64b000000000000000000002';
const MEMBER = '64b000000000000000000003';
const GROUP = '64b000000000000000000004';

const settle = () => new Promise((resolve) => setImmediate(resolve));

describe('handlers that trigger a notification', () => {
  let emit: sinon.SinonStub;
  let res: any;
  const group = {
    _id: GROUP,
    name: 'Design',
    type: 'custom',
    orgId: ORG,
    users: [ACTOR, MEMBER],
  };
  const req = (extra: Record<string, unknown>): any => ({
    user: { userId: ACTOR, orgId: ORG },
    params: {},
    body: {},
    query: {},
    ...extra,
  });

  beforeEach(() => {
    emit = sinon.stub().resolves(true);
    resetNotifier();
    setNotifier(() => ({ emit }) as any);
    res = {
      status: sinon.stub().returnsThis(),
      json: sinon.stub().returnsThis(),
    };
  });

  afterEach(() => {
    resetNotifier();
    sinon.restore();
  });

  it('tells the members, not the actor, that their group was deleted', async () => {
    sinon.stub(getGroupRepository(), 'getLive').resolves(group as any);
    sinon.stub(getGroupRepository(), 'softDelete').resolves(group as any);

    await new UserGroupController().deleteGroup(
      req({ params: { groupId: GROUP } }),
      res,
    );
    await settle();

    expect(emit.calledOnce).to.equal(true);
    expect(emit.firstCall.args[0]).to.equal('group.deleted');
    expect(emit.firstCall.args[1].recipientUserIds).to.deep.equal([MEMBER]);
  });

  for (const [method, write, type] of [
    ['addUsersToGroups', 'addMembers', 'group.memberAdded'],
    ['removeUsersFromGroups', 'removeMembers', 'group.memberRemoved'],
  ] as const) {
    it(`${method} triggers ${type} only when something changed`, async () => {
      // Read before the change: someone being added is not a member yet.
      const users = method === 'addUsersToGroups' ? [] : [MEMBER];
      sinon
        .stub(getGroupRepository(), 'getLive')
        .resolves({ ...group, users } as any);
      const change = sinon.stub(getGroupRepository(), write).resolves(1 as any);
      const request = req({ body: { userIds: [MEMBER], groupIds: [GROUP] } });

      await new UserGroupController()[method](request, res);
      await settle();
      expect(emit.firstCall.args[0]).to.equal(type);

      emit.resetHistory();
      change.resolves(0 as any);
      await new UserGroupController()
        [method](request, res)
        .catch(() => undefined);
      await settle();
      expect(emit.called).to.equal(false);
    });
  }

  it('tells a user their account was unlocked, and nothing when it was not locked', async () => {
    const unblock = sinon
      .stub(getCredentialRepository(), 'unblock')
      .resolves(true as any);
    const next = sinon.stub();
    const run = () =>
      UserController.prototype.unblockUser.call(
        {} as any,
        req({ params: { id: MEMBER } }),
        res,
        next,
      );

    await run();
    expect(emit.firstCall.args[0]).to.equal('auth.accountUnlocked');
    expect(emit.firstCall.args[1].recipientUserIds).to.deep.equal([MEMBER]);

    emit.resetHistory();
    unblock.resolves(false as any);
    await run();
    expect(emit.called).to.equal(false);
    expect(next.calledOnce).to.equal(true);
  });

  it('tells the other members of a deleted project, not its teams', async () => {
    sinon.stub(ProjectService, 'loadForDelete').resolves({
      _id: GROUP,
      name: 'Launch',
      members: [
        { principalId: ACTOR, principalType: 'user' },
        { principalId: MEMBER, principalType: 'user' },
        { principalId: 'team-1', principalType: 'team' },
      ],
    } as any);
    sinon.stub(ProjectService, 'softDelete').resolves(undefined as any);
    sinon
      .stub(ProjectKnowledgeBaseService, 'deleteLinkedKb')
      .resolves(undefined as any);

    await deleteProject({} as any)(
      req({ params: { projectId: GROUP }, headers: {} }),
      res,
      sinon.stub() as any,
    );
    await settle();

    expect(emit.firstCall.args[0]).to.equal('project.deleted');
    expect(emit.firstCall.args[1].recipientUserIds).to.deep.equal([MEMBER]);
  });

  it('tells the owner a token was revoked only when the revoke worked', async () => {
    const revoke = sinon.stub().resolves();
    const run = () =>
      PatController.prototype.revokeToken.call(
        { patService: { revokeToken: revoke } } as any,
        req({ params: { tokenId: GROUP }, body: {} }),
        { json: sinon.stub() } as any,
        sinon.stub() as any,
      );

    await run();
    await settle();
    expect(emit.firstCall.args[0]).to.equal('token.revoked');
    expect(emit.firstCall.args[1].recipientUserIds).to.deep.equal([ACTOR]);

    emit.resetHistory();
    revoke.rejects(new Error('not found'));
    await run();
    await settle();
    expect(emit.called).to.equal(false);
  });
});
