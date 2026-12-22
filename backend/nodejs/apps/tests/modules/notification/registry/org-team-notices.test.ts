import 'reflect-metadata';
import '../../../../src/config';
import { EventEmitter } from 'node:events';
import { expect } from 'chai';
import sinon from 'sinon';
import * as users from '../../../../src/libs/repositories/user';
import * as admins from '../../../../src/modules/user_management/services/user-admin.service';
import {
  eventIsLive,
  NotificationEmitter,
} from '../../../../src/modules/notification/registry/notification-emitter';
import {
  resetNotifier,
  setNotifier,
} from '../../../../src/modules/notification/registry/notifier';
import {
  ORG_DELETED,
  mailAdminsWhenDeleted,
} from '../../../../src/modules/notification/registry/org-events';

const ORG = 'a'.repeat(24);
const ADMIN = 'b'.repeat(24);
const settle = () => new Promise((resolve) => setImmediate(resolve));

describe('organization delete mail and switches outside the emitter', () => {
  let emit: sinon.SinonStub;

  beforeEach(() => {
    emit = sinon.stub().resolves(true);
    resetNotifier();
    setNotifier(() => ({ emit }) as unknown as NotificationEmitter);
  });
  afterEach(() => {
    sinon.restore();
    resetNotifier();
  });

  const response = (statusCode: number) =>
    Object.assign(new EventEmitter(), { statusCode }) as any;

  it('mails the admins read before the delete, only once it succeeded', async () => {
    sinon.stub(admins, 'findOrgAdminUserIds').resolves([ADMIN]);
    sinon
      .stub(users, 'getUserRepository')
      .returns({ getLive: async () => ({ email: 'a@x.test' }) } as any);

    const ok = response(200);
    await mailAdminsWhenDeleted(ok, ORG);
    expect(emit.called).to.equal(false);
    ok.emit('finish');
    await settle();
    expect(emit.firstCall.args[0]).to.equal(ORG_DELETED);
    expect(emit.firstCall.args[1].mailData).to.deep.equal({
      toEmail: 'a@x.test',
    });

    emit.resetHistory();
    const refused = response(409);
    await mailAdminsWhenDeleted(refused, ORG);
    refused.emit('finish');
    await settle();
    expect(emit.called).to.equal(false);
  });

  it('never throws into the delete when the admins cannot be read', async () => {
    sinon.stub(admins, 'findOrgAdminUserIds').rejects(new Error('down'));
    await mailAdminsWhenDeleted(response(200), ORG);
    expect(emit.called).to.equal(false);
  });

  it('sends outside the emitter unless its kind is disabled', () => {
    expect(eventIsLive('x.y', {})).to.equal(true);
    expect(
      eventIsLive('x.y', { NOTIFICATION_EVENTS_DISABLED: 'a, x.y' }),
    ).to.equal(false);
  });
});
