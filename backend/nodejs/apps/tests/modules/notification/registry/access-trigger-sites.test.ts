import 'reflect-metadata';
// As the app does: config loads before any controller, or the controllers' import cycle breaks.
import '../../../../src/config';
import {
  inRequestOrg,
  withRequestOrg,
} from '../../../helpers/request-org-context';
import { expect } from 'chai';
import sinon from 'sinon';
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command';
import { ConnectorServiceCommand } from '../../../../src/libs/commands/connector_service/connector.service.command';
import {
  createKBPermission,
  deleteKnowledgeBase,
  removeKBPermission,
  updateKBPermission,
} from '../../../../src/modules/knowledge_base/controllers/kb_controllers';
import { notifyAccess } from '../../../../src/modules/notification/registry/access-events';
import { deleteAgent } from '../../../../src/modules/enterprise_search/controller/es_controller';
import { setConversationRepository } from '../../../../src/libs/repositories/conversation';
import {
  resetNotifier,
  setNotifier,
} from '../../../../src/modules/notification/registry/notifier';
import { buildNotificationRegistry } from '../../../../src/modules/notification/registry/shared-events';
import { TeamsController } from '../../../../src/modules/user_management/controller/teams.controller';

const ORG = '64b000000000000000000001';
const ACTOR = '64b000000000000000000002';
const MEMBER = '64b000000000000000000003';
const OTHER = '64b000000000000000000004';

const settle = () => new Promise((resolve) => setImmediate(resolve));

