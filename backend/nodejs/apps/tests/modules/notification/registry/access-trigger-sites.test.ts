import 'reflect-metadata';
// As the app does: config loads before any controller, or the controllers' import cycle breaks.
import '../../../../src/config';
import { expect } from 'chai';
import sinon from 'sinon';
import { AIServiceCommand } from '../../../../src/libs/commands/ai_service/ai.service.command';
import { withRequestOrg } from '../../../helpers/request-org-context';
import { notifyAccess } from '../../../../src/modules/notification/registry/access-events';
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

  // The connector service names who this call changed; a repeat tells no one, and the response keeps its shape.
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
});
