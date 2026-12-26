import 'reflect-metadata';
import '../../../../src/config';
import { expect } from 'chai';
import sinon from 'sinon';
import * as audiences from '../../../../src/modules/notification/registry/audiences';
import {
  ACCOUNT_EVENTS,
  USER_ROLE_CHANGED_ADMINS,
} from '../../../../src/modules/notification/registry/account-events';
import { notifyConfigChanged } from '../../../../src/modules/notification/registry/config-events';
import { NotificationEmitter } from '../../../../src/modules/notification/registry/notification-emitter';
import {
  resetNotifier,
  setNotifier,
} from '../../../../src/modules/notification/registry/notifier';

describe('who hears that a role changed', () => {
  afterEach(() => {
    sinon.restore();
    resetNotifier();
  });

  it('leaves the person it is about out of the admins notice', async () => {
    const emit = sinon.stub().resolves(true);
    resetNotifier();
    setNotifier(() => ({ emit }) as unknown as NotificationEmitter);
    sinon.stub(audiences, 'otherOrgAdminIds').resolves(['promoted', 'other']);

    await notifyConfigChanged(USER_ROLE_CHANGED_ADMINS, 'o1', 'actor', {
      subjectId: 'promoted',
    });

    expect(emit.firstCall.args[1].recipientUserIds).to.deep.equal(['other']);
  });

  it('names the person whose role changed in the admins notice', () => {
    const def = ACCOUNT_EVENTS.find(
      (e) => e.type === USER_ROLE_CHANGED_ADMINS,
    )!;
    const data = {
      subjectId: 'u1',
      bucket: 1,
      previousRole: 'member',
      role: 'admin',
    };
    expect(def.message({ ...data, name: 'Priya Sharma' })).to.equal(
      "Priya Sharma's role changed from member to admin.",
    );
    expect(def.message(data)).to.equal(
      "A user's role changed from member to admin.",
    );
  });
});