describe('handlers that trigger an access notification', () => {
  let emit: sinon.SinonStub;
  let res: any;
  let next: sinon.SinonStub;
  const req = (extra: Record<string, unknown>): any => ({
    user: { userId: ACTOR, orgId: ORG },
    params: {},
    body: {},
    query: {},
    headers: {},
    ...extra,
  });
  const sent = () =>
    emit.getCalls().map((c) => [c.args[0], c.args[1].recipientUserIds]);

  beforeEach(() => {
    emit = sinon.stub().resolves(true);
    resetNotifier();
    setNotifier(() => ({ emit }) as any);
    res = {
      status: sinon.stub().returnsThis(),
      json: sinon.stub().returnsThis(),
    };
    next = sinon.stub();
  });

  afterEach(() => {
    resetNotifier();
    sinon.restore();
  });

  it('registers every shared kind once, each in shadow or already live', () => {
    expect(() => buildNotificationRegistry()).not.to.throw();
  });

  it('drops the actor, repeats and anything that is not an id', async () => {
    notifyAccess('x', ORG, [ACTOR, MEMBER, MEMBER, { $ne: 1 }, ''], ACTOR, {
      subjectId: 's',
    });
    notifyAccess('x', ORG, 'not-a-list', ACTOR, { subjectId: 's' });
    notifyAccess('x', undefined, [MEMBER], ACTOR, { subjectId: 's' });
    await settle();
    expect(sent()).to.deep.equal([['x', [MEMBER]]]);
  });

  for (const [name, handler, ok, type] of [
    ['createKBPermission', createKBPermission, 201, 'collection.shared'],
    ['updateKBPermission', updateKBPermission, 200, 'collection.accessChanged'],
    ['removeKBPermission', removeKBPermission, 200, 'collection.accessRemoved'],
  ] as const) {
    it(`${name} notifies the users only when the change was accepted`, async () => {
      const execute = sinon
        .stub(ConnectorServiceCommand.prototype, 'execute')
        .resolves({ statusCode: ok, data: {} } as any);
      const run = () =>
        inRequestOrg(handler({ connectorBackend: 'http://c' } as any))(
          req({
            params: { kbId: 'kb1' },
            body: { userIds: [MEMBER], role: 'READER' },
          }),
          res,
          next,
        );

      await run();
      await settle();
      expect(sent()).to.deep.equal([[type, [MEMBER]]]);

      emit.resetHistory();
      execute.resolves({ statusCode: 403, data: {} } as any);
      await run();
      await settle();
      expect(emit.called).to.equal(false);
      expect(next.calledOnce).to.equal(true);
    });
  }

  // The connector service names who this call changed; a repeat tells no one, and the response keeps its shape.
  const callWith = async (
    handler: any,
    body: Record<string, unknown>,
    data: Record<string, unknown>,
    ok = 200,
  ) => {
    sinon
      .stub(ConnectorServiceCommand.prototype, 'execute')
      .resolves({ statusCode: ok, data } as any);
    await inRequestOrg(handler({ connectorBackend: 'http://c' } as any))(
      req({ params: { kbId: 'kb1' }, body: { role: 'READER', ...body } }),
      res,
      next,
    );
    await settle();
  };

  it('createKBPermission tells only the people this share added or re-roled', async () => {
    await callWith(
      createKBPermission,
      { userIds: [MEMBER, OTHER] },
      {
        success: true,
        grantedUsers: [],
        addedUsers: [OTHER],
        updatedUsers: [MEMBER],
        addedTeams: [],
      },
      201,
    );
    expect(sent()).to.deep.equal([
      ['collection.shared', [OTHER]],
      ['collection.accessChanged', [MEMBER]],
    ]);
    const body = res.json.firstCall.args[0];
    expect(body.permissionResult).to.deep.equal({
      success: true,
      grantedUsers: [],
    });
  });

  it('names the shared collection and links to it, and still tells people when its name cannot be read', async () => {
    const execute = sinon.stub(ConnectorServiceCommand.prototype, 'execute');
    execute.onFirstCall().resolves({
      statusCode: 201,
      data: { success: true, addedUsers: [OTHER] },
    } as any);
    execute
      .onSecondCall()
      .resolves({ statusCode: 200, data: { name: 'Plans' } } as any);
    const share = () =>
      inRequestOrg(createKBPermission({ connectorBackend: 'http://c' } as any))(
        req({
          params: { kbId: 'kb1' },
          body: { userIds: [OTHER], role: 'READER' },
        }),
        res,
        next,
      );
    await share();
    await settle();
    expect(emit.firstCall.args[1].data).to.include({
      name: 'Plans',
      link: '/knowledge-base/?nodeType=app&nodeId=kb1',
    });

    execute.onCall(2).resolves({
      statusCode: 201,
      data: { success: true, addedUsers: [OTHER] },
    } as any);
    execute.onCall(3).rejects(new Error('down'));
    await share();
    await settle();
    expect(sent()).to.have.length(2);
    expect(next.called).to.equal(false);
  });

  it('createKBPermission tells no one when everyone already had that access', async () => {
    await callWith(
      createKBPermission,
      { userIds: [MEMBER] },
      { success: true, addedUsers: [], updatedUsers: [], addedTeams: [] },
      201,
    );
    expect(emit.called).to.equal(false);
  });

  it('updateKBPermission tells only those whose role changed', async () => {
    await callWith(
      updateKBPermission,
      { userIds: [MEMBER, OTHER] },
      { success: true, changedUsers: [OTHER] },
    );
    expect(sent()).to.deep.equal([['collection.accessChanged', [OTHER]]]);
  });

  it('removeKBPermission tells only those who had access', async () => {
    await callWith(
      removeKBPermission,
      { userIds: [MEMBER, OTHER] },
      { success: true, removedUsers: [MEMBER], teamIds: [] },
    );
    expect(sent()).to.deep.equal([['collection.accessRemoved', [MEMBER]]]);
  });

  it('updateTeam tells added, removed and re-roled members apart', async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
      statusCode: 200,
      data: { team: { id: 't1', name: 'Design' } },
    } as any);
    const controller = new TeamsController(
      { connectorBackend: 'http://c' } as any,
      {
        debug: sinon.stub(),
        warn: sinon.stub(),
        error: sinon.stub(),
        info: sinon.stub(),
      } as any,
    );

    await withRequestOrg(controller).updateTeam(
      req({
        params: { teamId: 't1' },
        body: {
          addUserRoles: [{ userId: MEMBER, role: 'READER' }],
          removeUserIds: [OTHER],
          updateUserRoles: [{ userId: ACTOR, role: 'OWNER' }],
        },
      }),
      res,
      next,
    );
    await settle();

    expect(sent()).to.deep.equal([
      ['team.memberAdded', [MEMBER]],
      ['team.memberRemoved', [OTHER]],
    ]);
  });

  it('deleteKnowledgeBase tells who could open it, team members too, and answers without that list', async () => {
    sinon.stub(AIServiceCommand.prototype, 'execute').resolves({
      statusCode: 200,
      data: {
        team: { members: [{ userId: OTHER }, { userId: ACTOR }] },
        pagination: { hasNextPage: false },
      },
    } as any);
    await callWith(
      deleteKnowledgeBase,
      {},
      {
        success: true,
        message: 'deleted',
        notifyUsers: [ACTOR, MEMBER],
        notifyTeams: ['t1'],
        name: 'Docs',
      },
    );
    expect(sent()).to.deep.equal([
      ['collection.deleted', [MEMBER]],
      ['collection.deleted', [OTHER]],
    ]);
    expect(emit.firstCall.args[1].data.name).to.equal('Docs');
    // One bucket for both calls: someone shared directly and through a team is one notice, across a minute's turn too.
    expect(emit.secondCall.args[1].data.bucket).to.equal(
      emit.firstCall.args[1].data.bucket,
    );
    expect(res.json.firstCall.args[0]).to.deep.equal({
      success: true,
      message: 'deleted',
    });
  });

  it('keeps the bucket a caller passes, so two calls about one change share a dedupe key', async () => {
    notifyAccess('x', ORG, [MEMBER], ACTOR, { subjectId: 's', bucket: 7 });
    await settle();
    expect(emit.firstCall.args[1].data.bucket).to.equal(7);
  });

  it('deleteKnowledgeBase tells no one when the delete was refused', async () => {
    await callWith(deleteKnowledgeBase, {}, { notifyUsers: [MEMBER] }, 403);
    expect(emit.called).to.equal(false);
    expect(next.calledOnce).to.equal(true);
  });

  it('deleteAgent tells who it was shared with, team members too, and answers without that list', async () => {
    setConversationRepository({
      softDeleteByAgent: sinon.stub().resolves(0),
    } as never);
    sinon
      .stub(AIServiceCommand.prototype, 'execute')
      .onFirstCall()
      .resolves({
        statusCode: 200,
        data: {
          status: 'success',
          notifyUsers: [ACTOR, MEMBER],
          notifyTeams: ['t1'],
          name: 'Helper',
        },
      } as any)
      .onSecondCall()
      .resolves({
        statusCode: 200,
        data: {
          team: { members: [{ userId: OTHER }] },
          pagination: { hasNextPage: false },
        },
      } as any);
    try {
      await inRequestOrg(
        deleteAgent({
          aiBackend: 'http://ai',
          connectorBackend: 'http://c',
        } as any),
      )(req({ params: { agentKey: 'agent-1' } }), res, next);
      await settle();
    } finally {
      setConversationRepository();
    }
    expect(sent()).to.deep.equal([
      ['agent.deleted', [MEMBER]],
      ['agent.deleted', [OTHER]],
    ]);
    expect(emit.firstCall.args[1].data.name).to.equal('Helper');
    expect(res.json.firstCall.args[0]).to.deep.equal({ status: 'success' });
  });
});
