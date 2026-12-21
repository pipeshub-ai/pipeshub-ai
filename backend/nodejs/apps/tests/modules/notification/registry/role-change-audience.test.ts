import 'reflect-metadata';
import '../../../../src/config';
import { expect } from 'chai';
import sinon from 'sinon';
import * as audiences from '../../../../src/modules/notification/registry/audiences';
import { USER_ROLE_CHANGED_ADMINS } from '../../../../src/modules/notification/registry/account-events';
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
});
