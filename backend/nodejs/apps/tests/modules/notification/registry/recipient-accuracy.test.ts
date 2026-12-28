/// <reference types="mocha" />
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import {
  forOrg,
  getCurrentOrgId,
} from '../../../../src/libs/context/orgContext';
import * as groupRepo from '../../../../src/libs/repositories/group';
import * as userRepo from '../../../../src/libs/repositories/user';
import {
  GROUP_MEMBER_ADDED,
  GROUP_MEMBER_REMOVED,
  groupsBeforeChange,
  notifyGroupMembership,
} from '../../../../src/modules/notification/registry/group-events';
import { NotificationEmitter } from '../../../../src/modules/notification/registry/notification-emitter';
import {
  resetNotifier,
  setNotifier,
} from '../../../../src/modules/notification/registry/notifier';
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
        NOTIFICATION_EVENTS_LIVE: GROUP_MEMBER_ADDED,
      },
    );
    const input = {
      orgId: 'org-b',
      recipientUserIds: ['u'],
      data: { groupId: 'g', groupName: 'G', bucket: 1 },
    };
    expect(await emitter.emit(GROUP_MEMBER_ADDED, input)).to.equal(true);
    expect(
      await forOrg('org-a', 'test', () =>
        emitter.emit(GROUP_MEMBER_ADDED, input),
      ),
    ).to.equal(true);
    expect(seen).to.deep.equal(['org-b', 'org-b']);
  });

  it('tells only the people a membership change really touched', async () => {
    sinon.stub(groupRepo, 'getGroupRepository').returns({
      getLive: async () => ({ _id: 'g1', name: 'Sales', users: ['in'] }),
    } as any);
    const emit = sinon.stub().resolves(true);
    setNotifier(() => ({ emit }) as any);
    const before = await groupsBeforeChange('o', ['g1']);

    await notifyGroupMembership(GROUP_MEMBER_ADDED, 'o', before, ['in', 'new']);
    await notifyGroupMembership(GROUP_MEMBER_REMOVED, 'o', before, [
      'in',
      'stranger',
    ]);

    expect(
      emit.getCalls().map((c) => c.args[1].recipientUserIds),
    ).to.deep.equal([['new'], ['in']]);
  });

  it('tells nobody when the groups cannot be read', async () => {
    sinon.stub(groupRepo, 'getGroupRepository').returns({
      getLive: async () => {
        throw new Error('down');
      },
    } as any);
    expect(await groupsBeforeChange('o', ['g1'])).to.deep.equal([]);
  });
});
