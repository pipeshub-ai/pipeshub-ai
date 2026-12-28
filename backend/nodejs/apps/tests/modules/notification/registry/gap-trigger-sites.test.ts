import 'reflect-metadata';
// As the app does: config loads before any controller, or the controllers' import cycle breaks.
import '../../../../src/config';
import { expect } from 'chai';
import sinon from 'sinon';
import { MongoProjectRepository } from '../../../../src/libs/repositories/project/mongo';
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command';
import {
  resetNotifier,
  setNotifier,
} from '../../../../src/modules/notification/registry/notifier';
import { PatController } from '../../../../src/modules/oauth_provider/controller/pat.controller';
import { removeProjectMember } from '../../../../src/modules/projects/controller/project.controller';
import { ProjectService } from '../../../../src/modules/projects/services/project.service';
import { resolveTeamUserIds } from '../../../../src/modules/projects/utils/team-membership';

const ORG = '64b000000000000000000001';
const ACTOR = '64b000000000000000000002';
const MEMBER = '64b000000000000000000003';
const OWNER = '64b000000000000000000004';

const settle = async () => {
  for (let i = 0; i < 5; i += 1)
    await new Promise((resolve) => setImmediate(resolve));
};
const page = (members: string[], hasNextPage = false) => ({
  statusCode: 200,
  data: {
    team: { members: members.map((userId) => ({ userId })) },
    pagination: { hasNextPage },
  },
});

describe('notices for people reached through a team, and for another person’s token', () => {
  let emit: sinon.SinonStub;
  const req = (extra: Record<string, unknown>): any => ({
    user: { userId: ACTOR, orgId: ORG },
    params: {},
    body: {},
    query: {},
    headers: {},
    ...extra,
  });

  beforeEach(() => {
    emit = sinon.stub().resolves(true);
    resetNotifier();
    setNotifier(() => ({ emit }) as any);
    sinon.stub(MongoProjectRepository.prototype, 'getLive').resolves(null);
  });

  afterEach(() => {
    resetNotifier();
    sinon.restore();
  });

  it('collects every page of each team, and skips a team it may not list', async () => {
    const execute = sinon.stub(AIServiceCommand.prototype, 'execute');
    execute.onCall(0).resolves(page([MEMBER], true) as any);
    execute.onCall(1).resolves(page([OWNER, MEMBER]) as any);
    execute.onCall(2).resolves({ statusCode: 404 } as any);
    execute.onCall(3).rejects(new Error('down'));

    const ids = await resolveTeamUserIds(req({}), {} as any, ['a', 'b', 'c']);

    expect(ids).to.deep.equal([MEMBER, OWNER]);
    expect(
      await resolveTeamUserIds(req({}), {} as any, undefined),
    ).to.deep.equal([]);
  });

  it('does not tell a removed team’s member who still belongs to the project', async () => {
    sinon
      .stub(AIServiceCommand.prototype, 'execute')
      .resolves(page([MEMBER, OWNER]) as any);
    sinon.stub(ProjectService, 'removeMember').resolves({
      project: {
        _id: 'p1',
        name: 'Launch',
        members: [{ principalId: OWNER, principalType: 'user' }],
      },
      removed: true,
    } as any);
    sinon.stub(ProjectService, 'withMemberNames').resolves([] as any);

    await removeProjectMember({} as any)(
      req({
        params: { projectId: 'p1', memberUserId: 'team-1' },
        query: { principalType: 'team' },
      }),
      { status: sinon.stub().returnsThis(), json: sinon.stub() } as any,
      sinon.stub() as any,
    );
    await settle();

    expect(emit.firstCall.args[0]).to.equal('project.memberRemoved');
    expect(emit.firstCall.args[1].recipientUserIds).to.deep.equal([MEMBER]);
  });

  const removeTeam = async (project: Record<string, unknown>) => {
    sinon.stub(ProjectService, 'removeMember').resolves({
      project: {
        _id: 'p1',
        name: 'Launch',
        userId: OWNER,
        members: [],
        ...project,
      },
      removed: true,
    } as any);
    sinon.stub(ProjectService, 'withMemberNames').resolves([] as any);
    await removeProjectMember({} as any)(
      req({
        params: { projectId: 'p1', memberUserId: 'team-1' },
        query: { principalType: 'team' },
      }),
      { status: sinon.stub().returnsThis(), json: sinon.stub() } as any,
      sinon.stub() as any,
    );
    await settle();
  };
  const stillTeam = {
    members: [{ principalId: 'team-2', principalType: 'team' }],
  };

  it('does not tell someone who still reaches the project through another team', async () => {
    sinon
      .stub(AIServiceCommand.prototype, 'execute')
      .resolves(page([MEMBER]) as any);
    await removeTeam(stillTeam);
    expect(emit.called).to.equal(false);
  });

  it('says nothing when a remaining team cannot be listed', async () => {
    // By address: the request also lists the caller's own teams.
    const execute = sinon
      .stub(AIServiceCommand.prototype, 'execute')
      .callsFake(async function (this: any) {
        return (
          this.uri.includes('/team/team-2/')
            ? { statusCode: 403 }
            : page([MEMBER])
        ) as any;
      });
    await removeTeam(stillTeam);
    expect(
      execute.thisValues.some((c: any) => c.uri.includes('/team/team-2/')),
    ).to.equal(true);
    expect(emit.called).to.equal(false);
  });

  it('does tell them when the remaining team is listed and they are not in it', async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').callsFake(async function (
      this: any,
    ) {
      return page(this.uri.includes('/team/team-2/') ? [] : [MEMBER]) as any;
    });
    await removeTeam(stillTeam);
    expect(emit.firstCall.args[1].recipientUserIds).to.deep.equal([MEMBER]);
  });

  it('says nothing for a project the whole org can still read', async () => {
    sinon
      .stub(AIServiceCommand.prototype, 'execute')
      .resolves(page([MEMBER]) as any);
    await removeTeam({ visibility: 'org' });
    expect(emit.called).to.equal(false);
  });

  it('tells the owner when an admin revokes their token, and revokes even if the owner cannot be found', async () => {
    const patService = {
      listAllTokens: sinon.stub().resolves({
        data: [{ id: 't1', userId: OWNER }],
        pagination: { totalPages: 1 },
      }),
      adminRevokeToken: sinon.stub().resolves(),
    };
    const res = { json: sinon.stub() };
    const run = () =>
      PatController.prototype.adminRevokeToken.call(
        Object.assign(Object.create(PatController.prototype), {
          patService,
          logger: { info: sinon.stub() },
        }),
        req({ params: { tokenId: 't1' } }),
        res as any,
        sinon.stub() as any,
      );

    await run();
    await settle();
    expect(emit.firstCall.args[0]).to.equal('token.revoked');
    expect(emit.firstCall.args[1].recipientUserIds).to.deep.equal([OWNER]);

    emit.resetHistory();
    patService.listAllTokens.rejects(new Error('down'));
    await run();
    await settle();
    expect(patService.adminRevokeToken.calledTwice).to.equal(true);
    expect(res.json.calledTwice).to.equal(true);
    expect(emit.called).to.equal(false);
  });
});
