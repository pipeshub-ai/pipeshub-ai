/// <reference types="mocha" />
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import {
  forOrg,
  getCurrentOrgId,
} from '../../../../src/libs/context/orgContext';
import * as userRepo from '../../../../src/libs/repositories/user';
import { USER_ROLE_CHANGED_ADMINS } from '../../../../src/modules/notification/registry/account-events';
import { NotificationEmitter } from '../../../../src/modules/notification/registry/notification-emitter';
import { resetNotifier } from '../../../../src/modules/notification/registry/notifier';
import { buildNotificationRegistry } from '../../../../src/modules/notification/registry/shared-events';
import { userRepositoryEmails } from '../../../../src/modules/notification/service/registry-email.dispatcher';

describe('notification recipients and context', () => {
  afterEach(() => {
    resetNotifier();
    sinon.restore();
  });

  it('gives no address for a disabled or service account', async () => {
    const getLive = sinon.stub();
    sinon.stub(userRepo, 'getUserRepository').returns({ getLive } as any);
    getLive.onCall(0).resolves({ email: 'a@x.test' });
    getLive.onCall(1).resolves({ email: 'a@x.test', isDisabled: true });
    getLive.onCall(2).resolves({ email: 'a@x.test', kind: 'service' });
    getLive.onCall(3).resolves(null);
    const answers = [];
    for (let i = 0; i < 4; i += 1)
      answers.push(await userRepositoryEmails.findEmail('o', 'u'));
    expect(answers).to.deep.equal(['a@x.test', null, null, null]);
  });

  it('publishes with the org of the notification bound, whatever org the caller is in', async () => {
    const seen: Array<string | undefined> = [];
    const publisher = {
      start: async () => undefined,
      publishEvent: async () => void seen.push(getCurrentOrgId()),
    };
    const logger = {
      info: () => undefined,
      warn: () => undefined,
      error: () => undefined,
    } as any;
    const emitter = new NotificationEmitter(
      buildNotificationRegistry(),
      publisher as any,
      logger,
      () => true,
      {
        NOTIFICATION_EVENTS_LIVE: USER_ROLE_CHANGED_ADMINS,
      },
    );
    const input = {
      orgId: 'org-b',
      recipientUserIds: ['u'],
      data: { subjectId: 'u', previousRole: 'a', role: 'b', bucket: 1 },
    };
    expect(await emitter.emit(USER_ROLE_CHANGED_ADMINS, input)).to.equal(true);
    expect(
      await forOrg('org-a', 'test', () =>
        emitter.emit(USER_ROLE_CHANGED_ADMINS, input),
      ),
    ).to.equal(true);
    expect(seen).to.deep.equal(['org-b', 'org-b']);
  });
});
