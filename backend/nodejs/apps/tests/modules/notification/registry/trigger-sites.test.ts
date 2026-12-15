import 'reflect-metadata';
// As the app does: config loads before any controller, or the controllers' import cycle breaks.
import '../../../../src/config';
import { expect } from 'chai';
import sinon from 'sinon';
import { getCredentialRepository } from '../../../../src/libs/repositories/credential';
import {
  resetNotifier,
  setNotifier,
} from '../../../../src/modules/notification/registry/notifier';
import { UserController } from '../../../../src/modules/user_management/controller/users.controller';

const ORG = '64b000000000000000000001';
const ACTOR = '64b000000000000000000002';
const MEMBER = '64b000000000000000000003';

const settle = () => new Promise((resolve) => setImmediate(resolve));

describe('handlers that trigger a notification', () => {
  let emit: sinon.SinonStub;
  let res: any;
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

});
